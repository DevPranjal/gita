"""Tests for the F4 standalone read-only index verifier (gita index --verify)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from gita import api
from gita.cli import main
from gita.index import builder, verify
from gita.index.store import IndexStore
from gita.mcp.tools import index_tool
from gita.vcs.git import CommittedRepo, GitObject, Repo


def _init_repo(tmp_path: Path) -> tuple[Repo, list[str]]:
    """Create a deterministic multi-commit repo exercising add/edit/rename/move/remove."""
    root = tmp_path / "repo"
    root.mkdir()
    repo = Repo(root)
    repo._run("init", "-q", "-b", "main", "--object-format=sha1")
    for key, value in (
        ("user.name", "tester"),
        ("user.email", "tester@example.com"),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ):
        repo._run("config", "--local", key, value)

    commits: list[str] = []

    def commit_files(files: dict[str, bytes | None], message: str) -> str:
        for rel, data in files.items():
            target = root / rel
            if data is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        repo._run("add", "-A")
        repo._run("commit", "-q", "-m", message)
        raw_sha = repo._run("rev-parse", "HEAD")
        sha = raw_sha.decode("ascii").strip() if isinstance(raw_sha, bytes) else raw_sha.strip()
        commits.append(sha)
        return sha

    commit_files(
        {
            "auth.py": (
                b"def validate_token(raw):\n"
                b"    parts = raw.split('.')\n"
                b"    return len(parts) == 3\n\n"
                b"def helper_flag():\n"
                b"    return True\n"
            ),
            "README.txt": b"Plain text readme (unparsed file_state coverage).\n",
        },
        "1: initial add",
    )
    commit_files(
        {
            "auth.py": (
                b"def validate_token(raw):\n"
                b"    parts = raw.split('.')\n"
                b"    return len(parts) == 3 and all(parts)\n\n"
                b"def helper_flag():\n"
                b"    return False\n"
            ),
        },
        "2: edit body",
    )
    commit_files(
        {
            "auth.py": b"# moved\n",
            "security.py": (
                b"def check_token(raw):\n"
                b"    parts = raw.split('.')\n"
                b"    return len(parts) == 3 and all(parts)\n"
            ),
        },
        "3: rename and move, remove helper_flag",
    )
    commit_files(
        {
            "security.py": (
                b"def check_token(raw):\n"
                b"    parts = raw.split('.')\n"
                b"    return len(parts) == 3 and all(p.strip() for p in parts)\n"
            ),
        },
        "4: edit moved function",
    )
    return repo, commits


def _build_index(
    repo: Repo,
    *,
    scope: str = "default",
    ref: str = "HEAD",
    since: str | None = None,
) -> tuple[str, Path]:
    db_path = IndexStore.locate(repo)
    with CommittedRepo(repo.root) as committed:
        store = IndexStore.open(db_path, read_only=False) if db_path.exists() else IndexStore.create(db_path)
        with store:
            result = builder.build(
                committed, store, scope=scope, ref=ref, since=since,
                limits=builder.BuildLimits(workers=1),
            )
    return result.generation, db_path


def _cli(repo: Repo, *args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["-C", str(repo.root), *args], out=out)
    return code, out.getvalue()


def _cli_json(repo: Repo, *args: str, expected: int = 0) -> dict:
    code, output = _cli(repo, *args, "--json", "--budget", "40000")
    assert code == expected, f"exit {code} != {expected}: {output}"
    return json.loads(output)


def _tamper_db(db_path: Path, sql: str, params: tuple = ()) -> None:
    """Bypass SQLite immutability triggers temporarily to simulate offline DB corruption."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        triggers = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND sql IS NOT NULL",
        ).fetchall()
        for name, _ in triggers:
            conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(sql, params)
        for _, trigger_sql in triggers:
            conn.execute(trigger_sql)
        conn.commit()
    finally:
        conn.close()


