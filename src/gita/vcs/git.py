"""Minimal git plumbing -- enough to feed the differ two revisions of a file."""

from __future__ import annotations

import hashlib
import os
import re
import struct
import subprocess
import sys
import zlib
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryFile
from threading import Condition, Event, RLock, Thread
import time
from typing import BinaryIO

from ..entities.languages import is_supported
from ..index.model import GitOid

#: Pseudo-revisions. `git diff HEAD` compares against the working tree, which is
#: the most common thing an agent looks at and used to fail outright.
WORKTREE = None
STAGED = "STAGED"

#: git's canonical empty tree -- the only sane base for a root commit.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def is_pseudo_rev(rev: str | None) -> bool:
    return rev is None or rev == STAGED


@dataclass(frozen=True, slots=True)
class ChangedFile:
    status: str
    path: str
    old_path: str | None = None

    @property
    def is_added(self) -> bool:
        return self.status in ("A", "?")

    @property
    def is_deleted(self) -> bool:
        return self.status == "D"

    @property
    def source_path(self) -> str:
        return self.old_path or self.path


class GitError(RuntimeError):
    pass


#: `--diff-merges` arrived in git 2.31. Below it, merges need an explicit diff.
_DIFF_MERGES_SINCE = (2, 31)
_VERSION = re.compile(r"git version (\d+)\.(\d+)")


def _supports_diff_merges(version_output: str) -> bool:
    found = _VERSION.search(version_output)
    if found is None:
        return False
    return (int(found.group(1)), int(found.group(2))) >= _DIFF_MERGES_SINCE


@lru_cache(maxsize=1)
def _git_version() -> str:
    """Probed once per process: the binary cannot change under us mid-run."""
    try:
        result = subprocess.run(["git", "--version"], capture_output=True,
                                check=False)
    except OSError:
        return ""
    return result.stdout.decode("utf8", "replace")


#: Record separator. Note it is *not* safe to find these with `splitlines()`:
#: Python treats \x1e as a line boundary, so the marker vanishes into the split.
_RECORD_MARK = "\x1e"
_WALK_FORMAT = _RECORD_MARK + "%H%x1f%s%x1f%aI%x1f%P"


@dataclass(slots=True)
class CommitRecord:
    """One commit, its first parent, and what it touched."""

    sha: str
    subject: str
    date: str
    parent: str
    is_merge: bool = False
    files: list[ChangedFile] = field(default_factory=list)


def _changed_file(line: str) -> ChangedFile | None:
    parts = line.split("\t")
    if len(parts) < 2:
        return None
    status = parts[0]
    if status.startswith("R") and len(parts) >= 3:
        return ChangedFile("R", parts[2], parts[1])
    return ChangedFile(status[0], parts[1])


def _readable(args: tuple[str, ...], stderr: bytes) -> str:
    """git's diagnostics are written for a human at a terminal, not for an agent.

    A failed revision returned four lines, three of them advice about `--`, plus
    our own flags -- the exact low-signal noise gita exists to remove.
    """
    lines = [line.strip() for line in
             stderr.decode("utf8", "replace").splitlines() if line.strip()]
    first = lines[0] if lines else ""
    for prefix in ("fatal: ", "error: "):
        if first.startswith(prefix):
            first = first[len(prefix):]
    return first or f"git {args[0]} failed"


