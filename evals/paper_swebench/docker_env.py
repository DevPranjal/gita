"""Isolated Docker + Git worktree sandbox for live SWE-bench Verified trials.

Architecture:
  - Each trial gets a dedicated detached-HEAD git worktree under
    ``<GITA_PAPER_BENCH_DIR>/worktrees/<run_tag>`` at ``base_commit``.
    Because git worktrees share the repo's common ``.git/gita/index.sqlite``,
    all 6 shipped ``gita`` MCP tools run natively at full speed against both
    the pre-built ``base_commit``-pinned index AND live uncommitted edits!
  - Simultaneously, a live Docker container runs the task's official prebuilt
    SWE-bench Verified image (``swebench/sweb.eval.x86_64.*``).
  - On startup, future git refs/tags/remotes inside ``/testbed`` are stripped
    so the agent cannot inspect future commits even via shell test commands.
  - Every file edit/creation made by the agent is written atomically to the
    host worktree AND synced into ``/testbed`` inside the container via an
    in-memory tar stream (LF normalized for source consistency, <5 ms).
  - ``run_tests`` executes inside the container's ``testbed`` conda environment
    with strict timeouts and bounded output.
  - At trial end, the canonical unified patch is extracted via ``git diff`` and
    verified against ``/testbed``, and both the container and host worktree are
    cleaned up.
"""

from __future__ import annotations

import io
import os
import posixpath
import shutil
import stat
import subprocess
import tarfile
import time
import uuid
from pathlib import Path
from typing import Any

import docker

from tasks import WORKTREES_DIR

WINDOWS_DESKTOP_PIPE = "npipe:////./pipe/dockerDesktopLinuxEngine"
CONTAINER_WORKDIR = "/testbed"


def get_docker_client(timeout: int = 600) -> docker.DockerClient:
    """Connect reliably to Docker Desktop on Windows or default env elsewhere."""
    if os.environ.get("DOCKER_HOST"):
        c = docker.from_env(timeout=timeout)
        c.ping()
        return c
    if os.name == "nt":
        for url in (WINDOWS_DESKTOP_PIPE, "npipe:////./pipe/docker_engine"):
            try:
                c = docker.DockerClient(base_url=url, timeout=timeout)
                c.ping()
                return c
            except Exception:
                continue
    c = docker.from_env(timeout=timeout)
    c.ping()
    return c


def ensure_image(client: docker.DockerClient, image: str) -> tuple[bool, float]:
    """Pull `image` if not already local. Returns (was_pulled, elapsed_sec)."""
    try:
        client.images.get(image)
        return False, 0.0
    except docker.errors.ImageNotFound:
        t0 = time.perf_counter()
        client.images.pull(image)
        return True, round(time.perf_counter() - t0, 2)


def remove_image(client: docker.DockerClient, image: str) -> bool:
    """Remove a local Docker image to keep local disk footprint bounded."""
    try:
        client.images.remove(image=image, force=True)
        return True
    except docker.errors.ImageNotFound:
        return False
    except Exception:
        return False