class TestHealthyVerification:
    def test_verify_clean_generation_with_and_without_source_check(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        generation, _ = _build_index(repo)

        with CommittedRepo(repo.root) as committed:
            plain, _, _, cov_plain = verify.verify_generation(committed, "default", generation)
            checked, _, _, cov_checked = verify.verify_generation(
                committed, "default", generation, source_check=True,
            )

        assert plain.ok and plain.status == "verified" and plain.error_code is None
        assert plain.policy_compatible is True
        assert plain.findings == ()
        assert plain.checks == {
            "sqlite_integrity": "pass",
            "canonical_records": "pass",
            "relational_invariants": "pass",
            "source_check": "skipped",
        }
        assert cov_plain["source_availability"] == "unchecked"

        assert checked.ok and checked.status == "verified" and checked.error_code is None
        assert checked.checks["source_check"] == "pass"
        assert cov_checked["source_availability"] == "verified"
        assert checked.counts["commits"] == 4
        assert checked.counts["commits_source_checked"] == 4
        assert checked.counts["versions"] > 0
        assert checked.counts["parse_results"] > 0
        assert checked.counts["occurrences"] > 0
        assert checked.counts["lineages"] > 0
        assert checked.counts["events"] > 0
        assert checked.counts["departures"] > 0
        assert checked.counts["blobs_checked"] > 0
        assert checked.counts["slices_checked"] > 0

    def test_verify_is_strictly_read_only_on_disk(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)
        before_bytes = db_path.read_bytes()
        before_digest = hashlib.sha256(before_bytes).hexdigest()

        payload = _cli_json(repo, "index", "--verify", "--source-check", expected=0)
        assert payload["status"] == "verified"

        after_bytes = db_path.read_bytes()
        assert hashlib.sha256(after_bytes).hexdigest() == before_digest
        assert after_bytes == before_bytes

    def test_verify_bounded_since_scope_passes_without_parent_in_store(self, tmp_path):
        repo, commits = _init_repo(tmp_path)
        generation, _ = _build_index(repo, scope="bounded", ref=commits[-1], since=commits[1])

        payload = _cli_json(
            repo, "index", "--verify", "--source-check",
            "--scope", "bounded", "--generation", generation, expected=0,
        )
        assert payload["status"] == "verified"
        assert payload["boundary"]["kind"] == "bounded"
        assert payload["results"][0]["counts"]["commits"] == 3
        assert payload["results"][0]["checks"]["source_check"] == "pass"

    def test_verify_text_output_renders_checks_and_counts(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _build_index(repo)

        code, text = _cli(repo, "index", "--verify", "--source-check")
        assert code == 0, text
        assert "index: verified" in text
        assert "sqlite_integrity=pass" in text
        assert "canonical_records=pass" in text
        assert "relational_invariants=pass" in text
        assert "source_check=pass" in text
        assert "blobs_checked=" in text
        assert "slices_checked=" in text

    def test_verify_reports_policy_incompatible_without_false_failure(self, tmp_path, monkeypatch):
        repo, _ = _init_repo(tmp_path)
        generation, _ = _build_index(repo)

        # Simulate a newer parser policy fingerprint while stored index remains valid.
        monkeypatch.setattr(verify.evidence, "parse_fingerprint", lambda: b"\xff" * 32)

        with CommittedRepo(repo.root) as committed:
            report, _, _, _ = verify.verify_generation(committed, "default", generation)
        assert report.ok
        assert report.status == "verified"
        assert report.policy_compatible is False

        code, text = _cli(repo, "index", "--verify")
        assert code == 0
        assert "policy_compatible=false" in text


class TestFaultInjection:
    def test_detects_tampered_version_canonical_payload_byte(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT id, canonical_payload FROM version LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        ver_id, payload_bytes = row
        flipped = bytearray(payload_bytes)
        flipped[-1] ^= 0x01
        _tamper_db(db_path, "UPDATE version SET canonical_payload = ? WHERE id = ?", (bytes(flipped), ver_id))

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["status"] == "verification_failed"
        assert result["error"]["code"] == "verification_failed"
        report = result["results"][0]
        assert report["checks"]["canonical_records"] == "fail"
        assert any(f["table"] == "version" and f["record_id"] == ver_id for f in report["findings"])

    def test_detects_tampered_version_repr_meta(self, tmp_path):
        from gita.index.store import IndexStoreError

        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT id, repr_meta FROM version LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        ver_id, meta_bytes = row
        flipped = bytearray(meta_bytes)
        flipped[0] ^= 0x01
        _tamper_db(db_path, "UPDATE version SET repr_meta = ? WHERE id = ?", (bytes(flipped), ver_id))

        with IndexStore.open(db_path) as store:
            with pytest.raises(IndexStoreError) as exc:
                store.get_version(ver_id)
            assert exc.value.code == "corrupt"

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["status"] == "verification_failed"
        report = result["results"][0]
        assert report["checks"]["canonical_records"] == "fail"
        assert any(f["table"] == "version" and f["record_id"] == ver_id for f in report["findings"])

    def test_detects_tampered_parse_result_canonical_payload(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT id, canonical_payload FROM parse_result LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        parse_id, payload_bytes = row
        flipped = bytearray(payload_bytes)
        flipped[0] ^= 0xFF
        _tamper_db(db_path, "UPDATE parse_result SET canonical_payload = ? WHERE id = ?", (bytes(flipped), parse_id))

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "verification_failed"
        assert result["results"][0]["checks"]["canonical_records"] == "fail"
        assert any(f["table"] == "parse_result" and f["record_id"] == parse_id
                   for f in result["results"][0]["findings"])

    def test_detects_tampered_event_canonical_payload(self, tmp_path):
        from gita.index.model import canonical_encode, compress_payload, decode_stored_fields

        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT id, canonical_payload FROM event LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        event_id, payload = row
        _, fields = decode_stored_fields(payload, "evt1")
        tampered = list(fields)
        tampered[7] = 0 if tampered[7] else 1
        tampered_blob = compress_payload(canonical_encode("evt1", tuple(tampered)))
        _tamper_db(db_path, "UPDATE event SET canonical_payload = ? WHERE id = ?", (tampered_blob, event_id))

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "verification_failed"
        assert any(f["table"] == "event" and f["record_id"] == event_id
                   for f in result["results"][0]["findings"])

    def test_detects_broken_file_state_interval_gap(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        generation, db_path = _build_index(repo)

        # Delete a closed file_state interval to leave a gap in per-path sequence coverage
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT id FROM file_state WHERE generation_id = ? AND to_seq IS NOT NULL LIMIT 1",
            (generation,),
        ).fetchone()
        conn.close()
        assert row is not None
        _tamper_db(db_path, "DELETE FROM file_state WHERE id = ?", (row[0],))

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "invariant_failure"
        assert result["results"][0]["checks"]["relational_invariants"] == "fail"
        assert any(f["code"] == "invariant_failure" for f in result["results"][0]["findings"])

    def test_detects_missing_frontier_entry(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        generation, db_path = _build_index(repo)

        _tamper_db(
            db_path,
            "DELETE FROM frontier WHERE generation_id = ? AND path = (SELECT path FROM frontier WHERE generation_id = ? LIMIT 1)",
            (generation, generation),
        )

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "invariant_failure"
        assert result["results"][0]["checks"]["relational_invariants"] == "fail"
        assert any(f["table"] == "frontier" for f in result["results"][0]["findings"])

    def test_detects_broken_membership_parent_chain(self, tmp_path):
        repo, commits = _init_repo(tmp_path)
        generation, db_path = _build_index(repo)

        # Point sequence 2's parent_digest at sequence 0 (a real commit in commit_object, but wrong parent)
        _tamper_db(
            db_path,
            "UPDATE membership SET parent_digest = ? WHERE generation_id = ? AND sequence = 2",
            (bytes.fromhex(commits[0]), generation),
        )

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "invariant_failure"
        assert result["results"][0]["checks"]["relational_invariants"] == "fail"
        assert any(f["table"] == "membership" for f in result["results"][0]["findings"])

    def test_detects_unfinished_gc_guard(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        _tamper_db(db_path, "INSERT INTO gc_guard (id) VALUES (1)")

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "corrupt"

    def test_detects_corrupt_sqlite_file(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        db_path.write_bytes(b"not a valid sqlite database header" * 20)

        result = _cli_json(repo, "index", "--verify", expected=5)
        assert result["error"]["code"] == "corrupt"


class TestSourceCheckFaults:
    def test_source_check_detects_forged_blob_digest_while_offline_checks_pass(self, tmp_path, monkeypatch):
        repo, _ = _init_repo(tmp_path)
        _build_index(repo)

        original_read = CommittedRepo.read_object

        def forged_read(self, oid):
            obj = original_read(self, oid)
            if obj is not None and obj.object_type == "blob" and b"validate_token" in obj.data:
                # Same length so byte_length matches, but content bytes differ -> source_digest fails
                tampered = obj.data.replace(b"validate_token", b"Xalidate_token", 1)
                return GitObject(obj.oid, obj.object_type, tampered)
            return obj

        monkeypatch.setattr(CommittedRepo, "read_object", forged_read)

        result = _cli_json(repo, "index", "--verify", "--source-check", expected=5)
        assert result["status"] == "verification_failed"
        assert result["error"]["code"] == "verification_failed"
        report = result["results"][0]
        assert report["checks"] == {
            "sqlite_integrity": "pass",
            "canonical_records": "pass",
            "relational_invariants": "pass",
            "source_check": "fail",
        }
        assert any(f["check"] == "source_check" and f["table"] == "version" for f in report["findings"])

    def test_source_check_reports_source_unavailable_on_missing_git_blob(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        generation, db_path = _build_index(repo)

        # Pick a parsed blob stored as a loose Git object and remove it
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT blob_digest FROM parse_result LIMIT 1",
        ).fetchone()
        conn.close()
        assert row is not None
        blob_hex = row[0].hex()
        loose = repo.root / ".git" / "objects" / blob_hex[:2] / blob_hex[2:]
        assert loose.is_file()
        os.chmod(loose, 0o666)
        loose.unlink()

        # Without --source-check, offline verification still passes (exit 0)
        offline = _cli_json(repo, "index", "--verify", "--generation", generation, expected=0)
        assert offline["status"] == "verified"

        # With --source-check, missing blob produces source_unavailable (exit 4)
        checked = _cli_json(repo, "index", "--verify", "--source-check", "--generation", generation, expected=4)
        assert checked["status"] == "source_unavailable"
        assert checked["error"]["code"] == "source_unavailable"
        report = checked["results"][0]
        assert report["checks"]["source_check"] == "fail"
        assert any(f["code"] == "source_unavailable" and f["record_id"] == blob_hex
                   for f in report["findings"])


class TestErrorAndSurfaceContracts:
    def test_unbuilt_index_returns_not_built_without_creating_storage(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        index_dir = IndexStore.locate(repo).parent
        assert not index_dir.exists()

        result = _cli_json(repo, "index", "--verify", expected=3)
        assert result["error"]["code"] == "not_built"
        assert not index_dir.exists()

    def test_wrong_scope_and_collected_generation_errors(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        gen_a, _ = _build_index(repo, scope="alpha")
        _build_index(repo, scope="beta")

        wrong_scope = _cli_json(
            repo, "index", "--verify", "--scope", "beta", "--generation", gen_a, expected=2,
        )
        assert wrong_scope["error"]["code"] == "outside_scope"

        # Rebuild alpha so the new generation has no predecessor, making gen_a eligible for --gc
        (repo.root / "extra.py").write_bytes(b"def extra():\n    return 1\n")
        repo._run("add", "-A")
        repo._run("commit", "-q", "-m", "5: extra")
        _cli_json(repo, "index", "--scope", "alpha", "--rebuild", "--workers", "1", expected=0)
        _cli_json(repo, "index", "--gc", "--scope", "alpha", "--generation", gen_a, expected=0)

        gone = _cli_json(
            repo, "index", "--verify", "--scope", "alpha", "--generation", gen_a, expected=3,
        )
        assert gone["error"]["code"] == "generation_gone"

    def test_api_and_mcp_surface_findings_on_tampered_index(self, tmp_path):
        repo, _ = _init_repo(tmp_path)
        _, db_path = _build_index(repo)

        ok_mcp = index_tool(str(repo.root), action="verify", source_check=True)
        assert ok_mcp["status"] == "verified"
        assert ok_mcp["error"] is None
        assert ok_mcp["results"][0]["checks"]["source_check"] == "pass"

        # Tamper a version canonical payload and verify both Python API & MCP surface findings
        conn = sqlite3.connect(db_path)
        ver_id, raw = conn.execute("SELECT id, canonical_payload FROM version LIMIT 1").fetchone()
        conn.close()
        bad = bytearray(raw)
        bad[0] ^= 0x55
        _tamper_db(db_path, "UPDATE version SET canonical_payload = ? WHERE id = ?", (bytes(bad), ver_id))

        api_res = api.index(str(repo.root), action="verify")
        assert api_res["status"] == "verification_failed"
        assert api_res["error"]["code"] == "verification_failed"
        assert api_res["results"][0]["findings"]

        mcp_res = index_tool(str(repo.root), action="verify")
        assert mcp_res["status"] == "verification_failed"
        assert mcp_res["error"]["code"] == "verification_failed"
        assert mcp_res["results"][0]["findings"]