class _ObjectReader:
    """One long-lived `git cat-file --batch` per repository.

    Reading blobs with `git show` costs a process spawn each -- ~67ms, which was
    54% of the time spent answering a history query. This is the plumbing command
    built for the job: write a spec, read a header and that many bytes.

    Falls back silently: a missing or broken batch process must cost speed, never
    an answer.
    """

    def __init__(self, root: Path):
        self._root = root
        self._proc: subprocess.Popen | None = None
        self._usable = True

    def _process(self) -> subprocess.Popen | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if not self._usable:
            return None
        try:
            self._proc = subprocess.Popen(
                ["git", "-C", str(self._root), "cat-file", "--batch"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self._usable = False
            self._proc = None
        return self._proc

    def read(self, spec: str) -> bytes | None:
        """Blob bytes for ``rev:path``, or None if absent. Raises on unusable."""
        proc = self._process()
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise _Unbatched
        try:
            proc.stdin.write(spec.encode("utf8", "replace") + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline()
            if not header:
                raise _Unbatched
            parts = header.decode("utf8", "replace").split()
            if len(parts) < 3 or parts[-2] != "blob":
                return None                      # missing, ambiguous, or a tree
            size = int(parts[-1])
            data = proc.stdout.read(size)
            proc.stdout.read(1)                  # trailing newline
        except (OSError, ValueError):
            self.close()
            raise _Unbatched from None
        return data or None

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass

    def __del__(self) -> None:  # pragma: no cover - interpreter teardown
        self.close()


class _Unbatched(Exception):
    """The batch process cannot serve this read; use a plain command."""


class Repo:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._objects = _ObjectReader(self.root)
        self._diff_merges: bool | None = None

    @property
    def supports_diff_merges(self) -> bool:
        """Whether `git log` can list a merge's files against its first parent.

        Without it every merge costs an extra process, and merges are the common
        case -- flask is 110 of 150 commits.
        """
        if self._diff_merges is None:
            self._diff_merges = _supports_diff_merges(_git_version())
        return self._diff_merges

    def _run(self, *args: str, check: bool = True) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True, check=False,
        )
        # A bad flag yields empty stdout, which reads exactly like "no changes".
        if check and result.returncode != 0:
            raise GitError(_readable(args, result.stderr))
        return result.stdout

    def text(self, *args: str, check: bool = True) -> str:
        return self._run(*args, check=check).decode("utf8", "replace")

    def blob(self, rev: str | None, path: str) -> bytes | None:
        # Absent on one side is normal for added and deleted files.
        if rev is WORKTREE:
            candidate = self.root / path
            try:
                return candidate.read_bytes() or None
            except OSError:
                return None
        if rev == STAGED:
            return self._run("show", f":{path}", check=False) or None
        try:
            return self._objects.read(f"{rev}:{path}")
        except _Unbatched:
            return self._run("show", f"{rev}:{path}", check=False) or None

    def walk(self, since: str | None = None, until: str = "HEAD",
             limit: int = 20, paths: list[str] | None = None,
             first_parent: bool = False) -> list["CommitRecord"]:
        """Commits with their first parent and changed files, in one git call.

        Asking per commit cost two processes each. `git log --name-status` gives
        the same information in one pass -- except for merges, which git omits
        unless asked. `--diff-merges=first-parent` asks, which matters because
        merges are the common case: flask is 110 of 150 commits, and each one
        used to cost a process.
        """
        span = [f"{since}..{until}"] if since else [until]
        limit_args = ["--", *paths] if paths else []
        merge_args = ["--diff-merges=first-parent"] if self.supports_diff_merges else []
        walk_args = ["--first-parent"] if first_parent else []
        raw = self.text("log", f"--format={_WALK_FORMAT}", "--name-status",
                        *merge_args, *walk_args,
                        f"-n{limit}", *span, *limit_args, check=False)

        records: list[CommitRecord] = []
        for chunk in raw.split(_RECORD_MARK):
            if not chunk.strip():
                continue
            header, _, body = chunk.partition("\n")
            sha, subject, date, parents = (header.split("\x1f") + ["", "", ""])[:4]
            if not sha:
                continue
            parent_list = parents.split()
            record = CommitRecord(
                sha=sha, subject=subject, date=date,
                parent=parent_list[0] if parent_list else EMPTY_TREE,
                is_merge=len(parent_list) > 1,
            )
            for line in body.splitlines():
                entry = _changed_file(line) if line.strip() else None
                if entry is not None:
                    record.files.append(entry)
            records.append(record)

        if not self.supports_diff_merges:
            for record in records:
                if record.is_merge:
                    record.files = self.changed_files(record.parent, record.sha,
                                                      supported_only=False,
                                                      paths=paths)
        return records

    def resolve(self, rev: str | None) -> str:
        if is_pseudo_rev(rev) or rev == EMPTY_TREE:
            return rev or "WORKTREE"
        # Plain `rev-parse` echoes an unknown argument back on stdout, so its
        # output is truthy even on failure and every guard built on it passed.
        return self.text("rev-parse", "--verify", "--quiet", rev, check=False).strip()

    def merge_base(self, left: str, right: str) -> str:
        base = self.text("merge-base", left, right, check=False).strip()
        if not base:
            raise GitError(f"no merge base between {left} and {right}")
        return base

    def is_repository(self) -> bool:
        return bool(self.text("rev-parse", "--git-dir", check=False).strip())

    def parent(self, rev: str) -> str:
        return self.text("rev-parse", f"{rev}^").strip()

    def base_of(self, rev: str) -> str:
        """The commit to diff ``rev`` against, or the empty tree for a root commit."""
        parts = self.text("rev-list", "--parents", "-n1", rev, check=False).split()
        return parts[1] if len(parts) >= 2 else EMPTY_TREE

    def untracked(self) -> list[str]:
        """Files that exist only in the working tree.

        `git diff HEAD` cannot see these, so a file an agent has just written is
        invisible unless we ask for it separately. Ignored files stay ignored.
        """
        raw = self.text("ls-files", "--others", "--exclude-standard", check=False)
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def _diff_args(self, base: str, head: str | None) -> list[str]:
        if head is WORKTREE:
            return [base]          # base vs working tree
        if head == STAGED:
            return ["--cached", base]
        return [base, head]

    def changed_files(self, base: str, head: str | None = WORKTREE,
                      supported_only: bool = True,
                      paths: list[str] | None = None) -> list[ChangedFile]:
        # Restricting here lets git prune by tree hash, which is the only reason
        # `git log -- <path>` is fast. Filtering after the fact cannot.
        limit = ["--", *paths] if paths else []
        raw = self.text("diff", "--name-status", "-M",
                        *self._diff_args(base, head), *limit)
        files: list[ChangedFile] = []
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status = parts[0]
            if status.startswith("R") and len(parts) >= 3:
                entry = ChangedFile("R", parts[2], parts[1])
            else:
                entry = ChangedFile(status[0], parts[1])
            if supported_only and not is_supported(entry.path):
                continue
            files.append(entry)
        return files

    def raw_diff(self, base: str, head: str | None = WORKTREE,
                 paths: list[str] | None = None) -> str:
        """What git costs to convey the same change.

        `git diff` cannot show an untracked file at all, so comparing against it
        alone budgets gita to nothing for content only gita can see. The honest
        baseline is what the agent actually runs: the diff, plus reading the
        files git omitted.
        """
        args = ["diff", "--no-color", "--no-ext-diff", *self._diff_args(base, head)]
        if paths:
            args += ["--", *paths]
        raw = self.text(*args)

        if head is WORKTREE:
            wanted = set(paths) if paths else None
            for path in self.untracked():
                if wanted is not None and path not in wanted:
                    continue
                blob = self.blob(WORKTREE, path)
                if blob is not None:
                    raw += f"\n--- /dev/null\n+++ b/{path}\n"
                    raw += blob.decode("utf8", "replace")
        return raw


class GitObjectError(GitError):
    """A typed failure of committed, local-only object access."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class GitObjectInfo:
    oid: GitOid
    object_type: str
    size: int


@dataclass(frozen=True, slots=True)
class GitObject:
    oid: GitOid
    object_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class CommittedCommit:
    oid: GitOid
    tree: GitOid
    parents: tuple[GitOid, ...]
    message: bytes


@dataclass(frozen=True, slots=True)
class GitTreeEntry:
    path: bytes
    oid: GitOid
    object_type: str
    mode: int


@dataclass(frozen=True, slots=True)
class GitTreeChange:
    path: bytes
    before: GitTreeEntry | None
    after: GitTreeEntry | None


_COMMITTED_META_LOCK = RLock()
_COMMITTED_META_CACHE: OrderedDict[Path, tuple[str, Path]] = OrderedDict()
_COMMITTED_META_MAX = 64
_GIT_OVERRIDE_ENV_KEYS = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

_PACK_TYPES: dict[int, str] = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SAFE_REF_RE = re.compile(r"^refs/[A-Za-z0-9._/@+-]+$")


def _decompress_pack_stream(stream: BinaryIO, expected_size: int, max_bytes: int) -> bytes | None:
    if expected_size < 0 or expected_size > max_bytes:
        return None
    dobj = zlib.decompressobj()
    out = bytearray()
    while not dobj.eof:
        chunk = stream.read(16384)
        if not chunk:
            return None
        piece = dobj.decompress(chunk, max_bytes - len(out) + 1)
        out.extend(piece)
        if len(out) > max_bytes:
            return None
    if len(out) != expected_size:
        return None
    return bytes(out)


def _apply_git_delta(base: bytes, delta: bytes, max_bytes: int) -> bytes | None:
    n = len(delta)
    pos = 0

    def _varint() -> int | None:
        nonlocal pos
        val = 0
        shift = 0
        while pos < n:
            b = delta[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val
            shift += 7
            if shift > 63:
                return None
        return None

    src_size = _varint()
    dst_size = _varint()
    if src_size != len(base) or dst_size is None or dst_size > max_bytes:
        return None

    out = bytearray()
    while pos < n:
        cmd = delta[pos]
        pos += 1
        if cmd & 0x80:
            cp_off = 0
            cp_size = 0
            if cmd & 0x01:
                if pos >= n: return None
                cp_off |= delta[pos]; pos += 1
            if cmd & 0x02:
                if pos >= n: return None
                cp_off |= delta[pos] << 8; pos += 1
            if cmd & 0x04:
                if pos >= n: return None
                cp_off |= delta[pos] << 16; pos += 1
            if cmd & 0x08:
                if pos >= n: return None
                cp_off |= delta[pos] << 24; pos += 1
            if cmd & 0x10:
                if pos >= n: return None
                cp_size |= delta[pos]; pos += 1
            if cmd & 0x20:
                if pos >= n: return None
                cp_size |= delta[pos] << 8; pos += 1
            if cmd & 0x40:
                if pos >= n: return None
                cp_size |= delta[pos] << 16; pos += 1
            if cp_size == 0:
                cp_size = 0x10000
            if cp_off + cp_size > src_size:
                return None
            out.extend(base[cp_off:cp_off + cp_size])
        elif cmd:
            if pos + cmd > n:
                return None
            out.extend(delta[pos:pos + cmd])
            pos += cmd
        else:
            return None
        if len(out) > dst_size:
            return None
    if len(out) != dst_size:
        return None
    return bytes(out)


def _find_in_pack_idx_v2(idx_path: Path, digest: bytes) -> int | None:
    """Locate ``digest`` in a Git pack ``.idx`` v2 file with ~3 tiny seeks."""
    try:
        with idx_path.open("rb") as f:
            header = f.read(8 + 256 * 4)
            if len(header) != 1032 or header[:8] != b"\xfftOc\x00\x00\x00\x02":
                return None
            b0 = digest[0]
            lo = struct.unpack_from(">I", header, 8 + (b0 - 1) * 4)[0] if b0 > 0 else 0
            hi = struct.unpack_from(">I", header, 8 + b0 * 4)[0]
            if lo >= hi:
                return None
            total = struct.unpack_from(">I", header, 8 + 255 * 4)[0]
            count = hi - lo
            f.seek(1032 + lo * 20)
            bucket = f.read(count * 20)
            if len(bucket) != count * 20:
                return None
            left, right = 0, count - 1
            found = -1
            while left <= right:
                mid = (left + right) // 2
                cur = bucket[mid * 20:(mid + 1) * 20]
                if cur == digest:
                    found = lo + mid
                    break
                if cur < digest:
                    left = mid + 1
                else:
                    right = mid - 1
            if found < 0:
                return None
            off_table = 1032 + total * 24
            f.seek(off_table + found * 4)
            raw_off = f.read(4)
            if len(raw_off) != 4:
                return None
            off = struct.unpack(">I", raw_off)[0]
            if off & 0x80000000:
                idx64 = off & 0x7FFFFFFF
                f.seek(1032 + total * 28 + idx64 * 8)
                raw64 = f.read(8)
                if len(raw64) != 8:
                    return None
                off = struct.unpack(">Q", raw64)[0]
            return off
    except OSError:
        return None


def _read_pack_entry(
    pack_file: BinaryIO,
    offset: int,
    max_bytes: int,
    resolve_ref,
    *,
    depth: int = 0,
) -> tuple[str, bytes] | None:
    if depth > 64 or offset < 12:
        return None
    pack_file.seek(offset)
    b = pack_file.read(1)
    if not b:
        return None
    c = b[0]
    obj_type = (c >> 4) & 7
    size = c & 0x0F
    shift = 4
    while c & 0x80:
        b = pack_file.read(1)
        if not b:
            return None
        c = b[0]
        size |= (c & 0x7F) << shift
        shift += 7
        if shift > 63:
            return None

    if obj_type in _PACK_TYPES:
        data = _decompress_pack_stream(pack_file, size, max_bytes)
        if data is None:
            return None
        return _PACK_TYPES[obj_type], data

    if obj_type == 6:  # OBJ_OFS_DELTA
        b = pack_file.read(1)
        if not b:
            return None
        c = b[0]
        neg = c & 0x7F
        while c & 0x80:
            b = pack_file.read(1)
            if not b:
                return None
            c = b[0]
            neg = ((neg + 1) << 7) | (c & 0x7F)
        delta = _decompress_pack_stream(pack_file, size, max_bytes)
        if delta is None:
            return None
        base_res = _read_pack_entry(pack_file, offset - neg, max_bytes, resolve_ref, depth=depth + 1)
        if base_res is None:
            return None
        base_type, base_data = base_res
        rebuilt = _apply_git_delta(base_data, delta, max_bytes)
        if rebuilt is None:
            return None
        return base_type, rebuilt

    if obj_type == 7:  # OBJ_REF_DELTA
        base_sha = pack_file.read(20)
        if len(base_sha) != 20:
            return None
        delta = _decompress_pack_stream(pack_file, size, max_bytes)
        if delta is None:
            return None
        base_res = resolve_ref(base_sha, depth + 1)
        if base_res is None:
            return None
        base_type, base_data = base_res
        rebuilt = _apply_git_delta(base_data, delta, max_bytes)
        if rebuilt is None:
            return None
        return base_type, rebuilt

    return None


def _read_pack_info(
    pack_file: BinaryIO,
    offset: int,
    max_bytes: int,
    resolve_ref,
    *,
    depth: int = 0,
) -> tuple[str, int] | None:
    """Fast object_info from pack without decompressing non-delta payloads."""
    if depth > 64 or offset < 12:
        return None
    pack_file.seek(offset)
    b = pack_file.read(1)
    if not b:
        return None
    c = b[0]
    obj_type = (c >> 4) & 7
    size = c & 0x0F
    shift = 4
    while c & 0x80:
        b = pack_file.read(1)
        if not b:
            return None
        c = b[0]
        size |= (c & 0x7F) << shift
        shift += 7
        if shift > 63:
            return None
    if obj_type in _PACK_TYPES:
        return _PACK_TYPES[obj_type], size
    res = _read_pack_entry(pack_file, offset, max_bytes, resolve_ref, depth=depth)
    if res is None:
        return None
    return res[0], len(res[1])


class CommittedRepo:
    """Pinned objects only; no worktree fallback, replacement, or lazy fetch.

    Tree/diff pages hold at most 1000 entries, with a 1 MiB record limit.
    Whole objects default to a 5 MiB cap and at most two streams may be active.
    Metadata-only object_info is not subject to the payload cap. Blocking Git
    operations have a 30-second deadline; close abandoned iterators or the repo.
    """

    _TIMEOUT = 30
    _CHUNK_SIZE = 65536
    _RECORD_LIMIT = 1024 * 1024
    _MODE_TYPES = {
        0o040000: "tree", 0o100644: "blob", 0o100755: "blob",
        0o120000: "blob", 0o160000: "commit",
    }

    def __init__(self, root: str | Path, *, max_object_bytes: int = 5 * 1024 * 1024,
                 max_streams: int = 2, fast_objects: bool = False):
        self._closed = False
        self._fast_objects = bool(fast_objects)
        self._batch: subprocess.Popen[bytes] | None = None
        self._batch_discarded = False
        self._info_batch: subprocess.Popen[bytes] | None = None
        self._info_batch_discarded = False
        self._streams: dict[subprocess.Popen[bytes], BinaryIO] = {}
        self._watchdog_cond = Condition()
        self._watchdog_thread: Thread | None = None
        self._watchdog_stop = False
        self._watchdog_next_wakeup: float | None = None
        self._watchdog_seq = 0
        self._deadlines: dict[int, tuple[float, subprocess.Popen[bytes], Event]] = {}
        for name, value in (("max_object_bytes", max_object_bytes), ("max_streams", max_streams)):
            if type(value) is not int or value <= 0:
                raise GitObjectError("invalid_limit", f"{name} must be a positive integer")
        self._max_object_bytes = max_object_bytes
        self._max_streams = max_streams
        self._env = os.environ.copy()
        self._env.update({
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
        })
        try:
            self.root = Path(root).resolve()
            can_cache_meta = not any(self._env.get(k) for k in _GIT_OVERRIDE_ENV_KEYS)
            cached_meta: tuple[str, Path] | None = None
            if can_cache_meta:
                with _COMMITTED_META_LOCK:
                    cached_meta = _COMMITTED_META_CACHE.get(self.root)
                    if cached_meta is not None:
                        _COMMITTED_META_CACHE.move_to_end(self.root)
            if cached_meta is not None and cached_meta[1].is_dir():
                self.object_format, self.common_dir = cached_meta
            else:
                batched = self._run(
                    "rev-parse", "--show-object-format", "--path-format=absolute", "--git-common-dir",
                    check=False,
                )
                lines = batched.stdout.splitlines() if batched.returncode == 0 else []
                if (len(lines) == 2 and lines[0] in (b"sha1", b"sha256")
                        and lines[1] and not lines[1].startswith(b"--path-format=")):
                    self.object_format = lines[0].decode("ascii")
                    raw_path = lines[1]
                else:
                    output = self._run("rev-parse", "--show-object-format").stdout.strip()
                    if output not in (b"sha1", b"sha256"):
                        raise GitObjectError("unsupported_object_format", "Expected SHA-1 or SHA-256 storage")
                    self.object_format = output.decode("ascii")
                    common = self._run("rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
                    if common.returncode or common.stdout.startswith(b"--path-format="):
                        common = self._run("rev-parse", "--git-common-dir")
                    raw_path = common.stdout.removesuffix(b"\n")
                if not raw_path or b"\0" in raw_path:
                    raise GitObjectError("invalid_repository", "Missing Git common directory")
                common_path = Path(os.fsdecode(raw_path))
                self.common_dir = (self.root / common_path).resolve()
                if not self.common_dir.is_dir():
                    raise GitObjectError("invalid_repository", "Git common directory is not a directory")
                if can_cache_meta:
                    with _COMMITTED_META_LOCK:
                        _COMMITTED_META_CACHE[self.root] = (self.object_format, self.common_dir)
                        _COMMITTED_META_CACHE.move_to_end(self.root)
                        while len(_COMMITTED_META_CACHE) > _COMMITTED_META_MAX:
                            _COMMITTED_META_CACHE.popitem(last=False)
            self._check_grafts()
        except (OSError, ValueError, TypeError) as error:
            failure = GitObjectError("invalid_repository", str(error))
            with self._cleanup_guard(failure):
                self.close()
            raise failure from error
        except BaseException as error:
            with self._cleanup_guard(error):
                self.close()
            raise

    def __enter__(self) -> CommittedRepo:
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        with self._cleanup_guard(exc_value):
            self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise GitObjectError("repository_closed", "Committed repository is closed")

    def _check_grafts(self) -> None:
        paths = [self.common_dir / "info" / "grafts"]
        override = self._env.get("GIT_GRAFT_FILE")
        if override:
            paths.append(self.root / override)
        for path in paths:
            try:
                with path.open("rb") as stream:
                    comment = False
                    while block := stream.readline(self._CHUNK_SIZE):
                        content = block.lstrip()
                        if not comment and content:
                            if not content.startswith(b"#"):
                                raise GitObjectError("unsupported_grafts", "Active Git grafts are unsupported")
                            comment = True
                        if block.endswith(b"\n"):
                            comment = False
            except FileNotFoundError:
                continue
            except OSError as error:
                raise GitObjectError("invalid_metadata", "Cannot inspect Git grafts") from error

    def _command(self, args: tuple[str, ...]) -> list[str]:
        self._ensure_open()
        if hasattr(self, "common_dir"):
            self._check_grafts()
        return ["git", "-C", str(self.root), "-c", "protocol.allow=never", *args]

    def _run(self, *args: str, check: bool = True,
             input: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        try:
            result = subprocess.run(
                self._command(args), stdin=subprocess.DEVNULL if input is None else None,
                input=input, capture_output=True,
                check=False, env=self._env, timeout=self._TIMEOUT,
            )
        except subprocess.TimeoutExpired as error:
            raise GitObjectError("git_timeout", "Git command timed out") from error
        except (OSError, ValueError) as error:
            raise GitObjectError("git_command_failed", "Cannot launch Git") from error
        if check and result.returncode:
            raise GitObjectError("git_command_failed", _readable(args, result.stderr))
        return result

    @staticmethod
    @contextmanager
    def _cleanup_guard(error: BaseException | None) -> Iterator[None]:
        try:
            yield
        except (GitObjectError, OSError, ValueError, subprocess.SubprocessError) as cleanup:
            if error is None or isinstance(error, GeneratorExit):
                if isinstance(cleanup, GitObjectError):
                    raise
                raise GitObjectError("cleanup_failed", "Cannot close Git resources") from cleanup
            error.add_note(f"Git cleanup failed: {cleanup}")

    @staticmethod
    def _reap(process: subprocess.Popen[bytes]) -> None:
        try:
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise GitObjectError("cleanup_failed", "Cannot reap Git child or close its pipes") from error

    def _close_batch(self, *, info: bool = False) -> None:
        attribute = "_info_batch" if info else "_batch"
        process = getattr(self, attribute)
        if process is not None:
            setattr(self, attribute + "_discarded", True)
            self._reap(process)
            setattr(self, attribute, None)
            setattr(self, attribute + "_discarded", False)

    def _close_stream(self, process: subprocess.Popen[bytes]) -> None:
        stderr = self._streams.get(process)
        if stderr is not None:
            self._reap(process)
            try:
                stderr.close()
            except (OSError, ValueError) as error:
                raise GitObjectError("cleanup_failed", "Cannot close Git stream diagnostics") from error
            del self._streams[process]

    def close(self) -> None:
        self._closed = True
        watchdog: Thread | None = None
        with self._watchdog_cond:
            self._watchdog_stop = True
            self._deadlines.clear()
            watchdog = self._watchdog_thread
            self._watchdog_thread = None
            self._watchdog_cond.notify_all()
        if watchdog is not None and watchdog.is_alive():
            watchdog.join(timeout=2.0)
        failures: list[GitObjectError] = []
        for info in (False, True):
            try:
                self._close_batch(info=info)
            except GitObjectError as error:
                failures.append(error)
        for process in tuple(self._streams):
            try:
                self._close_stream(process)
            except GitObjectError as error:
                failures.append(error)
        if failures:
            failure = GitObjectError("cleanup_failed", "Git resources remain pending cleanup; retry close()")
            for error in failures:
                failure.add_note(str(error))
            raise failure from failures[0]

    def __del__(self) -> None:  # pragma: no cover - interpreter teardown
        try:
            self.close()
        except Exception:
            pass

    def _watchdog_loop(self) -> None:
        with self._watchdog_cond:
            while not self._watchdog_stop:
                if not self._deadlines:
                    self._watchdog_next_wakeup = None
                    self._watchdog_cond.wait()
                    continue
                now = time.monotonic()
                earliest: float | None = None
                to_kill: list[tuple[subprocess.Popen[bytes], Event]] = []
                for token in tuple(self._deadlines):
                    deadline, process, expired = self._deadlines[token]
                    if deadline <= now:
                        del self._deadlines[token]
                        to_kill.append((process, expired))
                    elif earliest is None or deadline < earliest:
                        earliest = deadline
                if to_kill:
                    self._watchdog_cond.release()
                    try:
                        for process, expired in to_kill:
                            expired.set()
                            try:
                                process.kill()
                            except OSError:
                                pass
                    finally:
                        self._watchdog_cond.acquire()
                    continue
                assert earliest is not None
                self._watchdog_next_wakeup = earliest
                self._watchdog_cond.wait(timeout=max(0.0, earliest - now))

    @contextmanager
    def _deadline(self, process: subprocess.Popen[bytes]) -> Iterator[None]:
        expired = Event()
        deadline = time.monotonic() + self._TIMEOUT
        with self._watchdog_cond:
            if self._watchdog_thread is None and not self._watchdog_stop:
                thread = Thread(target=self._watchdog_loop, name="gita-git-watchdog", daemon=True)
                self._watchdog_thread = thread
                thread.start()
            self._watchdog_seq += 1
            token = self._watchdog_seq
            self._deadlines[token] = (deadline, process, expired)
            if self._watchdog_next_wakeup is None or deadline < self._watchdog_next_wakeup:
                self._watchdog_next_wakeup = deadline
                self._watchdog_cond.notify()
        try:
            yield
        finally:
            with self._watchdog_cond:
                self._deadlines.pop(token, None)
            if expired.is_set():
                raise GitObjectError("git_timeout", "Git object operation timed out")

    def _validate_oid(self, oid: GitOid) -> None:
        self._ensure_open()
        if type(oid) is not GitOid or oid.object_format != self.object_format:
            raise GitObjectError("invalid_oid", "Expected a full GitOid matching repository storage")

    def _oid(self, raw: bytes, *, code: str = "invalid_object") -> GitOid:
        length = 40 if self.object_format == "sha1" else 64
        if len(raw) != length or re.fullmatch(rb"[0-9a-fA-F]+", raw) is None:
            raise GitObjectError(code, "Expected a complete repository-format object ID")
        return GitOid(self.object_format, bytes.fromhex(raw.decode("ascii")))

    def _fast_objects_allowed(self) -> bool:
        if not self._fast_objects or self.object_format != "sha1":
            return False
        if any(self._env.get(k) for k in _GIT_OVERRIDE_ENV_KEYS):
            return False
        if (self.common_dir / "objects" / "info" / "alternates").is_file():
            return False
        return True

    def _fast_git_dir(self) -> Path | None:
        dotgit = self.root / ".git"
        if dotgit.is_dir():
            return dotgit
        if dotgit.is_file():
            try:
                first = dotgit.read_text(encoding="utf-8", errors="strict").splitlines()[0].strip()
            except (OSError, UnicodeDecodeError, IndexError):
                return None
            if first.startswith("gitdir:"):
                raw = first[7:].strip()
                if raw:
                    cand = Path(raw)
                    return cand if cand.is_absolute() else (self.root / cand).resolve()
        if (self.common_dir / "HEAD").is_file() and self.common_dir == self.root:
            return self.common_dir
        return None

    def _fast_read_raw(self, digest: bytes, *, depth: int = 0) -> tuple[str, bytes] | None:
        if depth > 64:
            return None
        hex_oid = digest.hex()
        loose = self.common_dir / "objects" / hex_oid[:2] / hex_oid[2:]
        try:
            if loose.is_file():
                with loose.open("rb") as f:
                    dobj = zlib.decompressobj()
                    out = bytearray()
                    limit = self._max_object_bytes + 64
                    while not dobj.eof:
                        chunk = f.read(16384)
                        if not chunk:
                            return None
                        out.extend(dobj.decompress(chunk, limit - len(out) + 1))
                        if len(out) > limit:
                            return None
                nul = out.find(b"\x00")
                if nul <= 0:
                    return None
                header = bytes(out[:nul])
                parts = header.split(b" ")
                if len(parts) != 2 or parts[0] not in (b"blob", b"tree", b"commit", b"tag"):
                    return None
                size = int(parts[1])
                payload = bytes(out[nul + 1:])
                if len(payload) != size or size > self._max_object_bytes:
                    return None
                return parts[0].decode("ascii"), payload
        except (OSError, ValueError, zlib.error):
            return None

        pack_dir = self.common_dir / "objects" / "pack"
        try:
            entries = [p for p in pack_dir.iterdir() if p.suffix == ".idx"] if pack_dir.is_dir() else []
        except OSError:
            return None
        for idx_path in entries:
            off = _find_in_pack_idx_v2(idx_path, digest)
            if off is None:
                continue
            pack_path = idx_path.with_suffix(".pack")
            try:
                with pack_path.open("rb") as pf:
                    res = _read_pack_entry(
                        pf, off, self._max_object_bytes,
                        lambda ref_sha, d: self._fast_read_raw(ref_sha, depth=d),
                        depth=depth,
                    )
            except (OSError, ValueError, zlib.error):
                return None
            return res
        return None

    def _fast_read_object(self, oid: GitOid) -> GitObject | None:
        if not self._fast_objects_allowed():
            return None
        res = self._fast_read_raw(oid.digest)
        if res is None:
            return None
        obj_type, data = res
        header = f"{obj_type} {len(data)}\0".encode("ascii")
        if hashlib.sha1(header + data).digest() != oid.digest:
            return None
        return GitObject(oid, obj_type, data)

    def _fast_object_info(self, oid: GitOid) -> GitObjectInfo | None:
        if not self._fast_objects_allowed():
            return None
        hex_oid = oid.digest.hex()
        loose = self.common_dir / "objects" / hex_oid[:2] / hex_oid[2:]
        try:
            if loose.is_file():
                with loose.open("rb") as f:
                    dobj = zlib.decompressobj()
                    head = bytearray()
                    while b"\x00" not in head and len(head) < 64:
                        chunk = f.read(512)
                        if not chunk:
                            break
                        head.extend(dobj.decompress(chunk, 64))
                nul = head.find(b"\x00")
                if nul > 0:
                    parts = bytes(head[:nul]).split(b" ")
                    if len(parts) == 2 and parts[0] in (b"blob", b"tree", b"commit", b"tag"):
                        return GitObjectInfo(oid, parts[0].decode("ascii"), int(parts[1]))
                return None
        except (OSError, ValueError, zlib.error):
            return None

        pack_dir = self.common_dir / "objects" / "pack"
        try:
            entries = [p for p in pack_dir.iterdir() if p.suffix == ".idx"] if pack_dir.is_dir() else []
        except OSError:
            return None
        for idx_path in entries:
            off = _find_in_pack_idx_v2(idx_path, oid.digest)
            if off is None:
                continue
            pack_path = idx_path.with_suffix(".pack")
            try:
                with pack_path.open("rb") as pf:
                    res = _read_pack_info(
                        pf, off, self._max_object_bytes,
                        lambda ref_sha, d: self._fast_read_raw(ref_sha, depth=d),
                    )
            except (OSError, ValueError, zlib.error):
                return None
            if res is not None:
                return GitObjectInfo(oid, res[0], res[1])
            return None
        return None

    def _fast_read_ref_hex(self, ref_name: str, git_dir: Path) -> str | None:
        current = ref_name
        for _ in range(8):
            if current == "HEAD":
                ref_path = git_dir / "HEAD"
            elif _SAFE_REF_RE.fullmatch(current) and ".." not in current:
                ref_path = self.common_dir / current
            else:
                return None
            raw_text: str | None = None
            try:
                if ref_path.is_file():
                    raw_text = ref_path.read_text(encoding="ascii", errors="strict").strip()
            except (OSError, UnicodeDecodeError):
                return None
            if raw_text is None:
                if current == "HEAD":
                    return None
                packed = self.common_dir / "packed-refs"
                try:
                    if packed.is_file():
                        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                            if not line or line[0] in ("#", "^"):
                                continue
                            parts = line.split(" ", 1)
                            if len(parts) == 2 and parts[1].strip() == current:
                                raw_text = parts[0].strip()
                                break
                except OSError:
                    return None
            if not raw_text:
                return None
            if raw_text.startswith("ref:"):
                target = raw_text[4:].strip()
                if not target or target == "refs/heads/.invalid":
                    return None
                current = target
                continue
            if _HEX40_RE.fullmatch(raw_text):
                return raw_text.lower()
            return None
        return None

    def _fast_resolve(self, revision: str) -> GitOid | None:
        if not self._fast_objects_allowed():
            return None
        hex_sha: str | None = None
        if _HEX40_RE.fullmatch(revision):
            hex_sha = revision.lower()
        elif revision == "HEAD" or _SAFE_REF_RE.fullmatch(revision):
            git_dir = self._fast_git_dir()
            if git_dir is None:
                return None
            hex_sha = self._fast_read_ref_hex(revision, git_dir)
        if hex_sha is None:
            return None
        oid = GitOid("sha1", bytes.fromhex(hex_sha))
        info = self._fast_object_info(oid)
        if info is not None and info.object_type == "commit":
            return oid
        return None

    def resolve(self, revision: str) -> GitOid:
        self._ensure_open()
        if (type(revision) is not str or not revision
                or revision in (STAGED, "WORKTREE") or revision.startswith("-")
                or any(character in revision for character in "\0\r\n")):
            raise GitObjectError("invalid_revision", "Expected a committed revision")
        self._check_grafts()
        fast = self._fast_resolve(revision)
        if fast is not None:
            return fast
        output = self._run(
            "rev-parse", "--verify", "--end-of-options", revision + "^{commit}",
        ).stdout
        return self._oid(output.removesuffix(b"\n"), code="invalid_revision")

    def is_ancestor(self, ancestor: GitOid, descendant: GitOid) -> bool:
        self._ensure_open()
        self._validate_oid(ancestor)
        self._validate_oid(descendant)
        if ancestor == descendant:
            return True
        result = self._run(
            "merge-base", "--is-ancestor",
            ancestor.digest.hex(), descendant.digest.hex(),
            check=False,
        )
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise GitObjectError("invalid_revision", f"Ancestry check failed with status {result.returncode}")

    def merge_base(self, left: GitOid, right: GitOid) -> GitOid | None:
        self._ensure_open()
        self._validate_oid(left)
        self._validate_oid(right)
        if left == right:
            return left
        result = self._run(
            "merge-base", left.digest.hex(), right.digest.hex(),
            check=False,
        )
        if result.returncode == 0:
            raw = result.stdout.strip().splitlines()
            if raw:
                return self._oid(raw[0], code="invalid_revision")
            return None
        if result.returncode == 1:
            return None
        raise GitObjectError("invalid_revision", f"Merge-base lookup failed with status {result.returncode}")

    def _batch_process(self, *, info: bool = False) -> subprocess.Popen[bytes]:
        attribute = "_info_batch" if info else "_batch"
        if getattr(self, attribute + "_discarded"):
            self._close_batch(info=info)
        process = getattr(self, attribute)
        if process is not None:
            if process.poll() is not None:
                error = GitObjectError("object_read_failed", "Git batch helper exited")
                with self._cleanup_guard(error):
                    self._close_batch(info=info)
                raise error
            return process
        try:
            process = subprocess.Popen(
                self._command(("cat-file", "--batch-check" if info else "--batch")), env=self._env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError) as error:
            raise GitObjectError("object_read_failed", "Cannot launch Git batch helper") from error
        setattr(self, attribute, process)
        return process

    def object_info(self, oid: GitOid) -> GitObjectInfo | None:
        self._validate_oid(oid)
        self._check_grafts()
        fast = self._fast_object_info(oid)
        if fast is not None:
            return fast
        process = self._batch_process(info=True)
        try:
            if process.stdin is None or process.stdout is None:
                raise GitObjectError("object_read_failed", "Git batch pipes are unavailable")
            with self._deadline(process):
                expected = oid.digest.hex().encode("ascii")
                process.stdin.write(expected + b"\n")
                process.stdin.flush()
                header = process.stdout.readline(256)
                if header == expected + b" missing\n":
                    return None
                match = re.fullmatch(rb"([0-9a-fA-F]+) (blob|tree|commit|tag) ([0-9]+)\n", header)
                if match is None or self._oid(match[1]) != oid:
                    raise GitObjectError("invalid_object", "Invalid Git object metadata")
                return GitObjectInfo(oid, match[2].decode("ascii"), int(match[3]))
        except (OSError, ValueError, OverflowError) as error:
            failure = GitObjectError("object_read_failed", "Cannot read Git metadata response")
            with self._cleanup_guard(failure):
                self._close_batch(info=True)
            raise failure from error
        except BaseException as error:
            with self._cleanup_guard(error):
                self._close_batch(info=True)
            raise

    def read_object(self, oid: GitOid) -> GitObject | None:
        self._validate_oid(oid)
        self._check_grafts()
        fast = self._fast_read_object(oid)
        if fast is not None:
            return fast
        process = self._batch_process()
        try:
            if process.stdin is None or process.stdout is None:
                raise GitObjectError("object_read_failed", "Git batch pipes are unavailable")
            with self._deadline(process):
                expected = oid.digest.hex().encode("ascii")
                process.stdin.write(expected + b"\n")
                process.stdin.flush()
                header = process.stdout.readline(256)
                if header == expected + b" missing\n":
                    return None
                match = re.fullmatch(rb"([0-9a-fA-F]+) (blob|tree|commit|tag) ([0-9]+)\n", header)
                if match is None or self._oid(match[1]) != oid:
                    raise GitObjectError("invalid_object", "Invalid Git batch header")
                object_type = match[2].decode("ascii")
                size = int(match[3])
                if size > self._max_object_bytes:
                    raise GitObjectError("resource_limit", "Git object exceeds max_object_bytes")
                digest = hashlib.new(self.object_format)
                digest.update(match[2] + b" " + str(size).encode("ascii") + b"\0")
                data = bytearray()
                while len(data) < size:
                    block = process.stdout.read(min(self._CHUNK_SIZE, size - len(data)))
                    if not block:
                        raise GitObjectError("object_read_failed", "Truncated Git object")
                    data.extend(block)
                    digest.update(block)
                if process.stdout.read(1) != b"\n":
                    raise GitObjectError("invalid_object", "Missing Git batch terminator")
                if digest.digest() != oid.digest:
                    raise GitObjectError("invalid_object", "Git object digest does not match its ID")
            return GitObject(oid, object_type, bytes(data))
        except (OSError, ValueError, OverflowError) as error:
            failure = GitObjectError("object_read_failed", "Cannot read Git batch response")
            with self._cleanup_guard(failure):
                self._close_batch()
            raise failure from error
        except BaseException as error:
            with self._cleanup_guard(error):
                self._close_batch()
            raise

    def commit(self, oid: GitOid) -> CommittedCommit:
        result = self.read_object(oid)
        if result is None:
            raise GitObjectError("object_missing", "Commit is unavailable locally")
        if result.object_type != "commit":
            raise GitObjectError("invalid_object", "Expected a commit object")
        headers, separator, message = result.data.partition(b"\n\n")
        lines = headers.split(b"\n")
        if not separator or not lines[0].startswith(b"tree ") or b"\0" in headers:
            raise GitObjectError("invalid_object", "Malformed commit headers")
        tree = self._oid(lines[0][5:])
        parents: list[GitOid] = []
        parent_headers = True
        previous = b"tree"
        identities: set[bytes] = set()
        for line in lines[1:]:
            if line.startswith(b"parent "):
                if not parent_headers:
                    raise GitObjectError("invalid_object", "Commit parents are out of header order")
                parents.append(self._oid(line[7:]))
                previous = b"parent"
                continue
            parent_headers = False
            if line.startswith(b" "):
                if previous in (b"tree", b"parent"):
                    raise GitObjectError("invalid_object", "Invalid commit header continuation")
                continue
            key, space, value = line.partition(b" ")
            if not space or not value or re.fullmatch(rb"[A-Za-z][A-Za-z0-9-]*", key) is None:
                raise GitObjectError("invalid_object", "Malformed commit header")
            if key in (b"tree", b"parent") or key in identities:
                raise GitObjectError("invalid_object", "Duplicate or misplaced commit header")
            if key in (b"author", b"committer"):
                identities.add(key)
            previous = key
        if identities != {b"author", b"committer"}:
            raise GitObjectError("invalid_object", "Commit identity headers are missing")
        return CommittedCommit(oid, tree, tuple(parents), message)

    def _records(self, args: tuple[str, ...]) -> Iterator[bytes]:
        """Stream NUL records, spooling diagnostics to disk instead of a pipe."""
        self._ensure_open()
        if len(self._streams) >= self._max_streams:
            raise GitObjectError("resource_limit", "Git stream count exceeds max_streams")
        process = None
        stderr = None
        try:
            stderr = TemporaryFile()
            process = subprocess.Popen(
                self._command(args), env=self._env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=stderr,
            )
            self._streams[process] = stderr
            if process.stdout is None:
                raise GitObjectError("git_command_failed", "Git output pipe is unavailable")
            pending = bytearray()
            while True:
                self._ensure_open()
                with self._deadline(process):
                    chunk = process.stdout.read(self._CHUNK_SIZE)
                if not chunk:
                    break
                start = 0
                while start < len(chunk):
                    end = chunk.find(b"\0", start)
                    stop = len(chunk) if end < 0 else end
                    if len(pending) + stop - start > self._RECORD_LIMIT:
                        raise GitObjectError("record_too_large", "Git record exceeds 1 MiB")
                    pending.extend(chunk[start:stop])
                    if end < 0:
                        break
                    record = bytes(pending)
                    pending.clear()
                    yield record
                    start = end + 1
            returncode = process.wait(timeout=self._TIMEOUT)
            if returncode:
                stderr.seek(0)
                raise GitObjectError("io_error", _readable(args, stderr.read(4096)))
            if pending:
                raise GitObjectError("invalid_output", "Unterminated Git record")
        except subprocess.TimeoutExpired as error:
            raise GitObjectError("git_timeout", "Git record stream timed out") from error
        except (OSError, ValueError) as error:
            raise GitObjectError("git_command_failed", "Cannot read Git record stream") from error
        finally:
            with self._cleanup_guard(sys.exc_info()[1]):
                if process is not None:
                    self._close_stream(process)
                elif stderr is not None:
                    stderr.close()

    @staticmethod
    def _page_size(page_size: int) -> None:
        if type(page_size) is not int or not 1 <= page_size <= 1000:
            raise GitObjectError("invalid_page_size", "Page size must be an integer from 1 to 1000")

    def _entry(self, path: bytes, raw_oid: bytes, raw_mode: bytes,
               object_type: bytes | None = None) -> GitTreeEntry:
        if (not path or b"\0" in path
                or any(part in (b"", b".", b"..") for part in path.split(b"/"))):
            raise GitObjectError("invalid_output", "Invalid raw Git path")
        if re.fullmatch(rb"[0-7]{6}", raw_mode) is None:
            raise GitObjectError("invalid_output", "Invalid Git mode")
        mode = int(raw_mode, 8)
        expected_type = self._MODE_TYPES.get(mode)
        if expected_type is None or (object_type is not None and object_type != expected_type.encode("ascii")):
            raise GitObjectError("invalid_output", "Git mode and object type disagree")
        return GitTreeEntry(path, self._oid(raw_oid, code="invalid_output"), expected_type, mode)

    def iter_tree(self, oid: GitOid, *, page_size: int = 1000) -> Iterator[tuple[GitTreeEntry, ...]]:
        self._page_size(page_size)
        committed = self.commit(oid)
        records = self._records(("ls-tree", "-rz", "--full-tree", committed.tree.digest.hex(), "--"))
        page: list[GitTreeEntry] = []
        try:
            for record in records:
                header, separator, path = record.partition(b"\t")
                fields = header.split(b" ")
                if not separator or len(fields) != 3:
                    raise GitObjectError("invalid_output", "Malformed ls-tree record")
                page.append(self._entry(path, fields[2], fields[0], fields[1]))
                if len(page) == page_size:
                    yield tuple(page)
                    page.clear()
            if page:
                yield tuple(page)
        finally:
            with self._cleanup_guard(sys.exc_info()[1]):
                records.close()

    def _parse_change_header(self, header: bytes, path: bytes, zeros: bytes) -> GitTreeChange:
        fields = header.split(b" ")
        if len(fields) != 5 or not fields[0].startswith(b":") or fields[4] not in (b"A", b"D", b"M", b"T"):
            raise GitObjectError("invalid_output", "Malformed raw diff header")
        endpoints: list[GitTreeEntry | None] = []
        for raw_mode, raw_oid in ((fields[0][1:], fields[2]), (fields[1], fields[3])):
            if raw_mode == b"000000":
                if raw_oid != zeros:
                    raise GitObjectError("invalid_output", "Absent diff endpoint has an object ID")
                endpoints.append(None)
            else:
                endpoints.append(self._entry(path, raw_oid, raw_mode))
        before, after = endpoints
        presence = (before is not None, after is not None)
        expected = {b"A": (False, True), b"D": (True, False), b"M": (True, True), b"T": (True, True)}
        if presence != expected[fields[4]]:
            raise GitObjectError("invalid_output", "Raw diff status disagrees with endpoints")
        return GitTreeChange(path, before, after)

    def batch_tree_changes(
        self, pairs: Sequence[tuple[GitOid, GitOid]],
    ) -> dict[tuple[GitOid, GitOid], tuple[GitTreeChange, ...]]:
        """Compute raw tree diffs for multiple (old_tree, new_tree) pairs in one Git invocation."""
        self._ensure_open()
        self._check_grafts()
        results: dict[tuple[GitOid, GitOid], tuple[GitTreeChange, ...]] = {}
        unique_pairs: list[tuple[GitOid, GitOid]] = []
        for old_tree, new_tree in pairs:
            self._validate_oid(old_tree)
            self._validate_oid(new_tree)
            key = (old_tree, new_tree)
            if key in results:
                continue
            if old_tree == new_tree:
                results[key] = ()
            else:
                results[key] = ()
                unique_pairs.append(key)
        if not unique_pairs:
            return results
        payload = "".join(
            f"{old.digest.hex()} {new.digest.hex()}\n" for old, new in unique_pairs
        ).encode("ascii")
        args = (
            "diff-tree", "--stdin", "--raw", "-z", "--no-renames", "-r",
            "--no-abbrev", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
            "-O", os.devnull,
        )
        completed = self._run(*args, input=payload)
        data = completed.stdout
        zeros = b"0" * (40 if self.object_format == "sha1" else 64)
        pos = 0
        length = len(data)
        for old_tree, new_tree in unique_pairs:
            expected_header = f"{old_tree.digest.hex()} {new_tree.digest.hex()}\n".encode("ascii")
            if not data.startswith(expected_header, pos):
                raise GitObjectError("invalid_output", "Batched diff-tree header mismatch")
            pos += len(expected_header)
            entries: list[GitTreeChange] = []
            while pos < length and data[pos:pos + 1] == b":":
                nul1 = data.find(b"\0", pos)
                if nul1 == -1:
                    raise GitObjectError("invalid_output", "Truncated batched diff header")
                header = data[pos:nul1]
                nul2 = data.find(b"\0", nul1 + 1)
                if nul2 == -1:
                    raise GitObjectError("invalid_output", "Truncated batched diff path")
                path = data[nul1 + 1:nul2]
                entries.append(self._parse_change_header(header, path, zeros))
                pos = nul2 + 1
            results[(old_tree, new_tree)] = tuple(entries)
        if pos != length:
            raise GitObjectError("invalid_output", "Unexpected trailing bytes in batched diff-tree output")
        return results

    def changes(self, parent: GitOid | None, oid: GitOid, *,
                page_size: int = 1000,
                parent_tree: GitOid | None = None,
                commit_tree: GitOid | None = None) -> Iterator[tuple[GitTreeChange, ...]]:
        self._page_size(page_size)
        if parent_tree is not None or commit_tree is not None:
            if parent_tree is None or commit_tree is None:
                raise GitObjectError("invalid_parent", "Both tree endpoints must be supplied together")
            self._validate_oid(parent_tree)
            self._validate_oid(commit_tree)
            if parent_tree == commit_tree:
                return
            revisions = (parent_tree.digest.hex(), commit_tree.digest.hex())
        else:
            committed = self.commit(oid)
            if parent is None:
                if committed.parents:
                    raise GitObjectError("invalid_parent", "A non-root commit requires an explicit base")
                revisions = ("--root", oid.digest.hex())
            else:
                self.commit(parent)
                revisions = (parent.digest.hex(), oid.digest.hex())
        records = self._records((
            "diff-tree", "--raw", "-z", "--no-renames", "--no-commit-id", "-r",
            "--no-abbrev", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
            "-O", os.devnull, *revisions, "--",
        ))
        page: list[GitTreeChange] = []
        zeros = b"0" * (40 if self.object_format == "sha1" else 64)
        try:
            for header in records:
                path = next(records, None)
                if path is None:
                    raise GitObjectError("invalid_output", "Raw diff path is missing")
                page.append(self._parse_change_header(header, path, zeros))
                if len(page) == page_size:
                    yield tuple(page)
                    page.clear()
            if page:
                yield tuple(page)
        finally:
            with self._cleanup_guard(sys.exc_info()[1]):
                records.close()

    def _lookup_tree_entry(self, tree_oid: GitOid, path: bytes) -> tuple[int, GitOid] | None:
        """Walk binary Git tree objects for ``path`` over the open batch reader."""
        if not path or b"\0" in path:
            return None
        parts = path.split(b"/")
        if any(part in (b"", b".", b"..") for part in parts):
            return None
        oid_len = 20 if self.object_format == "sha1" else 32
        current = tree_oid
        for idx, segment in enumerate(parts):
            tree_obj = self.read_object(current)
            if tree_obj is None or tree_obj.object_type != "tree":
                return None
            data = tree_obj.data
            pos = 0
            limit = len(data)
            matched: tuple[int, bytes] | None = None
            while pos < limit:
                space = data.find(b" ", pos)
                if space == -1:
                    raise GitObjectError("invalid_output", "Malformed tree entry mode")
                nul = data.find(b"\0", space + 1)
                if nul == -1 or nul + 1 + oid_len > limit:
                    raise GitObjectError("invalid_output", "Malformed tree entry payload")
                name = data[space + 1:nul]
                if name == segment:
                    raw_mode = data[pos:space]
                    if re.fullmatch(rb"[0-7]{5,6}", raw_mode) is None:
                        raise GitObjectError("invalid_output", "Invalid Git tree entry mode")
                    matched = (int(raw_mode, 8), data[nul + 1:nul + 1 + oid_len])
                    break
                pos = nul + 1 + oid_len
            if matched is None:
                return None
            entry_mode, raw_digest = matched
            entry_oid = GitOid(self.object_format, raw_digest)
            if idx < len(parts) - 1:
                if entry_mode != 0o040000:
                    return None
                current = entry_oid
            else:
                return entry_mode, entry_oid
        return None

    def source(self, oid: GitOid, path: bytes, blob: GitOid, mode: int,
               start: int, end: int) -> bytes:
        self._validate_oid(oid)
        self._validate_oid(blob)
        if (type(path) is not bytes or type(mode) is not int or mode not in (0o100644, 0o100755)
                or type(start) is not int or type(end) is not int or not 0 <= start <= end):
            raise GitObjectError("source_unavailable", "Invalid committed source request")
        committed = self.commit(oid)
        entry = self._lookup_tree_entry(committed.tree, path)
        if entry is None:
            raise GitObjectError("source_unavailable", "Committed source path is absent")
        entry_mode, entry_oid = entry
        if entry_oid != blob or entry_mode != mode:
            raise GitObjectError("source_unavailable", "Committed source identity does not match")
        result = self.read_object(blob)
        if result is None or result.object_type != "blob" or end > len(result.data):
            raise GitObjectError("source_unavailable", "Committed source bytes or bounds are unavailable")
        return result.data[start:end]

    def shallow_boundaries(self) -> frozenset[GitOid]:
        self._ensure_open()
        self._check_grafts()
        boundaries: set[GitOid] = set()
        length = 40 if self.object_format == "sha1" else 64
        override = self._env.get("GIT_SHALLOW_FILE")
        if override == "":
            return frozenset()
        try:
            path = self.common_dir / "shallow" if override is None else self.root / override
            with path.open("rb") as stream:
                while line := stream.readline(length + 2):
                    boundaries.add(self._oid(line.removesuffix(b"\n"), code="invalid_metadata"))
        except FileNotFoundError:
            return frozenset()
        except (OSError, ValueError) as error:
            raise GitObjectError("invalid_metadata", "Cannot read shallow boundaries") from error
        return frozenset(boundaries)
