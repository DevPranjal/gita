"""Opt-in Git hook management and read-only index freshness computation.

Hooks are strictly opt-in (`gita index --install-hook` / `--uninstall-hook`),
respect `core.hooksPath` and linked worktrees, preserve existing user hook
scripts via delimited marker blocks, and spawn a detached, bounded incremental
index update that never blocks or fails the user's Git command.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..vcs.git import CommittedRepo, GitError, GitObjectError, Repo
from .model import GitOid

HOOK_NAMES: tuple[str, ...] = ("post-commit", "post-merge", "post-checkout")

_MARKER_START_RE = re.compile(
    r"^# >>> gita auto-index(?: \(scope=(?P<scope>[^)\n]+)\))? >>>$",
    re.MULTILINE,
)
_MARKER_END = "# <<< gita auto-index <<<"
_BLOCK_RE = re.compile(
    r"(?:\r?\n)?# >>> gita auto-index[^\r\n]* >>>\r?\n.*?# <<< gita auto-index <<<\r?\n?",
    re.DOTALL,
)
_MAX_FRESHNESS_WALK = 64


class HookError(RuntimeError):
    """Structured error raised when Git hooks cannot be resolved or updated."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class HookInstallResult:
    hooks_dir: Path
    scope: str
    installed: tuple[str, ...]
    updated: tuple[str, ...]
    preserved: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": "install_hook",
            "scope": self.scope,
            "hooks_dir": str(self.hooks_dir),
            "installed": list(self.installed),
            "updated": list(self.updated),
            "preserved": list(self.preserved),
            "hooks": list(HOOK_NAMES),
        }


@dataclass(frozen=True, slots=True)
class HookUninstallResult:
    hooks_dir: Path
    removed: tuple[str, ...]
    cleaned: tuple[str, ...]
    untouched: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": "uninstall_hook",
            "hooks_dir": str(self.hooks_dir),
            "removed": list(self.removed),
            "cleaned": list(self.cleaned),
            "untouched": list(self.untouched),
        }


def _git_common_dir(repo: Repo) -> Path:
    try:
        output = repo._run("rev-parse", "--path-format=absolute", "--git-common-dir")
    except GitError:
        output = repo._run("rev-parse", "--git-common-dir")
    if not output or output.startswith(b"--path-format=absolute\n"):
        output = repo._run("rev-parse", "--git-common-dir")
    raw = output.removesuffix(b"\n")
    if not raw or b"\0" in raw:
        raise HookError("io_error", "Git returned an invalid common directory")
    common = Path(os.fsdecode(raw))
    if not common.is_absolute():
        common = Path(repo.root).resolve() / common
    return common.resolve()


def _configured_hooks_path(repo: Repo) -> str | None:
    try:
        raw = repo._run("config", "--get", "core.hooksPath")
    except GitError:
        return None
    text = raw.decode("utf-8", errors="surrogateescape").strip()
    return text if text else None


def resolve_hooks_dir(repo: Repo) -> Path:
    """Resolve the active Git hooks directory, respecting `core.hooksPath` and worktrees."""
    configured = _configured_hooks_path(repo)
    if configured is not None:
        normalized = configured.replace("\\", "/").lower()
        if normalized in ("/dev/null", "nul", "null") or configured == os.devnull:
            raise HookError(
                "invalid_options",
                f"core.hooksPath is set to {configured!r}, which disables Git hooks",
            )
        candidate = Path(configured).expanduser()
        if not candidate.is_absolute():
            candidate = Path(repo.root).resolve() / candidate
        return candidate.resolve()
    return (_git_common_dir(repo) / "hooks").resolve()


def _source_pythonpath() -> str | None:
    """Return the `src/` parent dir when running from an editable/source checkout."""
    package_root = Path(__file__).resolve().parents[2]
    try:
        prefix = Path(sys.prefix).resolve()
        if package_root.is_relative_to(prefix):
            return None
    except (OSError, ValueError):
        pass
    return package_root.as_posix()