def _handle_remove_readonly(func, path, exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def _run_git(cwd: Path, *args: str, check: bool = True, timeout: int = 120) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {cwd} (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return proc.stdout


def _safe_rel_posix(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or ".." in p.split("/"):
        raise ValueError(f"Unsafe or outside-repo path: {path!r}")
    if p == ".git" or p.startswith(".git/"):
        raise ValueError(f"Refusing to modify .git path: {path!r}")
    return p


class TaskSandbox:
    """Manages one isolated (host git worktree + official SWE-bench container) pair."""

    def __init__(
        self,
        *,
        task: dict[str, Any],
        repo_dir: Path,
        arm: str,
        client: docker.DockerClient | None = None,
    ) -> None:
        self.task = task
        self.repo_dir = repo_dir
        self.arm = arm
        self.client = client or get_docker_client()
        self.base_commit: str = task["base_commit"]
        self.image: str = task["image"]
        self.run_tag = f"{task['task_id']}_{arm}_{uuid.uuid4().hex[:8]}"
        self.worktree_dir = WORKTREES_DIR / self.run_tag
        self.container = None
        self._pulled = False
        self._pull_sec = 0.0

    def __enter__(self) -> TaskSandbox:
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
        # 1. Disable CRLF conversion BEFORE creating the worktree so Windows
        #    never checks out files with \r\n (which would otherwise mark every
        #    tracked file dirty after core.autocrlf=false is set).
        _run_git(self.repo_dir, "config", "core.autocrlf", "false", check=False)
        _run_git(self.repo_dir, "config", "core.eol", "lf", check=False)
        if self.worktree_dir.exists():
            shutil.rmtree(self.worktree_dir, onerror=_handle_remove_readonly)
        _run_git(
            self.repo_dir,
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.eol=lf",
            "worktree",
            "add",
            "--detach",
            "--force",
            str(self.worktree_dir),
            self.base_commit,
        )
        # Verify worktree starts strictly clean (0 modified/CRLF-dirty files)
        dirty = _run_git(self.worktree_dir, "-c", "core.fileMode=false", "diff", "--name-only", check=False).strip()
        if dirty:
            _run_git(self.worktree_dir, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "checkout", "--", ".", check=False)
            dirty_after = _run_git(self.worktree_dir, "-c", "core.fileMode=false", "diff", "--name-only", check=False).strip()
            if dirty_after:
                raise RuntimeError(f"Worktree {self.worktree_dir} started dirty: {dirty_after[:400]}")

        # 2. Ensure official SWE-bench Verified image and start container
        self._pulled, self._pull_sec = ensure_image(self.client, self.image)
        cname = f"gita_paper_{self.run_tag.lower().replace('__', '_')}"[:63]
        try:
            old = self.client.containers.get(cname)
            old.remove(force=True)
        except Exception:
            pass

        self.container = self.client.containers.create(
            image=self.image,
            name=cname,
            user="root",
            detach=True,
            command="tail -f /dev/null",
        )
        self.container.start()

        # 3. Anti-leakage hardening inside container: ensure /testbed is cleanly at
        #    base_commit with ALL branches/tags/remotes/reflogs removed so future
        #    commits cannot be discovered via git commands or test scripts.
        harden_script = (
            "set -e\n"
            "cd /testbed\n"
            "git config --global --add safe.directory /testbed\n"
            f"git checkout --detach --force {self.base_commit} >/dev/null 2>&1 || true\n"
            "git clean -fd >/dev/null 2>&1 || true\n"
            "for ref in $(git for-each-ref --format='%(refname)' refs/heads refs/tags refs/remotes 2>/dev/null); do\n"
            "  git update-ref -d \"$ref\" 2>/dev/null || true\n"
            "done\n"
            "git reflog expire --expire=now --all 2>/dev/null || true\n"
        )
        res = self.container.exec_run(["/bin/bash", "-c", harden_script], workdir=CONTAINER_WORKDIR)
        if res.exit_code != 0:
            out = (res.output or b"").decode("utf-8", errors="replace")
            raise RuntimeError(f"Container anti-leakage setup failed: {out}")

    def sync_file_to_container(self, rel_posix: str, content_bytes: bytes) -> None:
        """Copy one modified/created file into /testbed/<rel_posix> inside the container."""
        assert self.container is not None, "Container is not running"
        rel_posix = _safe_rel_posix(rel_posix)
        parent = posixpath.dirname(rel_posix)
        if parent:
            self.container.exec_run(
                ["/bin/bash", "-c", f"mkdir -p /testbed/{parent}"],
                workdir=CONTAINER_WORKDIR,
            )
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name=rel_posix)
            info.size = len(content_bytes)
            info.mode = 0o644
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(content_bytes))
        buf.seek(0)
        ok = self.container.put_archive(CONTAINER_WORKDIR, buf.getvalue())
        if not ok:
            raise RuntimeError(f"Failed to sync {rel_posix} into container {self.container.name}")

    def write_file(self, path: str, content: str) -> Path:
        """Write UTF-8 LF content to both host worktree and container /testbed."""
        rel_posix = _safe_rel_posix(path)
        host_path = self.worktree_dir / Path(*rel_posix.split("/"))
        host_path.parent.mkdir(parents=True, exist_ok=True)
        normalized = content.replace("\r\n", "\n")
        raw = normalized.encode("utf-8")
        host_path.write_bytes(raw)
        self.sync_file_to_container(rel_posix, raw)
        return host_path

    def read_file_text(self, path: str) -> str:
        rel_posix = _safe_rel_posix(path)
        host_path = self.worktree_dir / Path(*rel_posix.split("/"))
        if not host_path.is_file():
            raise FileNotFoundError(f"File not found: {rel_posix}")
        return host_path.read_text(encoding="utf-8", errors="replace")

    def run_in_container(self, command: str, timeout_sec: int = 120) -> tuple[int, str, bool]:
        """Run a shell command inside the container's ``testbed`` conda env with timeout."""
        assert self.container is not None, "Container is not running"
        timeout_sec = max(5, min(int(timeout_sec), 300))
        escaped = command.replace("'", "'\"'\"'")
        wrapped = (
            "source /opt/miniconda3/bin/activate >/dev/null 2>&1 || true\n"
            "conda activate testbed >/dev/null 2>&1 || true\n"
            "cd /testbed\n"
            f"timeout -k 5 {timeout_sec} /bin/bash -c '{escaped}'\n"
        )
        res = self.container.exec_run(
            ["/bin/bash", "-c", wrapped],
            workdir=CONTAINER_WORKDIR,
            demux=False,
        )
        output = (res.output or b"").decode("utf-8", errors="replace")
        timed_out = res.exit_code == 124
        return int(res.exit_code or 0), output, timed_out

    def extract_patch(self) -> str:
        """Extract canonical unified diff (LF) of all edits made in the worktree.

        Stages untracked non-hidden files with ``git add -N`` so newly created
        source files are included in ``git diff HEAD``, while ignoring bytecode
        and cache directories.
        """
        # Clean stray caches before diffing
        for cache_pat in ("__pycache__", ".pytest_cache"):
            for p in self.worktree_dir.rglob(cache_pat):
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)

        # Intent-to-add any new non-hidden files so git diff captures them cleanly
        status_out = _run_git(self.worktree_dir, "status", "--porcelain", "-uall", check=False)
        for line in status_out.splitlines():
            if line.startswith("?? "):
                rel = line[3:].strip().strip('"')
                if not rel.startswith(".") and not rel.endswith(".pyc"):
                    _run_git(self.worktree_dir, "add", "-N", "--", rel, check=False)

        diff = _run_git(
            self.worktree_dir,
            "-c",
            "core.fileMode=false",
            "diff",
            "HEAD",
            check=False,
        )
        if diff and not diff.endswith("\n"):
            diff += "\n"
        return diff.replace("\r\n", "\n")

    def close(self) -> None:
        if self.container is not None:
            try:
                self.container.remove(force=True)
            except Exception:
                pass
            self.container = None
        if self.worktree_dir.exists():
            try:
                _run_git(self.repo_dir, "worktree", "remove", "--force", str(self.worktree_dir), check=False)
            except Exception:
                pass
            if self.worktree_dir.exists():
                shutil.rmtree(self.worktree_dir, onerror=_handle_remove_readonly)
            _run_git(self.repo_dir, "worktree", "prune", check=False)
