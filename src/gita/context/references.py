"""Whether a name is used anywhere -- the smallest useful slice of blast radius.

A reviewer's first question about an addition is "is this wired in?". Without an
answer, an agent reaches for `git grep` or asks for extra diff context, and gita
becomes an extra call instead of a replacement.

This is **name matching, not a call graph**. It answers "does this identifier
appear elsewhere", which is a good proxy for dead code and a poor one for impact
analysis. Labelled accordingly wherever it is shown; real caller edges are WS-2.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from ..diff.changes import ChangeKind, ChangeSet
from ..vcs.git import Repo
from .rank import is_test_path, score_change

#: Looking up hundreds of names would cost more than the answer is worth.
MAX_LOOKUPS = 25

#: Very short identifiers match everything and tell you nothing.
MIN_NAME_LENGTH = 3

#: Minimum name length for external-caller alerts on signature/removal changes.
MIN_CALLER_NAME_LENGTH = 4

#: Maximum external files before a signature-changed symbol is treated as too generic.
MAX_SIGNATURE_CALLER_FILES = 15

#: Maximum sample file:line locations stored per external-ref finding.
MAX_CALLER_LOCATIONS = 4

#: Common boilerplate names that collide across unrelated types in plain text grep.
_GENERIC_CALLER_NAMES = frozenset({
    "__init__", "__str__", "__repr__", "__eq__", "__hash__", "__len__", "__iter__",
    "__enter__", "__exit__", "__call__", "__getitem__", "__setitem__", "__del__",
    "main", "init", "setup", "teardown", "close", "Close", "String", "Error",
    "run", "Run", "get", "Get", "set", "Set", "new", "New", "open", "Open",
    "read", "Read", "write", "Write", "start", "Start", "stop", "Stop",
    "update", "Update", "delete", "Delete", "create", "Create", "reset", "Reset",
    "clear", "Clear", "check", "Check", "parse", "Parse", "format", "Format",
    "render", "Render", "handle", "Handle", "process", "Process", "execute",
    "apply", "Apply", "build", "Build", "load", "Load", "save", "Save",
    "send", "Send", "recv", "call", "next", "Next", "prev", "copy", "Copy",
    "clone", "Clone", "equal", "Equal", "hash", "keys", "values", "items",
    "size", "count", "index", "match", "find", "test", "mock", "default",
    "config", "options", "value", "name", "type", "data", "info", "state",
    "status", "result", "error", "constructor", "toString", "valueOf",
})


@dataclass(slots=True)
class ExternalRef:
    """Unmodified repository locations referencing a removed or signature-changed entity."""

    entity_id: str
    kind: str
    locations: list[str]
    file_count: int


def _is_reference_name(name: str) -> bool:
    return (len(name) >= MIN_NAME_LENGTH and name not in _GENERIC_CALLER_NAMES
            and name.replace("$", "_").isidentifier())


def _word_pattern(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")


_ERE_SPECIAL = re.compile(r"([.^$*+?()[\]{}|\\])")


def _grep_lines(repo: Repo, wanted: list[str], head: str | None = None) -> list[str]:
    """Run one batched whole-word extended-regex grep across `head` (or worktree).

    Uses a single `-E -w` alternation pattern rather than N `-F -w -e` flags,
    avoiding a pathological kwset slowdown in git grep on large multi-term diffs.
    """
    if not wanted:
        return []
    pattern = "|".join(_ERE_SPECIAL.sub(r"\\\1", name) for name in wanted)
    args = ["grep", "-E", "-w", "-I", "-n", "-e", pattern]
    if head:
        args.append(head)
    raw = repo.text(*args, check=False)
    return raw.splitlines()


def _parse_grep_line(line: str, has_rev_prefix: bool) -> tuple[str, str, str] | None:
    """Return ``(path, line_no, text)`` from a ``git grep -n`` output line."""
    rest = line
    if has_rev_prefix:
        _, sep, rest = rest.partition(":")
        if not sep:
            return None
    path, sep1, rest = rest.partition(":")
    if not sep1:
        return None
    lineno, sep2, text = rest.partition(":")
    if not sep2 or not text:
        return None
    return path, lineno, text


def reference_counts(repo: Repo, names: list[str], head: str | None = None) -> dict[str, int]:
    """How often each name appears in tracked files, excluding its definition.

    Every name goes to git in one call. Asking separately cost a process each,
    which was 0.93s of the 2.59s spent answering a thirteen-file diff.
    """
    wanted = [n for n in names[:MAX_LOOKUPS] if n and len(n) >= MIN_NAME_LENGTH]
    counts: dict[str, int] = {n: 0 for n in names[:MAX_LOOKUPS]}
    if not wanted:
        return counts

    patterns = {name: _word_pattern(name) for name in wanted}
    has_rev = bool(head)
    for line in _grep_lines(repo, wanted, head=head):
        parsed = _parse_grep_line(line, has_rev)
        if parsed is None:
            continue
        _, _, text = parsed
        for name in wanted:
            if name in text and patterns[name].search(text):
                counts[name] += 1

    # One occurrence is the definition itself.
    return {name: max(0, count - 1) if name in wanted else 0
            for name, count in counts.items()}


def diff_references(
    repo: Repo,
    changeset: ChangeSet,
    head: str | None = None,
) -> tuple[list[str], list[ExternalRef]]:
    """Compute unreferenced additions and external callers of interface changes in one git grep.

    Returns ``(orphans, external_refs)``:
    - ``orphans``: added non-test entity ids whose name appears nowhere else.
    - ``external_refs``: removed or signature-changed non-test entities that are
      still referenced in unmodified files (files outside ``changeset.paths()``).
    """
    material = changeset.material()
    # When the index records a separate REMOVED + ADDED at the exact same locator
    # (unproven identity continuity, e.g. overloaded C# methods), the symbol was
    # edited in place rather than truly removed or newly introduced as an orphan.
    removed_ids = {c.entity.id for c in material if c.kind is ChangeKind.REMOVED}
    added_ids = {c.entity.id for c in material if c.kind is ChangeKind.ADDED}
    paired_unproven_ids = removed_ids & added_ids

    added = [
        c for c in material
        if c.kind is ChangeKind.ADDED
        and c.entity.id not in paired_unproven_ids
        and not c.entity.synthetic
        and not is_test_path(c.entity.path)
        and _is_reference_name(c.entity.name)
    ]
    iface_breaking = [
        c for c in material
        if c.kind in (ChangeKind.REMOVED, ChangeKind.SIGNATURE_CHANGED)
        and not (c.kind is ChangeKind.REMOVED and c.entity.id in paired_unproven_ids)
        and not c.entity.synthetic
        and not is_test_path(c.entity.path)
        and len(c.entity.name) >= MIN_CALLER_NAME_LENGTH
        and _is_reference_name(c.entity.name)
    ]

    added.sort(key=lambda c: (-score_change(c), c.entity.id))
    iface_breaking.sort(key=lambda c: (-score_change(c), c.entity.id))

    added_by_name: dict[str, list[str]] = {}
    for change in added:
        added_by_name.setdefault(change.entity.name, []).append(change.entity.id)

    iface_by_name: dict[str, list[tuple[str, str]]] = {}
    for change in iface_breaking:
        iface_by_name.setdefault(change.entity.name, []).append(
            (change.entity.id, change.kind.value)
        )

    added_capped = list(added_by_name)[:MAX_LOOKUPS]
    wanted_added = [
        n for n in added_capped
        if n and len(n) >= MIN_NAME_LENGTH
    ]
    remaining = max(0, MAX_LOOKUPS - len(wanted_added))
    wanted_iface = [
        n for n in iface_by_name
        if n not in wanted_added
    ][:remaining]
    wanted_all = list(dict.fromkeys([*wanted_added, *wanted_iface]))
    if not wanted_all:
        return [
            entity_id
            for name in added_capped
            for entity_id in dict.fromkeys(added_by_name[name])
        ], []

    modified_paths = set(changeset.paths())
    counts: dict[str, int] = {n: 0 for n in added_capped}
    iface_ordered = [n for n in iface_by_name if n in wanted_all]
    word_patterns = {n: _word_pattern(n) for n in wanted_all}
    ext_files: dict[str, set[str]] = {n: set() for n in iface_ordered}
    ext_locs: dict[str, list[str]] = {n: [] for n in iface_ordered}

    has_rev = bool(head)
    for line in _grep_lines(repo, wanted_all, head=head):
        parsed = _parse_grep_line(line, has_rev)
        if parsed is None:
            continue
        path, lineno, text = parsed
        for name in wanted_added:
            if name in text and word_patterns[name].search(text):
                counts[name] += 1
        if path not in modified_paths:
            for name in iface_ordered:
                if name in text and word_patterns[name].search(text):
                    if path not in ext_files[name]:
                        ext_files[name].add(path)
                        if len(ext_locs[name]) < MAX_CALLER_LOCATIONS:
                            ext_locs[name].append(f"{path}:{lineno}")

    wanted_added_set = set(wanted_added)
    orphans = [
        entity_id
        for name in added_capped
        if (max(0, counts.get(name, 0) - 1) if name in wanted_added_set else 0) == 0
        for entity_id in dict.fromkeys(added_by_name[name])
    ]

    external_refs: list[ExternalRef] = []
    seen_eids: set[str] = set()
    for name in iface_ordered:
        fcount = len(ext_files[name])
        if fcount == 0:
            continue
        for eid, kind in iface_by_name[name]:
            if eid in seen_eids:
                continue
            if kind != ChangeKind.REMOVED.value and fcount > MAX_SIGNATURE_CALLER_FILES:
                continue
            seen_eids.add(eid)
            external_refs.append(
                ExternalRef(
                    entity_id=eid,
                    kind=kind,
                    locations=ext_locs[name],
                    file_count=fcount,
                )
            )

    return orphans, external_refs


def unreferenced(repo: Repo, changeset: ChangeSet, head: str | None = None) -> list[str]:
    """Entity ids that were added but whose name appears nowhere else.

    Only additions are considered: a modified function already had callers, or
    the person modifying it knows why it does not.

    Tests are excluded. A test case is invoked by its runner and never by name,
    so every added test would be reported as dead code -- a false alarm that
    also spends the whole lookup budget before reaching any source change.
    """
    added = [c for c in changeset.material()
             if c.kind is ChangeKind.ADDED
             and not c.entity.synthetic
             and not is_test_path(c.entity.path)
             and _is_reference_name(c.entity.name)]
    if not added:
        return []

    # The lookup cap is small, so spend it on the changes that matter most.
    added.sort(key=lambda c: (-score_change(c), c.entity.id))

    by_name: dict[str, list[str]] = {}
    for change in added:
        by_name.setdefault(change.entity.name, []).append(change.entity.id)

    counts = reference_counts(repo, list(by_name), head=head)
    return [entity_id
            for name, ids in by_name.items() if counts.get(name, 1) == 0
            for entity_id in dict.fromkeys(ids)]