def _render_block(hook_name: str, scope: str, python_exe: str | None = None) -> str:
    exe = Path(python_exe or sys.executable).resolve().as_posix()
    extra_path = _source_pythonpath()
    quoted_exe = shlex.quote(exe)
    quoted_scope = shlex.quote(scope)
    quoted_hook = shlex.quote(hook_name)

    if extra_path:
        bootstrap = (
            f"import sys; sys.path.insert(0, {extra_path!r}); "
            "from gita.index.hooks import _main; raise SystemExit(_main(sys.argv[1:]))"
        )
        invoke = (
            f"{quoted_exe} -c {shlex.quote(bootstrap)} "
            f"_spawn --scope {quoted_scope} --hook {quoted_hook}"
        )
    else:
        invoke = (
            f"{quoted_exe} -m gita.index.hooks "
            f"_spawn --scope {quoted_scope} --hook {quoted_hook}"
        )

    lines = [
        f"# >>> gita auto-index (scope={scope}) >>>",
        "# Managed by `gita index --install-hook`. Remove with `gita index --uninstall-hook`.",
        'if [ -z "${GITA_DISABLE_HOOK:-}" ]; then',
    ]
    if hook_name == "post-checkout":
        # Git passes: <prev-head> <new-head> <branch-flag>. Skip file-only checkouts (flag == 0).
        lines.append('  if [ "${3:-1}" != "0" ]; then')
        lines.append(f"    {invoke} >/dev/null 2>&1 || true")
        lines.append("  fi")
    else:
        lines.append(f"  {invoke} >/dev/null 2>&1 || true")
    lines.extend(("fi", _MARKER_END))
    return "\n".join(lines)


def _make_executable(path: Path) -> None:
    try:
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass


def _is_empty_shell_stub(content: str) -> bool:
    meaningful = [
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.strip().startswith("#!")
    ]
    return not meaningful


def install_hooks(
    repo: Repo,
    *,
    scope: str = "default",
    python_exe: str | None = None,
) -> HookInstallResult:
    """Install or update managed gita auto-index hook blocks non-destructively."""
    if not scope or "\0" in scope or "\n" in scope or "\r" in scope:
        raise HookError("invalid_scope", "Scope must be a single-line nonempty name")
    hooks_dir = resolve_hooks_dir(repo)
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
        raise HookError(code, f"Cannot create hooks directory {hooks_dir}: {error}") from error

    installed: list[str] = []
    updated: list[str] = []
    preserved: list[str] = []

    for name in HOOK_NAMES:
        hook_path = hooks_dir / name
        block = _render_block(name, scope, python_exe=python_exe)
        if hook_path.exists():
            try:
                existing = hook_path.read_text(encoding="utf-8")
            except OSError as error:
                code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
                raise HookError(code, f"Cannot read hook {hook_path}: {error}") from error
            if _BLOCK_RE.search(existing):
                stripped = _BLOCK_RE.sub("", existing).rstrip("\r\n")
                new_content = (stripped + "\n\n" + block + "\n") if stripped else ("#!/bin/sh\n\n" + block + "\n")
                updated.append(name)
            else:
                base = existing.rstrip("\r\n")
                new_content = (base + "\n\n" + block + "\n") if base else ("#!/bin/sh\n\n" + block + "\n")
                if base and not _is_empty_shell_stub(base):
                    preserved.append(name)
                installed.append(name)
        else:
            new_content = "#!/bin/sh\n\n" + block + "\n"
            installed.append(name)

        try:
            hook_path.write_bytes(new_content.encode("utf-8"))
        except OSError as error:
            code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
            raise HookError(code, f"Cannot write hook {hook_path}: {error}") from error
        _make_executable(hook_path)

    return HookInstallResult(
        hooks_dir=hooks_dir,
        scope=scope,
        installed=tuple(installed),
        updated=tuple(updated),
        preserved=tuple(preserved),
    )


def uninstall_hooks(repo: Repo) -> HookUninstallResult:
    """Remove only gita-managed blocks from Git hooks, preserving user hook scripts."""
    hooks_dir = resolve_hooks_dir(repo)
    removed: list[str] = []
    cleaned: list[str] = []
    untouched: list[str] = []

    for name in HOOK_NAMES:
        hook_path = hooks_dir / name
        if not hook_path.exists():
            untouched.append(name)
            continue
        try:
            existing = hook_path.read_text(encoding="utf-8")
        except OSError as error:
            code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
            raise HookError(code, f"Cannot read hook {hook_path}: {error}") from error
        if not _BLOCK_RE.search(existing):
            untouched.append(name)
            continue
        remaining = _BLOCK_RE.sub("", existing).rstrip("\r\n")
        if _is_empty_shell_stub(remaining):
            try:
                hook_path.unlink()
            except OSError as error:
                code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
                raise HookError(code, f"Cannot remove hook {hook_path}: {error}") from error
            removed.append(name)
        else:
            try:
                hook_path.write_bytes((remaining + "\n").encode("utf-8"))
            except OSError as error:
                code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
                raise HookError(code, f"Cannot update hook {hook_path}: {error}") from error
            cleaned.append(name)

    return HookUninstallResult(
        hooks_dir=hooks_dir,
        removed=tuple(removed),
        cleaned=tuple(cleaned),
        untouched=tuple(untouched),
    )


