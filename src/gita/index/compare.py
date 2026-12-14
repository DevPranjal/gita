"""Compare two committed revisions using the indexed engine.

TWO ENGINES, ONE VOCABULARY
---------------------------
gita has two entity engines, and until now only one of them could answer
"what changed between these two revisions":

*legacy*   ``entities/extractor.py`` + ``diff/differ.py``. Re-derives entities
           from both revisions on every call and pairs them up heuristically:
           exact content hash first, then body hash, then a 0.6 Jaccard
           similarity threshold on three-token shingles. Fast, needs nothing
           built in advance, works on the worktree -- and *guesses*. A rename is
           accepted because two functions look 60% alike.

*indexed*  ``index/`` (F0-F3). Identity is decided once, at build time, under
           the strict policy in ``matching.py``: similarity never becomes
           identity, relocations need distinctive exact evidence, copies get
           distinct identities, and anything short of that stays ambiguous
           rather than being resolved. The answer is then read back from a
           pinned, immutable generation.

This module compares net active entity states at two committed endpoints using
the indexed engine's persistent EIDs and converts those transitions into the
same ``ChangeSet`` of ``EntityChange`` that the whole ``context/`` layer already
consumes, so the headline, rollup, ranking and rendering work unchanged. The
engine changes; the vocabulary does not.

Unlike ``history A B --indexed`` (which replays every intermediate transition,
including reverted or transient edits), indexed compare produces a true net
endpoint diff between ``base`` and ``head``.

WHAT THIS CANNOT DO, AND WHY IT IS NOT A DEFECT
----------------------------------------------
The indexed engine reads published generations and never builds on demand, so
indexed compare:

* requires ``gita index`` to have been run for the scope,
* covers only commits on that generation's first-parent membership, and
* overlays dirty and untracked files on the committed baseline read-only.

This is the default comparison engine. Missing scope evidence is an error, not
permission to substitute a heuristic derived comparison.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ..diff.changes import ChangeKind, ChangeSet, EntityChange
from ..entities.model import Entity, EntityKind
from ..vcs.git import GitOid
from .query import QueryError, open_index

#: One page of events per round trip. The query layer caps limits at 1000; this
#: is smaller so a very large range streams rather than materialising at once.
PAGE = 200

#: Flags that mean the bytes moved but the meaning did not. Kept here rather
#: than inferred, so a new flag in matching.py surfaces as an explicit unknown
#: instead of being silently folded into "body changed".
_COSMETIC_ONLY = frozenset({"cosmetic", "mode_changed"})


def _digest(value: Any) -> str:
    """A stable short digest of an indexed representation.

    The legacy ``Entity`` carries four hashes that its own differ uses to
    classify changes. Here the classification has already been made by the
    indexed engine, so these exist only to keep the dataclass honest and
    comparable. They are derived from real stored evidence -- never invented --
    and an unknown representation stays empty rather than being given a
    plausible-looking value.
    """
    if value is None:
        return ""
    return hashlib.blake2b(repr(value).encode("utf8"), digest_size=8).hexdigest()


def _signature_text(version) -> str:
    """A readable signature from the stored token representation.

    Intent ranking scores against this, so it is worth reconstructing rather
    than leaving blank; but it is the indexed tokens joined, not a re-parse of
    the source, and it is not claimed to be the original text.
    """
    tokens = getattr(version, "signature", None)
    if not tokens:
        return ""
    return " ".join(str(token) for token in tokens)[:200]


def _entity(session, occurrence: dict) -> Entity | None:
    """Build a legacy-shaped ``Entity`` from one indexed occurrence."""
    if occurrence is None:
        return None
    path = occurrence.get("path")
    if path is None:
        # A path that is not valid UTF-8 has no legacy representation. Dropping
        # it silently would under-report the change, so the caller counts it.
        return None

    definition, version = session._definition(occurrence["definition_id"])
    names = list(occurrence.get("names") or definition.names)
    span = occurrence["span"]

    try:
        kind = EntityKind(definition.kind)
    except ValueError:
        # The indexed kind vocabulary is drawn from the same language specs, so
        # this should not happen -- but guessing a kind would corrupt ranking.
        kind = EntityKind.MODULE if definition.synthetic_root else EntityKind.TYPE

    synthetic = bool(definition.synthetic_root)
    entity_id = path if synthetic else (f"{path}::{'::'.join(names)}" if names else path)
    if synthetic or definition.parent_id is None:
        parent_entity_id = None
    elif len(names) > 1:
        parent_entity_id = f"{path}::{'::'.join(names[:-1])}"
    else:
        parent_entity_id = path

    return Entity(
        id=entity_id,
        kind=kind,
        name=names[-1] if names else path,
        path=path,
        start_line=span["start_line"],
        end_line=span["end_line"],
        raw_hash=version.source_digest.hex() if version.source_digest else "",
        content_hash=version.id,
        signature_hash=_digest(getattr(version, "signature", None)),
        body_hash=_digest(getattr(version, "body", None)),
        body_size=len(getattr(version, "body", None) or ()),
        signature=_signature_text(version),
        parent_id=parent_entity_id,
        synthetic=synthetic,
    )


def _classify(event: dict) -> ChangeKind:
    """Map indexed event flags onto the context layer's change vocabulary.

    Order matters and mirrors severity: a rename that also edited the body is
    reported as a rename, because that is the fact a caller needs first.
    """
    flags = set(event.get("flags") or ())
    source, destination = event.get("source"), event.get("destination")

    if source is None and destination is not None:
        return ChangeKind.ADDED
    if destination is None and source is not None:
        return ChangeKind.REMOVED

    if "renamed" in flags:
        return ChangeKind.RENAMED
    if "moved" in flags:
        return ChangeKind.MOVED
    if "signature_changed" in flags:
        return ChangeKind.SIGNATURE_CHANGED
    if flags & {"body_changed", "own_content_changed", "descendant_changed"}:
        return ChangeKind.BODY_CHANGED
    if flags and not flags - _COSMETIC_ONLY:
        return ChangeKind.COSMETIC
    return ChangeKind.UNCHANGED


def _change(session, event: dict) -> EntityChange | None:
    flags = set(event.get("flags") or ())
    current = _entity(session, event.get("destination"))
    previous = _entity(session, event.get("source"))
    if current is None and previous is None:
        return None

    kind = _classify(event)
    # An event the indexed engine itself marked immaterial is noise here too.
    if not event.get("material", True) and kind not in (
            ChangeKind.ADDED, ChangeKind.REMOVED):
        kind = ChangeKind.COSMETIC

    return EntityChange(
        kind=kind,
        current=current,
        previous=previous,
        signature_changed="signature_changed" in flags,
        body_changed=bool(flags & {"body_changed", "own_content_changed"}),
        # Deliberately None. The indexed engine does not accept similarity as
        # identity, so there is no score behind these pairings to report, and
        # inventing one would misrepresent how the match was made.
        similarity=None,
    )


def _unparsed_file_entity(
    repository,
    path: str,
    blob_info: dict[str, Any] | None,
    *,
    skip_binary: bool = False,
) -> Entity | None:
    if blob_info is None:
        return None
    hex_oid = blob_info["hex"]
    oid = GitOid(blob_info["object_format"], bytes.fromhex(hex_oid))
    obj = repository.read_object(oid)
    if skip_binary and (obj is None or obj.object_type != "blob" or b"\x00" in obj.data[:8000]):
        return None
    line_count = 1
    if obj is not None and obj.object_type == "blob" and b"\x00" not in obj.data[:8000]:
        line_count = max(1, len(obj.data.decode("utf-8", "replace").replace("\r\n", "\n").splitlines()))
    return Entity(
        id=path,
        kind=EntityKind.MODULE,
        name="<file>",
        path=path,
        start_line=1,
        end_line=line_count,
        raw_hash=hex_oid,
        content_hash=hex_oid,
        signature_hash="",
        synthetic=True,
    )


def _unparsed_status(item: dict[str, Any]) -> str:
    head_status = item.get("head_status")
    if head_status not in (None, "present"):
        return str(head_status)
    base_status = item.get("base_status")
    if base_status not in (None, "present"):
        return str(base_status)
    return "parse_error"


def compare(repository, base: str, head: str | None, *, scope: str = "default",
            generation: str | None = None, page: int = PAGE
            ) -> tuple[ChangeSet, dict[str, Any]]:
    """Net endpoint ``(changeset, coverage)`` for ``base..head`` via the indexed engine.

    When ``head`` is ``None``, overlays dirty and untracked working-tree files on
    top of the committed ``base`` generation (read-only; never modifies SQLite).
    When ``head`` is a committed revision, compares active entity bindings at
    ``base`` and ``head`` joined by persistent EID: multi-commit edits collapse
    into one net change, and reverted or transient entities vanish. When ``head``
    is in the published generation and ``base`` is a strict off-first-parent
    ancestor of ``head`` (such as a merge-updated branch base), runs a read-only
    committed overlay against ``head``'s indexed generation. Use
    ``history base head --indexed`` when you want chronological intermediate
    transitions.

    Coverage is returned, not discarded, because indexed compare inherits the
    index's completeness. An index built with parse gaps cannot prove that an
    entity continued across one, so it honestly reports a departure and a birth
    where a complete index would have reported one edit. Presenting that as a
    finished answer -- "this function was deleted and another added" -- would be
    the tool inventing a story out of its own incompleteness.

    Raises ``QueryError`` when no index covers the request -- deliberately, so
    the caller can fall back or tell the user to build one. Manufacturing an
    answer from a different engine under the same flag would make the two
    indistinguishable in the output.
    """
    del page  # retained for signature compatibility with callers
    if head is None:
        from ..vcs.git import Repo
        from .overlay import compare_worktree

        return compare_worktree(Repo(repository.root), base, scope=scope, generation=generation)
    changeset = ChangeSet()
    paths: set[str] = set()
    undecodable = 0
    coverage: dict[str, Any] = {}
    unparsed_changes: list[dict[str, Any]] = []
    excluded_changes: list[dict[str, Any]] = []

    with open_index(repository, scope, generation) as session:
        try:
            result = session.endpoint_diff(base, head)
        except QueryError as exc:
            if exc.code != "outside_scope":
                raise
            try:
                head_oid, head_seq = session._at(head)
            except QueryError:
                raise exc from None
            try:
                base_oid = repository.resolve(base)
            except Exception:
                raise exc from None
            if not repository.is_ancestor(base_oid, head_oid):
                raise exc from None
            from .overlay import _compare_committed_overlay_in_session

            changeset, coverage, _, unparsed_changes, excluded_changes = _compare_committed_overlay_in_session(
                repository, session, base_oid, head_oid, head_seq,
            )
            paths = {c.entity.path for c in changeset.changes}
            undecodable = changeset.files_skipped
        else:
            coverage = {**(result.get("coverage") or {}), "comparison_mode": "endpoint_diff"}
            unparsed_changes = list(result.get("unparsed_changes") or ())
            excluded_changes = list(result.get("excluded_changes") or ())
            for transition in result["changes"]:
                change = _change(session, transition)
                if change is None:
                    undecodable += 1
                    continue
                changeset.add(change)
                paths.add(change.entity.path)

    if unparsed_changes:
        unparsed_summary: list[dict[str, str]] = []
        for item in unparsed_changes:
            path = item["path"]
            prev_entity = _unparsed_file_entity(repository, path, item.get("base_blob"))
            curr_entity = _unparsed_file_entity(repository, path, item.get("head_blob"))
            if prev_entity is None and curr_entity is None:
                continue
            if prev_entity is None:
                kind = ChangeKind.ADDED
            elif curr_entity is None:
                kind = ChangeKind.REMOVED
            else:
                kind = ChangeKind.BODY_CHANGED
            changeset.add(EntityChange(
                kind=kind,
                current=curr_entity,
                previous=prev_entity,
                body_changed=(kind == ChangeKind.BODY_CHANGED),
                similarity=None,
            ))
            changeset.parse_errors += 1
            paths.add(path)
            unparsed_summary.append({"path": path, "status": _unparsed_status(item)})
        if unparsed_summary:
            coverage = {**coverage, "unparsed_changed_files": unparsed_summary}

    if excluded_changes:
        for item in excluded_changes:
            path = item["path"]
            prev_entity = _unparsed_file_entity(
                repository, path, item.get("base_blob"), skip_binary=True,
            )
            curr_entity = _unparsed_file_entity(
                repository, path, item.get("head_blob"), skip_binary=True,
            )
            if prev_entity is None and curr_entity is None:
                continue
            if prev_entity is None:
                kind = ChangeKind.ADDED
            elif curr_entity is None:
                kind = ChangeKind.REMOVED
            else:
                kind = ChangeKind.BODY_CHANGED
            changeset.add(EntityChange(
                kind=kind,
                current=curr_entity,
                previous=prev_entity,
                body_changed=(kind == ChangeKind.BODY_CHANGED),
                similarity=None,
            ))
            paths.add(path)

    # Equal source at the same locator is not a code edit. Cancel only its
    # multiplicity in this source view; never join the unproven EIDs.
    departures: dict[tuple[str, EntityKind, str], list[EntityChange]] = {}
    for change in changeset.by_kind(ChangeKind.REMOVED):
        entity = change.entity
        if entity.raw_hash:
            departures.setdefault((entity.id, entity.kind, entity.raw_hash), []).append(change)
    identity_only = 0
    for change in changeset.by_kind(ChangeKind.ADDED):
        entity = change.entity
        candidates = departures.get((entity.id, entity.kind, entity.raw_hash), [])
        if candidates:
            previous = candidates.pop()
            previous.kind = change.kind = ChangeKind.UNCHANGED
            identity_only += 2
    if identity_only:
        coverage = {**coverage, "identity_only_transitions": identity_only}

    changeset.files_changed = len(paths)
    # Not "skipped because uninteresting": these are entities whose raw path is
    # not valid UTF-8 and so has no legacy representation. Counted rather than
    # dropped, because a silent omission is the one thing this project refuses.
    changeset.files_skipped = undecodable
    return changeset, coverage


def coverage_warning(coverage: dict[str, Any]) -> str:
    """A one-line caveat when the index behind an answer could be wrong.

    Keyed on ``gaps``, not ``status``. They answer different questions: an
    index that skipped a LICENSE is honestly ``partial``, but nothing about it
    can turn an edit into a delete plus an add, and warning about it taught a
    reader to ignore the line that matters. Only evidence whose absence can
    break continuity earns a caveat -- and the advice has to be reachable, so
    a rebuild is offered only when a rebuild could actually help.
    """
    if not coverage:
        return ""
    gaps = coverage.get("gaps") or 0
    unparsed = coverage.get("unparsed_changed_files") or []
    if unparsed:
        listed = ", ".join(f"{item['path']} ({item['status']})" for item in unparsed[:5])
        more = f" (+{len(unparsed) - 5} more)" if len(unparsed) > 5 else ""
        gap_count = max(gaps, len(unparsed))
        return (
            f"[index coverage {coverage.get('status', 'partial')}, {gap_count} gaps: "
            f"{len(unparsed)} changed file(s) shown as file-level diffs without AST entities: "
            f"{listed}{more}]"
        )
    if not gaps:
        return ""
    return (f"[index coverage {coverage.get('status', 'unknown')}, {gaps} gaps: "
            "entities across a parse gap may be reported as removed and added "
            "rather than changed; rebuild the index to narrow this]")


__all__ = ["compare", "coverage_warning", "QueryError", "PAGE"]

