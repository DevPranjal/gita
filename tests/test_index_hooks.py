"""Tests for WI-10 opt-in Git auto-index hooks and read-only staleness UX."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gita import api
from gita.cli import main
from gita.index import hooks
from gita.index.store import IndexStore
from gita.vcs.git import Repo


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("GIT_AUTHOR_NAME", "Test User")
    full_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    full_env.setdefault("GIT_COMMITTER_NAME", "Test User")
    full_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        full_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        check=True,
    )


def _commit_file(repo_path: Path, rel: str, content: str, message: str, *, env: dict[str, str] | None = None) -> str:
    target = repo_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo_path, "add", rel, env=env)
    _git(repo_path, "commit", "-m", message, env=env)
    return _git(repo_path, "rev-parse", "HEAD", env=env).stdout.strip()


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-b", "main")
    _commit_file(
        repo_dir,
        "app.py",
        "def alpha(x):\n    return x + 1\n",
        "initial commit",
    )
    return repo_dir


def _run_cli(repo_dir: Path, *args: str, capsys) -> tuple[int, str]:
    code = main(["-C", str(repo_dir), *args])
    out = capsys.readouterr().out
    return code, out


class TestHookInstallation:
    def test_install_idempotent_update_and_uninstall_clean(self, sample_repo: Path, capsys):
        repo = Repo(sample_repo)
        hooks_dir = hooks.resolve_hooks_dir(repo)

        # Initial status reports not_installed
        before = hooks.hook_status(repo)
        assert before["status"] == "not_installed"
        assert set(before["missing"]) == set(hooks.HOOK_NAMES)

        # Install via CLI
        code, out = _run_cli(sample_repo, "index", "--install-hook", "--json", capsys=capsys)
        assert code == 0
        payload = json.loads(out)
        assert payload["status"] == "installed"
        info = payload["results"][0]
        assert info["scope"] == "default"
        assert set(info["installed"]) == set(hooks.HOOK_NAMES)
        assert info["updated"] == []
        assert info["preserved"] == []

        for name in hooks.HOOK_NAMES:
            hook_file = hooks_dir / name
            assert hook_file.is_file()
            text = hook_file.read_text(encoding="utf-8")
            assert text.startswith("#!/bin/sh\n")
            assert "# >>> gita auto-index (scope=default) >>>" in text
            assert "# <<< gita auto-index <<<" in text
            if os.name != "nt":
                assert hook_file.stat().st_mode & stat.S_IXUSR

        # Re-installing with a different scope updates in place without duplicating blocks
        code, out = _run_cli(
            sample_repo, "index", "--install-hook", "--scope", "release", "--json", capsys=capsys,
        )
        assert code == 0
        updated = json.loads(out)["results"][0]
        assert updated["installed"] == []
        assert set(updated["updated"]) == set(hooks.HOOK_NAMES)

        for name in hooks.HOOK_NAMES:
            text = (hooks_dir / name).read_text(encoding="utf-8")
            assert text.count("# >>> gita auto-index") == 1
            assert text.count("# <<< gita auto-index <<<") == 1
            assert "scope=release" in text

        # Status reflects installed hooks & scope
        after = hooks.hook_status(repo)
        assert after["status"] == "installed"
        assert after["scopes"] == {name: "release" for name in hooks.HOOK_NAMES}

        # Uninstall removes gita-only hook files cleanly
        code, out = _run_cli(sample_repo, "index", "--uninstall-hook", "--json", capsys=capsys)
        assert code == 0
        removed = json.loads(out)["results"][0]
        assert set(removed["removed"]) == set(hooks.HOOK_NAMES)
        assert removed["cleaned"] == []
        for name in hooks.HOOK_NAMES:
            assert not (hooks_dir / name).exists()
        assert hooks.hook_status(repo)["status"] == "not_installed"

    def test_preserves_existing_user_hooks_on_install_and_uninstall(self, sample_repo: Path):
        repo = Repo(sample_repo)
        hooks_dir = hooks.resolve_hooks_dir(repo)
        hooks_dir.mkdir(parents=True, exist_ok=True)
        marker_file = sample_repo / "user_hook_ran.txt"
        existing_script = (
            "#!/bin/sh\n"
            f'printf "user-hook-ok" > "{marker_file.as_posix()}"\n'
        )
        post_commit = hooks_dir / "post-commit"
        post_commit.write_text(existing_script, encoding="utf-8")
        post_commit.chmod(0o755)

        install = hooks.install_hooks(repo, scope="default")
        assert "post-commit" in install.preserved
        combined = post_commit.read_text(encoding="utf-8")
        assert "user-hook-ok" in combined
        assert "# >>> gita auto-index (scope=default) >>>" in combined

        # Real git commit runs BOTH the user hook and exits 0
        _commit_file(
            sample_repo,
            "app.py",
            "def alpha(x):\n    return x + 2\n",
            "second commit",
            env={"GITA_HOOK_SYNC": "1"},
        )
        assert marker_file.read_text(encoding="utf-8") == "user-hook-ok"

        # Uninstall strips ONLY the gita block and preserves the user hook verbatim
        uninstall = hooks.uninstall_hooks(repo)
        assert "post-commit" in uninstall.cleaned
        assert "post-commit" not in uninstall.removed
        assert post_commit.is_file()
        remaining = post_commit.read_text(encoding="utf-8")
        assert "user-hook-ok" in remaining
        assert "gita auto-index" not in remaining

    def test_respects_custom_core_hooks_path_relative_and_absolute(self, sample_repo: Path, tmp_path: Path):
        # Relative core.hooksPath
        _git(sample_repo, "config", "core.hooksPath", ".githooks")
        repo = Repo(sample_repo)
        res = hooks.install_hooks(repo)
        assert res.hooks_dir == (sample_repo / ".githooks").resolve()
        assert (sample_repo / ".githooks" / "post-commit").is_file()
        assert not (sample_repo / ".git" / "hooks" / "post-commit").exists()

        # Absolute core.hooksPath
        abs_dir = (tmp_path / "shared_hooks").resolve()
        _git(sample_repo, "config", "core.hooksPath", str(abs_dir))
        res_abs = hooks.install_hooks(repo)
        assert res_abs.hooks_dir == abs_dir
        assert (abs_dir / "post-merge").is_file()

        # Disabled core.hooksPath (/dev/null) fails explicitly without writing
        _git(sample_repo, "config", "core.hooksPath", "/dev/null")
        with pytest.raises(hooks.HookError) as exc:
            hooks.install_hooks(repo)
        assert exc.value.code == "invalid_options"
        status = hooks.hook_status(repo)
        assert status["status"] == "disabled"

    def test_cli_validation_rejects_build_and_verify_flags_with_hooks(self, sample_repo: Path, capsys):
        for bad_args in (
            ("index", "--install-hook", "--rebuild"),
            ("index", "--install-hook", "--ref", "HEAD"),
            ("index", "--install-hook", "--workers", "2"),
            ("index", "--install-hook", "--source-check"),
            ("index", "--install-hook", "--status"),
            ("index", "--uninstall-hook", "--since", "HEAD"),
        ):
            code, out = _run_cli(sample_repo, *bad_args, "--json", capsys=capsys)
            assert code == 2, f"expected exit 2 for {bad_args}, got {code}: {out}"

    def test_live_git_commit_updates_index_and_never_blocks_or_fails_git(self, sample_repo: Path):
        # Build initial index at commit 1
        built = api.index(str(sample_repo), action="build", provenance=True)
        assert built["status"] == "ready"
        tip1 = built["revision"]["pinned"]["hex"]

        # Install hooks via SDK
        installed = api.index(str(sample_repo), action="install_hook")
        assert installed["status"] == "installed"

        # 1) Synchronous mode verifies deterministic end-to-end hook -> incremental index update
        commit2 = _commit_file(
            sample_repo,
            "app.py",
            "def alpha(x):\n    return x + 10\n\ndef beta(y):\n    return y * 2\n",
            "add beta",
            env={"GITA_HOOK_SYNC": "1"},
        )
        status2 = api.index(str(sample_repo), action="status", provenance=True)
        assert status2["status"] == "ready"
        assert status2["revision"]["pinned"]["hex"] == commit2
        assert status2["revision"]["pinned"]["hex"] != tip1
        assert status2["freshness"]["status"] == "current"
        assert status2["freshness"]["behind_by"] == 0

        # 2) Detached (default) mode returns fast and eventually updates the index in the background
        commit3 = _commit_file(
            sample_repo,
            "app.py",
            "def alpha(x):\n    return x + 10\n\ndef beta(y):\n    return y * 3\n",
            "tweak beta",
        )
        deadline = time.monotonic() + 20.0
        updated_tip = None
        while time.monotonic() < deadline:
            st = api.index(str(sample_repo), action="status", provenance=True)
            updated_tip = st["revision"]["pinned"]["hex"]
            if updated_tip == commit3:
                break
            time.sleep(0.2)
        assert updated_tip == commit3

        # 3) Even if the index store is corrupt, git commit MUST still exit 0
        db_path = IndexStore.locate(Repo(sample_repo))
        db_path.write_bytes(b"corrupt sqlite bytes")
        commit4 = _commit_file(
            sample_repo,
            "app.py",
            "def alpha(x):\n    return x + 99\n",
            "commit while index corrupt",
            env={"GITA_HOOK_SYNC": "1"},
        )
        assert len(commit4) == 40

    def test_post_checkout_runs_on_branch_switch_and_skips_file_checkout(self, sample_repo: Path):
        # Create a second commit on a feature branch, then build on main
        _git(sample_repo, "checkout", "-b", "feature")
        feature_tip = _commit_file(
            sample_repo,
            "app.py",
            "def alpha(x):\n    return x + 50\n",
            "feature commit",
        )
        _git(sample_repo, "checkout", "main")
        main_tip = _git(sample_repo, "rev-parse", "HEAD").stdout.strip()
        assert api.index(str(sample_repo), action="build")["status"] == "ready"
        assert api.index(str(sample_repo), action="install_hook")["status"] == "installed"

        # File-only checkout must not rebuild/change generation
        before_gen = api.index(str(sample_repo), action="status")["generation"]
        (sample_repo / "app.py").write_text("# dirty\n", encoding="utf-8")
        _git(sample_repo, "checkout", "--", "app.py", env={"GITA_HOOK_SYNC": "1"})
        assert api.index(str(sample_repo), action="status")["generation"] == before_gen

        # Branch checkout to feature triggers post-checkout and updates index to feature_tip
        _git(sample_repo, "checkout", "feature", env={"GITA_HOOK_SYNC": "1"})
        status = api.index(str(sample_repo), action="status", provenance=True)
        assert status["revision"]["pinned"]["hex"] == feature_tip
        assert status["revision"]["pinned"]["hex"] != main_tip
        assert status["freshness"]["status"] == "current"

    def test_linked_worktree_installs_hooks_in_common_git_dir(self, sample_repo: Path, tmp_path: Path):
        wt_dir = tmp_path / "linked-wt"
        _git(sample_repo, "worktree", "add", "-b", "wt-branch", str(wt_dir))
        try:
            wt_repo = Repo(wt_dir)
            result = hooks.install_hooks(wt_repo)
            expected_hooks_dir = (sample_repo / ".git" / "hooks").resolve()
            assert result.hooks_dir == expected_hooks_dir
            assert (expected_hooks_dir / "post-commit").is_file()
        finally:
            _git(sample_repo, "worktree", "remove", "--force", str(wt_dir))


class TestStalenessReporting:
    def test_exact_behind_by_and_diverged_without_mutating_store(self, sample_repo: Path, capsys):
        # Build index at commit 1
        built = api.index(str(sample_repo), action="build", provenance=True)
        assert built["freshness"]["status"] == "current"
        assert built["freshness"]["behind_by"] == 0

        # Capture index file bytes before read queries
        db_path = IndexStore.locate(Repo(sample_repo))
        before_bytes = db_path.read_bytes()

        # Advance HEAD by 2 commits without re-indexing
        _commit_file(sample_repo, "app.py", "def alpha(x):\n    return x + 2\n", "commit 2")
        _commit_file(sample_repo, "app.py", "def alpha(x):\n    return x + 3\n", "commit 3")

        # index --status reports exact lag of 2 commits
        status = api.index(str(sample_repo), action="status", provenance=True)
        assert status["freshness"]["status"] == "behind"
        assert status["freshness"]["behind_by"] == 2
        assert status["freshness"]["summary"] == "behind by 2 commits"
        assert status["freshness"]["hooks"]["status"] == "not_installed"

        # Read queries (id, entity, history) surface freshness in both compact and full payloads
        ent = api.entity(str(sample_repo), "alpha")
        assert ent["freshness"]["status"] == "behind"
        assert ent["freshness"]["behind_by"] == 2

        resolved = api.resolve_id(str(sample_repo), "alpha")
        assert resolved["freshness"]["status"] == "behind"
        assert resolved["freshness"]["behind_by"] == 2

        hist = api.history(str(sample_repo), entity="alpha", indexed=True, brief=True)
        assert hist["freshness"]["status"] == "behind"
        assert hist["freshness"]["behind_by"] == 2

        # CLI text output surfaces the concise staleness hint
        code, text = _run_cli(sample_repo, "entity", "alpha", capsys=capsys)
        assert code == 0
        assert "freshness behind by 2 commits (run gita index to update)" in text

        code, status_text = _run_cli(sample_repo, "index", "--status", capsys=capsys)
        assert code == 0
        assert "freshness behind by 2 commits" in status_text
        assert "hooks not_installed" in status_text

        # Switch to a diverged branch (orphan or reset-diverged commit) so pinned tip is not an ancestor
        _git(sample_repo, "checkout", "--orphan", "other-branch")
        _commit_file(sample_repo, "other.py", "def gamma():\n    return 1\n", "orphan branch")

        diverged = api.index(str(sample_repo), action="status", provenance=True)
        assert diverged["freshness"]["status"] == "behind"
        assert diverged["freshness"].get("diverged") is True
        assert diverged["freshness"]["behind_by"] is None
        assert "diverged" in diverged["freshness"]["summary"]

        code, div_text = _run_cli(sample_repo, "index", "--status", capsys=capsys)
        assert code == 0
        assert "diverged from HEAD" in div_text
        assert "--rebuild" in div_text

        # Verify zero storage mutations occurred across all read queries
        assert db_path.read_bytes() == before_bytes

    def test_compact_read_query_omits_freshness_when_current(self, sample_repo: Path):
        api.index(str(sample_repo), action="build")
        ent = api.entity(str(sample_repo), "alpha", provenance=False)
        assert "freshness" not in ent
        full_ent = api.entity(str(sample_repo), "alpha", provenance=True)
        assert full_ent["freshness"]["status"] == "current"
        assert full_ent["freshness"]["behind_by"] == 0