def hook_status(repo: Repo) -> dict[str, Any]:
    """Inspect whether gita auto-index hooks are installed without modifying files."""
    try:
        hooks_dir = resolve_hooks_dir(repo)
    except HookError as error:
        return {"status": "disabled", "reason": str(error), "installed": [], "missing": list(HOOK_NAMES)}

    installed: list[str] = []
    missing: list[str] = []
    scopes: dict[str, str] = {}
    for name in HOOK_NAMES:
        hook_path = hooks_dir / name
        if not hook_path.is_file():
            missing.append(name)
            continue
        try:
            content = hook_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            missing.append(name)
            continue
        match = _MARKER_START_RE.search(content)
        if match and _MARKER_END in content:
            installed.append(name)
            scopes[name] = match.group("scope") or "default"
        else:
            missing.append(name)

    status = (
        "installed" if len(installed) == len(HOOK_NAMES)
        else "partial" if installed
        else "not_installed"
    )
    return {
        "status": status,
        "hooks_dir": str(hooks_dir),
        "installed": installed,
        "missing": missing,
        "scopes": scopes,
    }


def compute_freshness(
    repository: CommittedRepo,
    pinned_tip: GitOid,
    ref: str = "HEAD",
    *,
    max_walk: int = _MAX_FRESHNESS_WALK,
) -> tuple[GitOid | None, dict[str, Any]]:
    """Compute read-only staleness between `pinned_tip` and `ref` without mutating storage.

    Walks `ref`'s first-parent chain via `CommittedRepo.commit()` (reusing the
    existing `git cat-file --batch` pipe) to measure exact commit lag up to
    `max_walk`, or detect branch switches / history rewrites (`diverged=True`).
    """
    try:
        current = repository.resolve(ref)
    except (GitObjectError, OSError):
        return None, {"status": "unchecked"}

    if current == pinned_tip:
        return current, {"status": "current", "behind_by": 0, "summary": "current"}

    cursor = current
    for steps in range(1, max_walk + 1):
        try:
            committed = repository.commit(cursor)
        except (GitObjectError, OSError):
            return current, {
                "status": "behind",
                "behind_by": None,
                "summary": f"behind {ref} (distance unavailable)",
            }
        if not committed.parents:
            return current, {
                "status": "behind",
                "behind_by": None,
                "diverged": True,
                "summary": f"diverged from {ref}",
            }
        parent = committed.parents[0]
        if parent == pinned_tip:
            noun = "commit" if steps == 1 else "commits"
            return current, {
                "status": "behind",
                "behind_by": steps,
                "summary": f"behind by {steps} {noun}",
            }
        cursor = parent

    return current, {
        "status": "behind",
        "behind_by": None,
        "summary": f"behind by >{max_walk} commits",
    }


def _rebase_in_progress(repo_path: Path) -> bool:
    try:
        repo = Repo(repo_path)
        git_dir_raw = repo._run("rev-parse", "--git-dir").removesuffix(b"\n")
        git_dir = Path(os.fsdecode(git_dir_raw))
        if not git_dir.is_absolute():
            git_dir = repo_path.resolve() / git_dir
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()
    except (GitError, OSError):
        return False


def _spawn_update(repo_path: str | None, scope: str, hook: str = "") -> int:
    """Detached background trigger invoked by managed Git hook scripts.

    Never fails the caller's Git command; returns 0 even if spawning or
    indexing encounters a transient lock/error.
    """
    if os.environ.get("GITA_DISABLE_HOOK"):
        return 0
    try:
        repo = Repo(Path(repo_path) if repo_path else Path.cwd())
    except (GitError, OSError):
        return 0
    root = repo.root
    if hook == "post-commit" and _rebase_in_progress(root):
        return 0

    cmd = [
        sys.executable, "-m", "gita",
        "-C", str(root),
        "index", "--scope", scope, "--workers", "1",
    ]
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")
    }
    env["GITA_DISABLE_HOOK"] = "1"
    extra_path = _source_pythonpath()
    if extra_path:
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{extra_path}{os.pathsep}{existing}" if existing else extra_path

    try:
        if os.environ.get("GITA_HOOK_SYNC") == "1":
            subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=30,
                check=False,
            )
            return 0

        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "env": env,
        }
        if sys.platform == "win32":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)
    except OSError:
        return 0
    return 0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gita.index.hooks")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("_spawn")
    sp.add_argument("--repo", default=None)
    sp.add_argument("--scope", default="default")
    sp.add_argument("--hook", default="")
    args = parser.parse_args(argv)
    if args.cmd == "_spawn":
        return _spawn_update(args.repo, args.scope, args.hook)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
