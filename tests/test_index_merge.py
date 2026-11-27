"""Tests for WI-11: scoped merge-commit side-parent attribution."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from gita.index import builder, query, verify
from gita.index.store import IndexStore
from gita.vcs.git import CommittedRepo


def _git(root: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.check_output(
        ["git", "-C", str(root), *args],
        text=True,
        env=env,
    ).strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    return path


def _commit_files(root: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--no-gpg-sign", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _build_in_repo(root: Path) -> builder.BuildResult:
    db = root / ".git" / "gita" / "index.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with CommittedRepo(root) as repository, IndexStore.create(db) as store:
        return builder.build(repository, store)


def test_pr_merge_fast_path_attributes_side_parent_and_surfaces_in_query(tmp_path):
    repo = _init_repo(tmp_path / "pr-merge")
    _commit_files(repo, {"core.py": "def base_fn(x):\n    return x + 1\n"}, "root")
    _git(repo, "checkout", "-q", "-b", "feat/auth")
    side_sha = _commit_files(
        repo,
        {
            "auth.py": (
                "def verify_token(raw):\n"
                "    parts = raw.strip().split('.')\n"
                "    return len(parts) == 3 and all(parts)\n"
            )
        },
        "add auth module",
    )
    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"core.py": "def base_fn(x):\n    return x + 2\n"}, "update core")
    _git(repo, "merge", "-q", "--no-ff", "--no-gpg-sign", "-m", "Merge feat/auth", "feat/auth")

    result = _build_in_repo(repo)
    assert result.commits == 3

    with CommittedRepo(repo) as repository:
        # F4 integrity + source verification must pass cleanly.
        report, _, _, _ = verify.verify_generation(repository, source_check=True)
        assert report.ok, report.to_dict()

        with query.open_index(repository) as session:
            # First-parent entity keeps eid1_ genesis identity.
            base = session.resolve("base_fn")["results"][0]
            assert base["eid"].startswith("eid1_")

            # Side-branch entity gets oeid1_ with merged_from_side_parent provenance.
            ent = session.entity("verify_token")
            assert ent["status"] == "unique"
            item = ent["results"][0]
            assert item["eid"].startswith("oeid1_")
            assert item["origin"]["reason"] == "merged_from_side_parent"
            assert [p["hex"] for p in item["origin"]["merge_parents"]] == [side_sha]

            hist = session.history(item["eid"])
            assert len(hist["results"]) == 1
            event = hist["results"][0]
            assert event["flags"] == ["observed"]
            assert event["origin"]["reason"] == "merged_from_side_parent"
            assert [p["hex"] for p in event["origin"]["merge_parents"]] == [side_sha]


def test_three_way_same_file_merge_and_merge_authored_entity(tmp_path):
    """3-way merge edits same file: side function is attributed; merge-authored function stays unresolved."""
    repo = _init_repo(tmp_path / "three-way")
    _commit_files(
        repo,
        {"app.py": "def alpha(x):\n    return x + 1\n\ndef omega(x):\n    return x * 2\n"},
        "root",
    )
    _git(repo, "checkout", "-q", "-b", "feat/beta")
    _commit_files(
        repo,
        {
            "app.py": (
                "def alpha(x):\n    return x + 1\n\n"
                "def omega(x):\n    return x * 2\n\n"
                "def from_side(items):\n    total = sum(items)\n    return total + len(items)\n"
            )
        },
        "add from_side",
    )
    _git(repo, "checkout", "-q", "main")
    _commit_files(
        repo,
        {"app.py": "def alpha(x):\n    return x + 10\n\ndef omega(x):\n    return x * 2\n"},
        "edit alpha on main",
    )
    # Merge without committing, then author a brand-new function directly in the merge commit.
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "feat/beta")
    merged_text = (repo / "app.py").read_text(encoding="utf-8") + (
        "\ndef authored_in_merge(v):\n    cleaned = v.strip()\n    return cleaned.upper()\n"
    )
    (repo / "app.py").write_text(merged_text, encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "--no-gpg-sign", "-m", "merge with extra edit")

    _build_in_repo(repo)
    with CommittedRepo(repo) as repository:
        report, _, _, _ = verify.verify_generation(repository, source_check=True)
        assert report.ok, report.to_dict()

        with query.open_index(repository) as session:
            # First-parent entity retained across the 3-way merge.
            assert session.resolve("alpha")["results"][0]["eid"].startswith("eid1_")

            # Side-branch function inside the modified-in-merge file is deterministically attributed.
            side_ent = session.entity("from_side")["results"][0]
            assert side_ent["eid"].startswith("oeid1_")
            assert side_ent["origin"]["reason"] == "merged_from_side_parent"

            # Brand-new function authored directly in the merge commit was in NEITHER parent.
            merge_ent = session.entity("authored_in_merge")["results"][0]
            assert merge_ent["eid"].startswith("oeid1_")
            assert merge_ent["origin"]["reason"] == "side_parent_origin_unresolved"


def test_octopus_merge_ambiguous_duplicate_stays_unresolved(tmp_path):
    """If two distinct side parents both contain the same new entity, stay conservative."""
    repo = _init_repo(tmp_path / "octopus-dup")
    _commit_files(repo, {"base.py": "def base():\n    return 1\n"}, "root")

    shared = "def shared_helper(x):\n    val = x + 1\n    return val * 3\n"
    _git(repo, "checkout", "-q", "-b", "side-a")
    _commit_files(repo, {"shared.py": shared, "only_a.py": "def only_a():\n    return 'a'\n"}, "side a")

    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "side-b")
    _commit_files(repo, {"shared.py": shared, "only_b.py": "def only_b():\n    return 'b'\n"}, "side b")

    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"base.py": "def base():\n    return 2\n"}, "main edit")
    _git(repo, "merge", "-q", "--no-ff", "--no-gpg-sign", "-m", "octopus", "side-a", "side-b")

    _build_in_repo(repo)
    with CommittedRepo(repo) as repository:
        with query.open_index(repository) as session:
            assert session.entity("only_a")["results"][0]["origin"]["reason"] == "merged_from_side_parent"
            assert session.entity("only_b")["results"][0]["origin"]["reason"] == "merged_from_side_parent"
            # Both side-a and side-b carry shared_helper -> multi-parent ambiguity stays unresolved.
            assert session.entity("shared_helper")["results"][0]["origin"]["reason"] == "side_parent_origin_unresolved"


def test_missing_side_parent_falls_back_cleanly_to_unresolved(tmp_path):
    """Under a missing side parent (partial/shallow clone), never fail or fabricate attribution."""
    repo = _init_repo(tmp_path / "missing-side")
    _commit_files(repo, {"core.py": "def core():\n    return 1\n"}, "root")
    _git(repo, "checkout", "-q", "-b", "side")
    side_sha = _commit_files(repo, {"extra.py": "def extra(v):\n    return v + 9\n"}, "side")
    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"core.py": "def core():\n    return 2\n"}, "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-gpg-sign", "-m", "merge side", "side")

    # Remove the loose side-parent commit object to simulate an unreachable/missing side parent.
    loose = repo / ".git" / "objects" / side_sha[:2] / side_sha[2:]
    assert loose.exists()
    loose.chmod(0o666)
    loose.unlink()

    _build_in_repo(repo)
    with CommittedRepo(repo) as repository:
        report, _, _, _ = verify.verify_generation(repository, source_check=True)
        assert report.ok, report.to_dict()
        with query.open_index(repository) as session:
            ent = session.entity("extra")["results"][0]
            assert ent["eid"].startswith("oeid1_")
            assert ent["origin"]["reason"] == "side_parent_origin_unresolved"


def test_merge_attribution_is_deterministic_across_rebuilds(tmp_path):
    repo = _init_repo(tmp_path / "det-merge")
    _commit_files(repo, {"a.py": "def a():\n    return 1\n"}, "root")
    _git(repo, "checkout", "-q", "-b", "feat")
    _commit_files(repo, {"b.py": "def b(n):\n    return n * n\n"}, "feat")
    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"a.py": "def a():\n    return 2\n"}, "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-gpg-sign", "-m", "merge", "feat")

    with CommittedRepo(repo) as repository:
        with IndexStore.create(tmp_path / "one.sqlite") as s1, IndexStore.create(tmp_path / "two.sqlite") as s2:
            r1 = builder.build(repository, s1)
            r2 = builder.build(repository, s2)
            assert r1.context == r2.context
            rows1 = s1.connection.execute("SELECT id, reason, canonical_payload FROM lineage ORDER BY id").fetchall()
            rows2 = s2.connection.execute("SELECT id, reason, canonical_payload FROM lineage ORDER BY id").fetchall()
            assert [tuple(r) for r in rows1] == [tuple(r) for r in rows2]
            assert any(r[1] == "merged_from_side_parent" for r in rows1)


def test_merge_conflict_rename_uses_exact_body_and_cli_displays_origin(tmp_path):
    """If an entity from a side branch is renamed during merge conflict resolution, exact body attributes it."""
    import io
    from gita import cli

    repo = _init_repo(tmp_path / "conflict-rename")
    _commit_files(repo, {"svc.py": "def keep(x):\n    return x + 1\n"}, "root")
    _git(repo, "checkout", "-q", "-b", "feat/calc")
    side_sha = _commit_files(
        repo,
        {
            "svc.py": (
                "def keep(x):\n    return x + 1\n\n"
                "def compute_score(values):\n"
                "    filtered = [v for v in values if v > 0]\n"
                "    return sum(filtered) * 2\n"
            )
        },
        "add compute_score",
    )
    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"svc.py": "def keep(x):\n    return x + 99\n"}, "edit keep on main")
    # Merge without committing (conflict expected since both branches edited adjacent lines),
    # then resolve conflict while renaming compute_score -> calculate_score (same exact body).
    subprocess.run(
        ["git", "-C", str(repo), "merge", "-q", "--no-ff", "--no-commit", "feat/calc"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    resolved_text = (
        "def keep(x):\n    return x + 99\n\n"
        "def calculate_score(values):\n"
        "    filtered = [v for v in values if v > 0]\n"
        "    return sum(filtered) * 2\n"
    )
    (repo / "svc.py").write_text(resolved_text, encoding="utf-8")
    _git(repo, "add", "svc.py")
    _git(repo, "commit", "-q", "--no-gpg-sign", "-m", "merge and rename")

    _build_in_repo(repo)
    with CommittedRepo(repo) as repository:
        report, _, _, _ = verify.verify_generation(repository, source_check=True)
        assert report.ok, report.to_dict()
        with query.open_index(repository) as session:
            ent = session.entity("calculate_score")["results"][0]
            assert ent["eid"].startswith("oeid1_")
            assert ent["origin"]["reason"] == "merged_from_side_parent"
            assert [p["hex"] for p in ent["origin"]["merge_parents"]] == [side_sha]

    buf = io.StringIO()
    old_cwd = os.getcwd()
    try:
        os.chdir(repo)
        rc = cli.main(["history", "--indexed", "calculate_score"], out=buf)
    finally:
        os.chdir(old_cwd)
    assert rc == 0
    output = buf.getvalue()
    assert "origin merged_from_side_parent via merge parent" in output
    assert side_sha[:8] in output


def test_verify_rejects_merged_from_side_parent_on_non_merge_commit(tmp_path):
    """F4 verifier must reject a forged merged_from_side_parent seed attached to a non-merge commit."""
    from hashlib import blake2b
    import sqlite3
    from gita.index.model import GitOid, LineageSeed, canonical_encode, compress_payload

    repo = _init_repo(tmp_path / "forged-merge-seed")
    _commit_files(repo, {"a.py": "def a():\n    return 1\n"}, "root")
    _commit_files(repo, {"a.py": "def a():\n    return 1\n\ndef b():\n    return 2\n"}, "linear add")

    _build_in_repo(repo)
    db = repo / ".git" / "gita" / "index.sqlite"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM lineage WHERE reason = 'observed_addition_with_complete_predecessor' LIMIT 1",
        ).fetchone()
        assert row is not None
        commit_oid = GitOid(row["commit_format"], row["commit_digest"])
        forged_digest = blake2b(b"forged", digest_size=32).digest()
        forged = LineageSeed(
            row["context_id"], commit_oid, row["occurrence_id"], "merged_from_side_parent", forged_digest,
        )
        conn.execute("PRAGMA foreign_keys = OFF")
        triggers = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'").fetchall()
        for name, _ in triggers:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute(
            "INSERT INTO lineage (id, context_id, commit_format, commit_digest, occurrence_id, reason, "
            "canonical_payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                forged.id, forged.context_id, forged.commit.object_format, forged.commit.digest,
                forged.occurrence_id, forged.reason,
                compress_payload(canonical_encode("oeid1", forged.fields())),
            ),
        )
        conn.execute("UPDATE binding SET eid = ? WHERE eid = ?", (forged.id, row["id"]))
        conn.execute("UPDATE event SET eid = ? WHERE eid = ?", (forged.id, row["id"]))
        conn.execute("DELETE FROM lineage WHERE id = ?", (row["id"],))
        for _, sql in triggers:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()

    with CommittedRepo(repo) as repository:
        report, _, _, _ = verify.verify_generation(repository)
        assert not report.ok
        assert any("merged_from_side_parent" in f.message for f in report.findings)

