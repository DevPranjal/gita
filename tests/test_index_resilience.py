"""WI-03 tests: fault-isolated parse timeouts, chunked checkpoints, and TTY progress."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from gita import api
from gita.cli import main
from gita.cli.indexed import _tty_progress
from gita.index import builder, query, verify
from gita.index.store import IndexStore
from gita.index.worker import EvidenceWorkerError
from gita.vcs.git import CommittedRepo


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    return root


def _commit_files(root: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _run_cli(root: Path, *argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    code = main(["-C", str(root), *argv], out=buf)
    return code, buf.getvalue()


class _FakeTTY(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.mark.parametrize("workers", (1, 2), ids=("serial", "parallel"))
def test_parse_timeout_isolated_as_explicit_coverage_gap_and_not_cached(tmp_path, monkeypatch, workers):
    """Default build records parse_timeout as status=unknown gap without caching or aborting."""
    root = _init_repo(tmp_path / f"timeout-{workers}")
    _commit_files(
        root,
        {
            "a_good.py": "def alpha(x):\n    return x + 1\n",
            "m_hang.py": "def hang_me(x):\n    return x * 2\n",
            "z_after.py": "def omega(x):\n    return x - 1\n",
        },
        "initial three files",
    )

    original_parse = builder.EvidenceWorker.parse
    seen_after_timeout: list[bytes] = []

    def flaky_parse(worker, source, path, *args, **kwargs):
        if path == b"m_hang.py":
            # Simulate worker closing itself on timeout, just like real EvidenceWorker.parse.
            worker.close()
            raise EvidenceWorkerError("resource_limit", "simulated parse timeout")
        result = original_parse(worker, source, path, *args, **kwargs)
        seen_after_timeout.append(path)
        return result

    monkeypatch.setattr(builder.EvidenceWorker, "parse", flaky_parse)

    db_path = root / ".git" / "gita" / "index.sqlite"
    with CommittedRepo(root) as repository, IndexStore.create(db_path) as store:
        result = builder.build(
            repository, store,
            limits=builder.BuildLimits(workers=workers, strict_parse=False),
        )
        assert result.status == "partial"
        assert result.timeouts == 1
        assert result.parsed_files == 2
        assert b"a_good.py" in seen_after_timeout
        assert b"z_after.py" in seen_after_timeout

        # Timed-out file is status='unknown' with NULL parse_id and NEVER cached in parse_result.
        states = {row["path"]: row for row in store.file_states(result.generation, 0)}
        assert states[b"a_good.py"]["status"] == "present"
        assert states[b"z_after.py"]["status"] == "present"
        assert states[b"m_hang.py"]["status"] == "unknown"
        assert states[b"m_hang.py"]["parse_id"] is None
        assert store.connection.execute(
            "SELECT count(*) FROM parse_result WHERE path = ?", (b"m_hang.py",),
        ).fetchone()[0] == 0

        # Explicit coverage gap is recorded and counted.
        cov_row = store.connection.execute(
            "SELECT category, reason FROM coverage WHERE generation_id = ? AND path = ?",
            (result.generation, b"m_hang.py"),
        ).fetchone()
        assert tuple(cov_row) == ("extraction", "parse_timeout")

    # Query API exposes partial coverage and working entities from healthy files.
    with CommittedRepo(root) as repository:
        with query.open_index(repository) as session:
            cov = session._coverage(0)
            assert cov["status"] == "partial"
            assert cov["gaps"] >= 1
            assert session.resolve("alpha")["status"] == "unique"
            assert session.resolve("omega")["status"] == "unique"
            assert session.resolve("hang_me")["status"] == "not_found"

        # F4 verifier must pass completely on a generation containing parse_timeout gaps.
        report, _, _, _ = verify.verify_generation(repository, source_check=True)
        assert report.ok, report.findings


def test_strict_parse_rolls_back_on_timeout_via_cli_and_api(tmp_path, monkeypatch):
    """--strict-parse restores strict fail-closed rollback on parse timeout."""
    root = _init_repo(tmp_path / "strict-parse")
    _commit_files(root, {"good.py": "def ok():\n    return 1\n", "bad.py": "def slow():\n    return 2\n"}, "init")

    original_parse = builder.EvidenceWorker.parse

    def timeout_bad(worker, source, path, *args, **kwargs):
        if path == b"bad.py":
            raise EvidenceWorkerError("resource_limit", "strict timeout")
        return original_parse(worker, source, path, *args, **kwargs)

    monkeypatch.setattr(builder.EvidenceWorker, "parse", timeout_bad)

    code, out = _run_cli(root, "index", "--strict-parse", "--json")
    assert code != 0
    payload = json.loads(out)
    assert payload["error"]["code"] == "resource_limit"
    assert payload["generation"] is None

    # Default (non-strict) CLI succeeds with partial coverage and reports timeouts=1.
    code_ok, out_ok = _run_cli(root, "index", "--json")
    assert code_ok == 0
    payload_ok = json.loads(out_ok)
    assert payload_ok["status"] == "partial"
    assert payload_ok["coverage"]["gaps"] >= 1
    assert payload_ok["results"][0]["timeouts"] == 1


def test_chunked_checkpoint_build_matches_single_shot_and_resumes_after_interrupt(tmp_path, monkeypatch):
    """Chunked checkpoints produce identical semantics and resume cleanly after interruption."""
    root = _init_repo(tmp_path / "checkpointed")
    commits = []
    for i in range(25):
        sha = _commit_files(
            root,
            {
                "calc.py": f"def compute(n):\n    return n + {i}\n",
                f"mod_{i % 5}.py": f"def helper_{i % 5}():\n    return {i}\n",
            },
            f"commit {i}",
        )
        commits.append(sha)

    # 1. Compare chunked (checkpoint_every=10 -> 3 chunks, 2 intermediate checkpoints) vs unchunked.
    db_single = tmp_path / "single.sqlite"
    db_chunked = tmp_path / "chunked.sqlite"
    with CommittedRepo(root) as repository:
        with IndexStore.create(db_single) as s1:
            r1 = builder.build(
                repository, s1,
                limits=builder.BuildLimits(workers=1, checkpoint_every=None),
            )
            assert r1.checkpoints == 0 and r1.commits == 25
            single_eids = {
                row["eid"] for row in s1.connection.execute(
                    "SELECT DISTINCT e.eid FROM generation_event ge JOIN event e ON e.id = ge.event_id "
                    "WHERE ge.generation_id = ?", (r1.generation,),
                )
            }
        with IndexStore.create(db_chunked) as s2:
            r2 = builder.build(
                repository, s2,
                limits=builder.BuildLimits(workers=1, checkpoint_every=10),
            )
            assert r2.checkpoints == 2 and r2.commits == 25
            assert r2.tip == r1.tip
            chunked_eids = {
                row["eid"] for row in s2.connection.execute(
                    "SELECT DISTINCT e.eid FROM generation_event ge JOIN event e ON e.id = ge.event_id "
                    "WHERE ge.generation_id = ?", (r2.generation,),
                )
            }
            assert chunked_eids == single_eids

    # 2. Interrupt during chunk 2 (at commit sequence 14) and verify resume skips commits 0..9.
    db_resume = root / ".git" / "gita" / "index.sqlite"
    original_advance = builder._Builder.advance
    interrupted_once = {"done": False}

    def interrupt_at_14(self, sequence, commit):
        if sequence == 14 and not interrupted_once["done"]:
            interrupted_once["done"] = True
            raise KeyboardInterrupt("simulated SIGINT mid-build")
        return original_advance(self, sequence, commit)

    monkeypatch.setattr(builder._Builder, "advance", interrupt_at_14)

    with CommittedRepo(root) as repository, IndexStore.create(db_resume) as store:
        with pytest.raises(KeyboardInterrupt):
            builder.build(
                repository, store,
                limits=builder.BuildLimits(workers=1, checkpoint_every=10),
            )
        # First checkpoint (commits 0..9) is published and has zero staging leftovers!
        published = store.published_generation("default")
        assert published is not None
        assert store.connection.execute(
            "SELECT count(*) FROM generation WHERE state = 'staging'",
        ).fetchone()[0] == 0
        assert len(store.members(published)) == 10

    # Resume build: assert commits 0..9 are NEVER re-advanced!
    resumed_sequences: list[int] = []

    def track_resume(self, sequence, commit):
        resumed_sequences.append(sequence)
        return original_advance(self, sequence, commit)

    monkeypatch.setattr(builder._Builder, "advance", track_resume)

    with CommittedRepo(root) as repository, IndexStore.open(db_resume, read_only=False) as store:
        resumed = builder.build(
            repository, store,
            limits=builder.BuildLimits(workers=1, checkpoint_every=10),
        )
        assert resumed.commits == 25
        assert resumed_sequences == list(range(10, 25))
        assert resumed.tip.digest.hex() == commits[-1]

    # F4 verifier validates the checkpoint-resumed generation completely.
    with CommittedRepo(root) as repository:
        report, _, _, _ = verify.verify_generation(repository, source_check=True)
        assert report.ok, report.findings


def test_progress_callback_and_tty_stderr_only(tmp_path):
    """Progress callback reports monotonic commits; TTY writes to stderr only, never non-TTY."""
    root = _init_repo(tmp_path / "progress")
    for i in range(5):
        _commit_files(root, {"app.py": f"def run():\n    return {i}\n"}, f"step {i}")

    events: list[builder.BuildProgress] = []
    db_path = tmp_path / "progress.sqlite"
    with CommittedRepo(root) as repository, IndexStore.create(db_path) as store:
        builder.build(
            repository, store,
            limits=builder.BuildLimits(workers=1, checkpoint_every=2),
            progress=events.append,
        )
    assert events
    assert events[-1].phase == "done"
    assert events[-1].done == 5 and events[-1].total == 5
    assert any(ev.phase == "checkpoint" for ev in events)

    # Non-TTY stream gets no progress callback.
    assert _tty_progress("default", err=_FakeTTY(False)) is None

    # TTY stream receives concise progress output ending in newline.
    tty = _FakeTTY(True)
    cb = _tty_progress("default", err=tty)
    assert cb is not None
    cb(builder.BuildProgress(done=2, total=5, parsed=2, cached=0, timeouts=1, checkpoints=1,
                             elapsed_seconds=1.2, phase="checkpoint"))
    cb(builder.BuildProgress(done=5, total=5, parsed=5, cached=0, timeouts=1, checkpoints=2,
                             elapsed_seconds=2.5, phase="done"))
    rendered = tty.getvalue()
    assert "gita index [default]: 5/5 commits" in rendered
    assert "1 timeout" in rendered
    assert rendered.endswith("\n")


def test_cli_rejects_resilience_flags_on_diagnostic_actions(tmp_path):
    root = _init_repo(tmp_path / "cli-flags")
    _commit_files(root, {"a.py": "def f():\n    return 1\n"}, "init")
    for flag in ("--strict-parse", "--checkpoint", "50"):
        pass
    code1, out1 = _run_cli(root, "index", "--status", "--strict-parse", "--json")
    assert code1 != 0
    assert json.loads(out1)["error"]["code"] == "invalid_options"

    code2, out2 = _run_cli(root, "index", "--status", "--checkpoint", "50", "--json")
    assert code2 != 0
    assert json.loads(out2)["error"]["code"] == "invalid_options"

    # --checkpoint 0 disables chunking cleanly via CLI and SDK.
    code3, out3 = _run_cli(root, "index", "--checkpoint", "0", "--json")
    assert code3 == 0
    assert json.loads(out3)["status"] == "ready"

    sdk_res = api.index(str(root), action="build", checkpoint_every=0)
    assert sdk_res["status"] == "ready"
