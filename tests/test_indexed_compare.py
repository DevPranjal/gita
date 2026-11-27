"""Indexed compare: the strict engine answering the `what changed` question.

Written against the contract, not the implementation: these assert that the
indexed path produces the same vocabulary the context layer consumes, and that
it refuses rather than guesses when it cannot serve a request.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from gita.diff.changes import ChangeKind
from gita.index import compare as indexed_compare


def _occurrence(path, names, start=1, end=5, definition="def1_x"):
    return {"path": path, "names": list(names), "definition_id": definition,
            "span": {"start_byte": 0, "end_byte": 10,
                     "start_line": start, "end_line": end}}


class TestEventClassification:
    """Indexed event flags carry more detail than the context vocabulary, so
    the mapping has to choose, and the choice is what a caller needs first."""

    def kind(self, flags, source=True, destination=True):
        event = {"flags": tuple(flags), "material": True,
                 "source": _occurrence("a.py", ["f"]) if source else None,
                 "destination": _occurrence("a.py", ["f"]) if destination else None}
        return indexed_compare._classify(event)

    def test_birth_is_added(self):
        assert self.kind([], source=False) is ChangeKind.ADDED

    def test_departure_is_removed(self):
        assert self.kind([], destination=False) is ChangeKind.REMOVED

    def test_rename_outranks_a_body_edit(self):
        """A caller needs the name change first; the body edit is secondary."""
        assert self.kind(["renamed", "body_changed"]) is ChangeKind.RENAMED

    def test_move_outranks_a_body_edit(self):
        assert self.kind(["moved", "body_changed"]) is ChangeKind.MOVED

    def test_signature_change_outranks_body(self):
        assert self.kind(["signature_changed", "body_changed"]) \
            is ChangeKind.SIGNATURE_CHANGED

    def test_own_content_counts_as_a_body_change(self):
        assert self.kind(["own_content_changed"]) is ChangeKind.BODY_CHANGED

    def test_descendant_change_counts_as_a_body_change(self):
        assert self.kind(["descendant_changed"]) is ChangeKind.BODY_CHANGED

    def test_cosmetic_stays_noise(self):
        assert self.kind(["cosmetic"]) is ChangeKind.COSMETIC

    def test_mode_change_alone_is_noise(self):
        """A permission bit is not a change to the code."""
        assert self.kind(["mode_changed"]) is ChangeKind.COSMETIC

    def test_no_flags_is_unchanged(self):
        assert self.kind([]) is ChangeKind.UNCHANGED

    def test_an_unknown_flag_does_not_become_a_body_change(self):
        """A flag this mapping has never seen must not be silently folded into
        a familiar kind -- that would report a fact nobody established."""
        assert self.kind(["representation_unknown"]) is not ChangeKind.BODY_CHANGED


class TestSimilarityIsNeverReported:
    def test_indexed_changes_carry_no_similarity_score(self):
        """The strict engine does not accept similarity as identity, so there
        is no score behind its pairings and inventing one would misdescribe how
        the match was made."""
        class _Version:
            id = "ver1_x"
            source_digest = b"\x01\x02"
            signature = ("def", "f")
            body = ("return",)

        class _Definition:
            kind = "function"
            names = ("f",)
            parent_id = None
            synthetic_root = False

        class _Session:
            def _definition(self, identifier):
                return _Definition(), _Version()

        event = {"flags": ("body_changed",), "material": True,
                 "source": _occurrence("a.py", ["f"]),
                 "destination": _occurrence("a.py", ["f"])}
        change = indexed_compare._change(_Session(), event)
        assert change.similarity is None
        assert change.kind is ChangeKind.BODY_CHANGED
        assert change.entity.path == "a.py"
        assert change.entity.id == "a.py::f"


class TestCoverageIsSurfaced:
    """Indexed compare inherits the index's completeness. A partial index that
    reports a departure and a birth where a complete one would report an edit
    must say so, or the tool invents a story out of its own gaps."""

    def test_partial_coverage_produces_a_warning(self):
        warning = indexed_compare.coverage_warning(
            {"status": "partial", "gaps": 27})
        assert "partial" in warning and "27" in warning
        assert "removed and added" in warning

    def test_exclusions_alone_are_silent(self):
        """An index that skipped a LICENSE is honestly partial, but nothing
        about that can turn an edit into a delete plus an add. Warning anyway
        fired on every real repository and taught a reader to skip the line."""
        assert indexed_compare.coverage_warning(
            {"status": "partial", "gaps": 0, "uncovered": 27, "excluded": 15}) == ""

    def test_a_real_gap_still_warns_even_beside_exclusions(self):
        """The counterweight: silence must come from there being no gap, not
        from the exclusions being large enough to look reassuring."""
        warning = indexed_compare.coverage_warning(
            {"status": "partial", "gaps": 2, "uncovered": 27, "excluded": 15})
        assert "2 gaps" in warning and "removed and added" in warning

    def test_complete_coverage_is_silent(self):
        assert indexed_compare.coverage_warning({"status": "complete"}) == ""

    def test_absent_coverage_is_silent(self):
        assert indexed_compare.coverage_warning({}) == ""


class TestIndexedDiffRefusesRatherThanGuesses:
    """The two engines disagree about identity by design, so a request the
    indexed engine cannot serve must fail visibly rather than fall through to
    the other one under the same flag."""

    def _repo(self, tmp_path):
        def git(*args):
            # -c rather than relying on ambient config: Git for Windows ships
            # core.safecrlf=true at system level, which makes `git add` refuse
            # the LF bytes written below.
            subprocess.run(["git", "-C", str(tmp_path),
                            "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
                            *args], check=True, capture_output=True)
        (tmp_path / "app.py").write_bytes(b"def handle(x):\n    return x\n")
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        git("add", "-A")
        git("commit", "-q", "-m", "one")
        (tmp_path / "app.py").write_bytes(b"def handle(x, y):\n    return x\n")
        git("add", "-A")
        git("commit", "-q", "-m", "two")
        return tmp_path

    def test_worktree_mode_without_index_refuses_cleanly(self, tmp_path, capsys):
        from gita.cli import main

        repo = self._repo(tmp_path)
        code = main(["-C", str(repo), "diff", "--indexed"])
        assert code == 3
        out = capsys.readouterr().out
        assert "no index" in out
        assert "gita index" in out

    def test_missing_index_names_the_command_that_fixes_it(self, tmp_path, capsys):
        from gita.cli import main

        repo = self._repo(tmp_path)
        code = main(["-C", str(repo), "diff", "HEAD~1", "HEAD", "--indexed"])
        assert code == 3
        out = capsys.readouterr().out
        assert "no index" in out
        assert "gita index" in out, "a refusal without a route wastes a turn"

    def test_the_legacy_engine_still_answers_without_an_index(self, tmp_path):
        from gita.cli import main

        repo = self._repo(tmp_path)
        assert main(["-C", str(repo), "diff", "HEAD~1", "HEAD", "--brief"]) == 0

    def test_indexed_diff_preserves_intent_and_engine_metadata(self, tmp_path, capsys):
        """Generated by AI (UnitTest MCP)."""
        from gita.cli import main

        repo = self._repo(tmp_path)
        assert main(["-C", str(repo), "index", "--scope", "review"]) == 0
        capsys.readouterr()

        assert main(["-C", str(repo), "diff", "HEAD~1", "HEAD", "--indexed",
                     "--scope", "review", "--intent", "handle", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["engine"] == "indexed"
        assert payload["coverage"] is not None
        assert payload["intent"] == "handle"
        assert payload["intent_terms"] == ["handle"]
        assert "handle" in payload["text"]


class TestNetEndpointCompare:
    """Indexed compare must report net endpoint differences, never replayed
    intermediate churn (which belongs to `gita history base head --indexed`)."""

    def _commit_timeline(self, root, snapshots):
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(root),
                 "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
                 *args], check=True, capture_output=True,
            ).stdout.decode("ascii").strip()

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        commits = []
        for idx, files in enumerate(snapshots):
            for existing in list(root.rglob("*")):
                if existing.is_file() and ".git" not in existing.parts:
                    existing.unlink()
            for rel, content in files.items():
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            git("add", "-A")
            git("commit", "-q", "-m", f"step {idx}")
            commits.append(git("rev-parse", "HEAD"))
        return commits

    def test_reverted_edit_and_transient_entity_vanish_from_net_diff(self, tmp_path):
        from gita.cli import main
        from gita.vcs.git import CommittedRepo

        orig = b"def shipping_cost(subtotal):\n    return 0 if subtotal >= 7500 else 599\n"
        edited = b"def shipping_cost(subtotal):\n    return 0 if subtotal >= 5000 else 499\n"
        transient = b"\ndef temp_promo(x):\n    return x - 100\n"
        commits = self._commit_timeline(tmp_path, (
            {"pricing.py": orig},
            {"pricing.py": edited + transient},
            {"pricing.py": orig},
        ))
        assert main(["-C", str(tmp_path), "index"]) == 0

        with CommittedRepo(tmp_path) as repo:
            changeset, coverage = indexed_compare.compare(repo, commits[0], commits[2])
            assert changeset.material() == []
            assert coverage["gaps"] == 0
            # Chronological range history still retains the intermediate edit and revert.
            with indexed_compare.open_index(repo) as session:
                events = session.events_in(commits[0], commits[2])["results"]
                assert any(
                    ev["destination"] and ev["destination"]["names"] == ["shipping_cost"]
                    and "body_changed" in ev["flags"]
                    for ev in events
                )

    def test_multi_commit_edits_collapse_to_one_net_change(self, tmp_path):
        from gita.cli import main
        from gita.vcs.git import CommittedRepo

        def body(n):
            return f"def compute(x):\n    return x + {n}\n\ndef untouched(y):\n    return y * 2\n".encode("ascii")

        commits = self._commit_timeline(tmp_path, tuple({"calc.py": body(i)} for i in range(5)))
        assert main(["-C", str(tmp_path), "index"]) == 0

        with CommittedRepo(tmp_path) as repo:
            changeset, _ = indexed_compare.compare(repo, commits[0], commits[4])
            material = changeset.material()
            assert len(material) == 1
            change = material[0]
            assert change.kind is ChangeKind.BODY_CHANGED
            assert change.entity.id == "calc.py::compute"
            assert change.previous is not None and change.current is not None
            assert change.previous.content_hash != change.current.content_hash

    def test_move_then_edit_and_equal_or_reverse_endpoints(self, tmp_path):
        from gita.cli import main
        from gita.vcs.git import CommittedRepo

        fn_v1 = (
            b"def estimate_delivery(distance, express):\n"
            b"    base_days = 1 if express else 4\n"
            b"    return base_days + distance // 500\n"
        )
        fn_v2 = (
            b"def estimate_delivery(distance, express):\n"
            b"    base_days = 1 if express else 5\n"
            b"    return base_days + distance // 400\n"
        )
        commits = self._commit_timeline(tmp_path, (
            {"orders.py": fn_v1, "shipping.py": b"def helper():\n    return 1\n"},
            {"orders.py": b"def stub():\n    return 0\n", "shipping.py": b"def helper():\n    return 1\n\n" + fn_v1},
            {"orders.py": b"def stub():\n    return 0\n", "shipping.py": b"def helper():\n    return 1\n\n" + fn_v2},
        ))
        assert main(["-C", str(tmp_path), "index"]) == 0

        with CommittedRepo(tmp_path) as repo:
            # Move in commit 1 + body edit in commit 2 => single net MOVED change with body_changed=True.
            changeset, _ = indexed_compare.compare(repo, commits[0], commits[2])
            moved = [c for c in changeset.material() if c.entity.name == "estimate_delivery"]
            assert len(moved) == 1
            assert moved[0].kind is ChangeKind.MOVED
            assert moved[0].body_changed is True
            assert moved[0].previous.path == "orders.py"
            assert moved[0].current.path == "shipping.py"

            # Equal endpoints produce an empty diff.
            empty, _ = indexed_compare.compare(repo, commits[2], commits[2])
            assert empty.material() == []

            # Reverse endpoints invert added <-> removed cleanly.
            rev, _ = indexed_compare.compare(repo, commits[2], commits[0])
            stub_changes = [c for c in rev.material() if c.entity.name == "stub"]
            assert len(stub_changes) == 1 and stub_changes[0].kind is ChangeKind.REMOVED


class TestWorktreeOverlay:
    """WI-06: Live working-tree overlay on top of a warm committed index."""

    def _init_indexed_repo(self, root):
        def git(*args):
            subprocess.run(
                ["git", "-C", str(root),
                 "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
                 *args], check=True, capture_output=True,
            )

        from gita.cli import main

        (root / "app.py").write_bytes(
            b"def handle(x):\n    return x + 1\n\n"
            b"def untouched(y):\n    return y * 2\n"
        )
        (root / "stable.py").write_bytes(
            b"def stable_fn(z):\n    return z + 10\n"
        )
        (root / "mover.py").write_bytes(
            b"def migrate_me(items, factor):\n"
            b"    total = sum(items)\n"
            b"    return total * factor\n"
        )
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        git("add", "-A")
        git("commit", "-q", "-m", "initial")
        assert main(["-C", str(root), "index"]) == 0
        return root

    def test_overlay_parses_only_dirty_files_and_leaves_sqlite_untouched(self, tmp_path, monkeypatch, capsys):
        from gita.cli import main
        from gita.index import evidence
        from gita.index.store import IndexStore
        from gita.mcp.tools import diff_tool
        from gita.vcs.git import Repo

        repo_root = self._init_indexed_repo(tmp_path)
        db_path = IndexStore.locate(Repo(repo_root))
        db_bytes_before = db_path.read_bytes()

        # Modify app.py (only `handle`), move `migrate_me` into a brand-new untracked file, delete mover.py.
        (repo_root / "app.py").write_bytes(
            b"def handle(x, extra=0):\n    return x + extra + 1\n\n"
            b"def untouched(y):\n    return y * 2\n"
        )
        (repo_root / "mover.py").unlink()
        (repo_root / "new_dest.py").write_bytes(
            b"def migrate_me(items, factor):\n"
            b"    total = sum(items)\n"
            b"    return total * factor\n\n"
            b"def brand_new(a):\n    return a + 42\n"
        )

        parsed_paths = []
        original_parse = evidence._parse_evidence

        def spy_parse(source, path, *args, **kwargs):
            parsed_paths.append(path)
            return original_parse(source, path, *args, **kwargs)

        monkeypatch.setattr(evidence, "_parse_evidence", spy_parse)
        capsys.readouterr()
        assert main(["-C", str(repo_root), "diff", "--indexed", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)

        # Zero parsing of unchanged committed files (`stable.py`) or committed `base`.
        assert set(parsed_paths) == {b"app.py", b"new_dest.py"}
        assert payload["engine"] == "indexed"
        assert payload["coverage"]["working_tree"] == "overlay"
        by_id = {c["id"]: c for c in payload["changes"]}
        assert "app.py::handle" in by_id and by_id["app.py::handle"]["kind"] == "signature_changed"
        assert "app.py::untouched" not in by_id
        assert "stable.py::stable_fn" not in by_id
        assert "new_dest.py::migrate_me" in by_id and by_id["new_dest.py::migrate_me"]["kind"] == "moved"
        assert "new_dest.py::brand_new" in by_id and by_id["new_dest.py::brand_new"]["kind"] == "added"

        # MCP diff_tool with head=None and indexed=True uses the same overlay.
        mcp_res = diff_tool(str(repo_root), base="HEAD", head=None, indexed=True)
        assert "error" not in mcp_res
        assert mcp_res["engine"] == "indexed"
        assert mcp_res["coverage"]["working_tree"] == "overlay"
        assert any(c["id"] == "app.py::handle" for c in mcp_res["changes"])

        # Index storage was never written to.
        assert db_path.read_bytes() == db_bytes_before

    def test_clean_worktree_parses_nothing_and_dirty_syntax_error_reports_gap(self, tmp_path, monkeypatch):
        from gita.index import evidence
        from gita.index.overlay import compare_worktree
        from gita.vcs.git import Repo

        repo_root = self._init_indexed_repo(tmp_path)
        parsed = []
        original_parse = evidence._parse_evidence

        def spy(source, path, *args, **kwargs):
            parsed.append(path)
            return original_parse(source, path, *args, **kwargs)

        monkeypatch.setattr(evidence, "_parse_evidence", spy)
        clean_cs, clean_cov = compare_worktree(Repo(repo_root), "HEAD")
        assert clean_cs.material() == []
        assert clean_cov["working_tree"] == "overlay"
        assert parsed == []

        (repo_root / "app.py").write_bytes(b"def broken(:\n")
        err_cs, err_cov = compare_worktree(Repo(repo_root), "HEAD")
        assert err_cs.parse_errors == 1
        assert err_cov["gaps"] >= 1
        assert err_cov["status"] == "partial"

    def test_indexed_and_overlay_synthetic_module_ids_match_extractor(self, tmp_path):
        from gita.index.compare import compare
        from gita.index.overlay import compare_worktree
        from gita.vcs.git import Repo

        repo_root = self._init_indexed_repo(tmp_path)
        (repo_root / "extra.py").write_bytes(b"def extra_fn(x):\n    return x + 1\n")
        overlay_cs, _ = compare_worktree(Repo(repo_root), "HEAD")
        modules = [c.entity for c in overlay_cs.material() if c.entity.synthetic]
        funcs = [c.entity for c in overlay_cs.material() if c.entity.name == "extra_fn"]
        assert len(modules) == 1 and modules[0].id == "extra.py" and modules[0].parent_id is None
        assert len(funcs) == 1 and funcs[0].id == "extra.py::extra_fn" and funcs[0].parent_id == "extra.py"

        subprocess.run(["git", "-C", str(repo_root), "add", "extra.py"], check=True)
        subprocess.run(["git", "-C", str(repo_root), "commit", "-qm", "add extra"], check=True)
        from gita.cli import main
        from gita.vcs.git import CommittedRepo
        assert main(["-C", str(repo_root), "index"]) == 0
        with CommittedRepo(repo_root) as committed:
            cmp_cs, _ = compare(committed, "HEAD^", "HEAD")
        cmp_mods = [c.entity for c in cmp_cs.material() if c.entity.synthetic]
        cmp_fns = [c.entity for c in cmp_cs.material() if c.entity.name == "extra_fn"]
        assert len(cmp_mods) == 1 and cmp_mods[0].id == "extra.py" and cmp_mods[0].parent_id is None
        assert len(cmp_fns) == 1 and cmp_fns[0].id == "extra.py::extra_fn" and cmp_fns[0].parent_id == "extra.py"

