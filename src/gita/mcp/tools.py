"""Tool implementations for the MCP server.

Kept free of the MCP SDK so the contract an agent depends on is testable without
a transport. Delegates directly to ``gita.api`` without CLI arg-parsing.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import threading
from typing import Any, Callable

from .. import api
from ..context import (
    count_tokens,
    entity_diff,
    expand,
    expand_matches,
    focus,
    normalize_entity_query,
    suggest_entities,
)
from ..context.answer import DEFAULT_BUDGET as ANSWER_BUDGET
from ..context.answer import compose
from ..context.rank import Intent
from ..context.resolve import Ambiguous, resolve_entity
from ..index.model import IndexContractError
from ..index.query import QueryError
from ..index.store import IndexStoreError
from ..revisions import diff_revisions
from ..telemetry import record, timed
from ..vcs.git import GitError, GitObjectError, Repo, is_pseudo_rev

DEFAULT_BASE = "HEAD^"
DEFAULT_HEAD = "HEAD"
DEFAULT_BUDGET = ANSWER_BUDGET

_MAX_SUGGESTIONS = 5
_CHANGESET_CACHE_MAX = 32
_PATCH_CACHE_MAX = 128

_CACHE_LOCK = threading.RLock()
_CHANGESET_CACHE: OrderedDict[tuple[str, str, str, bool], Any] = OrderedDict()
_PATCH_CACHE: OrderedDict[tuple[str, str, str, str], str] = OrderedDict()


def clear_caches() -> None:
    """Clear in-process immutable diff and patch caches."""
    with _CACHE_LOCK:
        _CHANGESET_CACHE.clear()
        _PATCH_CACHE.clear()


def _cache_get(cache: OrderedDict, key: tuple) -> Any:
    with _CACHE_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _cache_put(cache: OrderedDict, key: tuple, value: Any, maxsize: int) -> None:
    with _CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)


def _guard(fn: Callable[..., dict]) -> Callable[..., dict]:
    def wrapper(*args, **kwargs) -> dict:
        with timed() as elapsed:
            try:
                result = fn(*args, **kwargs)
            except (QueryError, IndexStoreError, IndexContractError, GitObjectError) as error:
                result = {"status": error.code, "error": {"code": error.code, "message": str(error)}}
            except GitError as error:
                result = {"error": str(error)}
            except (OSError, ValueError) as error:
                result = {"error": f"{type(error).__name__}: {error}"}

        error = result.get("error")
        record({
            "arm": "gita",
            "tool": f"gita_{fn.__name__.removesuffix('_tool')}",
            "repo": kwargs.get("repo_path") or (args[0] if args else None),
            "output_tokens": count_tokens(json.dumps(result, default=str)),
            "latency_ms": elapsed.ms,
            "ok": error is None,
            "error": str(error).split(":")[0] if error else None,
            "truncated": result.get("truncated"),
            "files": result.get("files_changed"),
        })
        return result

    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _open(repo_path: str, *revs: str | None) -> tuple[Repo, list[str | None]]:
    repo = Repo(repo_path)
    resolved: list[str | None] = [None] * len(revs)
    to_resolve: list[tuple[int, str]] = []
    for idx, rev in enumerate(revs):
        if rev is None or rev == "":
            continue
        if is_pseudo_rev(rev):
            resolved[idx] = rev
            continue
        to_resolve.append((idx, rev))

    if len(to_resolve) > 1:
        args = ["rev-parse", "--quiet"]
        for _, rev in to_resolve:
            args.append(f"{rev}^{{commit}}")
        raw = repo.text(*args, check=False).strip()
        lines = raw.splitlines() if raw else []
        if len(lines) == len(to_resolve) and all(len(s) >= 40 and " " not in s for s in lines):
            for (idx, _), sha in zip(to_resolve, lines):
                resolved[idx] = sha
            return repo, resolved

    for idx, rev in to_resolve:
        sha = repo.resolve(rev)
        if not sha:
            raise GitError(f"unknown revision '{rev}' in {repo_path}")
        resolved[idx] = sha
    return repo, resolved


def _cached_diff_revisions(
    repository: Repo,
    base: str,
    head: str | None,
    base_sha: str | None,
    head_sha: str | None,
    *,
    collapse_files: bool = True,
):
    if base_sha and head_sha and not is_pseudo_rev(head):
        key = (str(repository.root), base_sha, head_sha, collapse_files)
        cached = _cache_get(_CHANGESET_CACHE, key)
        if cached is not None:
            return cached
        changeset = diff_revisions(repository, base_sha, head_sha, collapse_files=collapse_files)
        _cache_put(_CHANGESET_CACHE, key, changeset, _CHANGESET_CACHE_MAX)
        return changeset
    return diff_revisions(repository, base, head, collapse_files=collapse_files)


def _cached_entity_diff(
    repository: Repo,
    base: str,
    head: str | None,
    base_sha: str | None,
    head_sha: str | None,
    target: str,
) -> str:
    if base_sha and head_sha and not is_pseudo_rev(head):
        key = (str(repository.root), base_sha, head_sha, target)
        cached = _cache_get(_PATCH_CACHE, key)
        if cached is not None:
            return cached
        patch = entity_diff(repository, base_sha, head_sha, target)
        if patch:
            _cache_put(_PATCH_CACHE, key, patch, _PATCH_CACHE_MAX)
        return patch
    return entity_diff(repository, base, head, target)


def _suggestions(changeset, omitted: list[str] | None = None) -> list[dict[str, str]]:
    """What an agent can usefully call next, targeting omitted entities first."""
    material = changeset.material()
    if omitted:
        by_id = {c.entity.id: c for c in material}
        out: list[dict[str, str]] = []
        for entity_id in omitted[:_MAX_SUGGESTIONS]:
            change = by_id.get(entity_id)
            action = ("gita_expand" if change and change.entity.is_container
                      else "gita_show")
            out.append({"tool": action, "entity": entity_id})
        return out
    out = []
    for change in material[:_MAX_SUGGESTIONS]:
        entity = change.entity
        action = "gita_expand" if entity.is_container else "gita_show"
        out.append({"tool": action, "entity": entity.id})
    return out


@_guard
def diff_tool(repo: str, base: str = DEFAULT_BASE, head: str | None = DEFAULT_HEAD,
              budget: int = DEFAULT_BUDGET, filter: str = "",
              interface_only: bool = False, brief: bool = False,
              intent: str = "", patch: bool = False, indexed: bool = True,
              scope: str | None = None, generation: str | None = None) -> dict[str, Any]:
    """A complete answer in one call: summary, files, entities and the code.

    Pass the task you are working on as ``intent`` -- the entities it names are
    ranked first, and nothing is hidden by doing so.

    Returns `next` only when the budget forced something out; otherwise there is
    nothing left to drill into and a follow-up call would waste a whole turn.
    """
    if (scope is not None or generation is not None) and not indexed:
        raise ValueError("scope and generation require indexed=true")
    if indexed or patch:
        payload = api.diff(
            repo, base=base, head=head, budget=budget, filter=filter,
            interface_only=interface_only, brief=brief, intent=intent,
            patch=patch, indexed=indexed, scope=scope, generation=generation,
            surface="mcp",
        )
        if not patch and "error" not in payload:
            omitted = payload.get("omitted") or []
            payload["next"] = (
                [{"tool": "gita_show", "entity": entity_id}
                 for entity_id in omitted[:_MAX_SUGGESTIONS]]
                if payload.get("truncated") else []
            )
        return payload
    repository, (base_sha, head_sha) = _open(repo, base, head)
    changeset = _cached_diff_revisions(repository, base, head, base_sha, head_sha)
    selected = focus(changeset, filter, interface_only)
    parsed = Intent.parse(intent)
    all_material = changeset.material()
    if (filter.strip() or interface_only) and not selected.material() and all_material:
        changed_files = sorted({c.entity.path for c in all_material})
        label = (f"filter '{filter.strip()}'" if filter.strip()
                 else "interface_only=true")
        if filter.strip() and interface_only:
            label = f"filter '{filter.strip()}' with interface_only=true"
        file_word = "file" if len(changed_files) == 1 else "files"
        text = (f"no material changes matched {label} "
                f"({len(all_material)} material changes across "
                f"{len(changed_files)} {file_word})")
        suggestions = (suggest_entities([c.entity.id for c in all_material], filter)
                       if filter.strip() else [])
        return {
            "base": base,
            "head": head,
            "answer": text,
            "tokens": count_tokens(text),
            "budget": budget,
            "truncated": False,
            "detailed": [],
            "omitted": [],
            "capped_by_raw": False,
            "intent_terms": list(parsed.terms),
            "files_changed": changeset.files_changed,
            "noise_filtered": len(changeset) - len(all_material),
            "changes": [],
            "next": [],
            "available_files": changed_files[:20],
            "suggestions": suggestions,
        }

    result = compose(repository, base, head, selected, budget=budget,
                     detail=not brief, intent=parsed, surface="mcp")

    return {
        "base": base,
        "head": head,
        "answer": result.text,
        "tokens": result.tokens,
        "budget": budget,
        "truncated": result.truncated,
        "detailed": result.detailed,
        "omitted": result.omitted,
        "capped_by_raw": result.capped_by_raw,
        "intent_terms": list(parsed.terms),
        "files_changed": changeset.files_changed,
        "noise_filtered": len(changeset) - len(all_material),
        "changes": [
            {"id": c.entity.id, "kind": c.kind.value,
             "interface": c.affects_interface}
            for c in selected.material()
        ],
        "next": _suggestions(selected, result.omitted) if result.truncated else [],
    }


@_guard
def expand_tool(repo: str, entity: str, base: str = DEFAULT_BASE,
                head: str | None = DEFAULT_HEAD,
                budget: int = DEFAULT_BUDGET,
                intent: str = "", indexed: bool = True,
                scope: str | None = None, generation: str | None = None) -> dict[str, Any]:
    """Descendants of a rolled-up container or changed entities in a file."""
    if indexed:
        return api.expand(
            repo, entity, base=base, head=head, budget=budget, intent=intent,
            scope=scope, generation=generation,
        )
    repository, (base_sha, head_sha) = _open(repo, base, head)
    changeset = _cached_diff_revisions(
        repository, base, head, base_sha, head_sha, collapse_files=False,
    )
    target = normalize_entity_query(entity) or entity
    matched = expand_matches(changeset, target)
    if not matched:
        ids = [c.entity.id for c in changeset.material()]
        try:
            resolved = resolve_entity(ids, entity)
        except Ambiguous as error:
            return {"error": "ambiguous", "entity": entity, "matches": error.matches}
        if resolved and resolved != target:
            target = resolved
            matched = expand_matches(changeset, target)

    parsed = Intent.parse(intent)
    lines = expand(changeset, target, budget=budget, intent=parsed) if matched else []
    if not lines:
        material = changeset.material()
        ids = [c.entity.id for c in material]
        changed_files = sorted({c.entity.path for c in material})
        return {
            "error": f"no nested changes under '{entity}'",
            "entity": entity,
            "suggestions": suggest_entities(ids, entity),
            "changed_files": changed_files[:20],
        }

    return {
        "entity": target,
        "lines": lines,
        "tokens": count_tokens("\n".join(lines)),
        "next": [{"tool": "gita_show", "entity": c.entity.id}
                 for c in matched[:_MAX_SUGGESTIONS]],
    }


@_guard
def show_tool(repo: str, entity: str, base: str = DEFAULT_BASE,
              head: str | None = DEFAULT_HEAD, *, indexed: bool = True,
              scope: str | None = None, generation: str | None = None) -> dict[str, Any]:
    """L2: the exact hunks for one entity (or file path). The expensive layer."""
    if indexed:
        return api.show(repo, entity, base=base, head=head, scope=scope, generation=generation)
    repository, (base_sha, head_sha) = _open(repo, base, head)
    target = normalize_entity_query(entity) or entity
    # Bare symbol names (no path separator or ::) resolve immediately from a
    # cached ChangeSet without failing a wasted entity_diff first.
    if ("::" not in target and "/" not in target and "\\" not in target
            and base_sha and head_sha and not is_pseudo_rev(head)):
        cached_cs = _cache_get(
            _CHANGESET_CACHE, (str(repository.root), base_sha, head_sha, True),
        )
        if cached_cs is not None:
            ids = [c.entity.id for c in cached_cs.material()]
            try:
                resolved = resolve_entity(ids, entity)
            except Ambiguous as error:
                return {"error": "ambiguous", "entity": entity, "matches": error.matches}
            if resolved:
                target = resolved

    patch = _cached_entity_diff(repository, base, head, base_sha, head_sha, target)
    if not patch:
        changeset = _cached_diff_revisions(repository, base, head, base_sha, head_sha)
        material = changeset.material()
        ids = [c.entity.id for c in material]
        try:
            resolved = resolve_entity(ids, entity)
        except Ambiguous as error:
            return {"error": "ambiguous", "entity": entity, "matches": error.matches}
        if resolved:
            target = resolved
            patch = _cached_entity_diff(repository, base, head, base_sha, head_sha, target)
        if not patch:
            changed_files = sorted({c.entity.path for c in material})
            return {
                "error": f"entity '{entity}' not found in either revision",
                "entity": entity,
                "suggestions": suggest_entities(ids, entity),
                "changed_files": changed_files[:20],
            }
    return {"entity": target, "patch": patch, "tokens": count_tokens(patch)}


@_guard
def history_tool(repo: str, entity: str | None = None, base: str | None = None,
                 head: str | None = None, indexed: bool = True,
                 scope: str | None = None, generation: str | None = None,
                 at: str | None = None, order: str | None = None,
                 limit: int = 20, cursor: str | None = None, brief: bool = False,
                 budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """History of one entity, or transitions across two explicit commits.

    Indexed entity history follows supported lineage. Indexed ranges are
    chronological events, not endpoint diffs; resume with the returned range.
    Exact-source patches are included within budget by default. brief=true
    skips source reads; patch_status distinguishes budget and source omissions.
    Boundary events include unaccepted `candidates` when similarity or ambiguity
    leads were recorded.
    """
    return api.history(
        repo, entity=entity, base=base, head=head, indexed=indexed, scope=scope,
        generation=generation, at=at, order=order, limit=limit, cursor=cursor,
        brief=brief, budget=budget, provenance=provenance,
    )


@_guard
def id_tool(repo: str, entity: str, scope: str | None = None,
            generation: str | None = None, at: str | None = None,
            historical: bool = False, limit: int = 20, cursor: str | None = None,
            budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """Resolve a name, locator or identity prefix without guessing ambiguous matches."""
    return api.resolve_id(
        repo, entity, scope=scope, generation=generation, at=at,
        historical=historical, limit=limit, cursor=cursor, budget=budget,
        provenance=provenance,
    )


@_guard
def entity_tool(repo: str, entity: str | None = None, *, path: str | None = None,
                entities: list[str] | tuple[str, ...] | None = None,
                scope: str | None = None, generation: str | None = None,
                at: str | None = None, historical: bool = False,
                include_source: bool = True, limit: int = 20,
                cursor: str | None = None, budget: int = DEFAULT_BUDGET,
                provenance: bool = False) -> dict[str, Any]:
    """One-shot entity lookup (single or batch) or file outline.

    Pass ``entity`` (bare name, ``path::name`` locator, ``eid1_``/``oeid1_``
    prefix, or short ``occ1_`` prefix) to inspect one entity, ``entities`` for
    a shared-session batch lookup, or ``path`` to list all indexed entities in
    a repository-relative file.
    """
    modes = sum(bool(x) for x in (entity, path, entities))
    if modes != 1:
        raise ValueError("pass exactly one of entity, entities, or path")
    if entities is not None:
        items = api.entities_batch(
            repo, entities, scope=scope, generation=generation, at=at,
            historical=historical, include_source=include_source, limit=limit,
            budget=budget, provenance=provenance,
        )
        return {"command": "entity_batch", "status": "ok", "error": None, "items": items,
                "engine": "indexed"}
    if path is not None:
        return api.entities(
            repo, path, at=at, scope=scope or "default", generation=generation,
            limit=limit, cursor=cursor, budget=budget, provenance=provenance,
        )
    assert entity is not None
    return api.entity(
        repo, entity, scope=scope, generation=generation, at=at,
        historical=historical, include_source=include_source, limit=limit,
        budget=budget, provenance=provenance,
    )


@_guard
def index_tool(repo: str, action: str = "status", scope: str | None = None,
               ref: str | None = None, since: str | None = None, rebuild: bool = False,
               workers: int | None = None, parse_timeout: float | None = None,
               generation: str | None = None, source_check: bool = False,
               budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """Inspect status, explicitly build/update, verify, or collect an index generation.

    Build and gc write local index storage, never Git source or commits.
    Verify runs the standalone read-only F4 verifier (optional source_check).
    """
    if action not in {"status", "build", "verify", "gc"}:
        raise ValueError("action must be status, build, verify or gc")
    return api.index(
        repo, action=action, scope=scope, ref=ref, since=since, rebuild=rebuild,
        workers=workers, parse_timeout=parse_timeout, generation=generation,
        source_check=source_check, budget=budget, provenance=provenance,
    )


@_guard
def state_tool(repo: str, eid: str, at: str | None = None, scope: str = "default",
               generation: str | None = None, budget: int = DEFAULT_BUDGET,
               provenance: bool = False) -> dict[str, Any]:
    """State of a full EID at a committed revision: present, removed, absent or unknown."""
    return api.state(
        repo, eid, at=at, scope=scope, generation=generation, budget=budget,
        provenance=provenance,
    )


@_guard
def entities_tool(repo: str, path: str, at: str | None = None, scope: str = "default",
                  generation: str | None = None, limit: int = 20, cursor: str | None = None,
                  budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """Page exact occurrences in a repository-relative file at a pinned revision."""
    return api.entities(
        repo, path, at=at, scope=scope, generation=generation, limit=limit,
        cursor=cursor, budget=budget, provenance=provenance,
    )


@_guard
def source_tool(repo: str, occurrence: dict[str, Any] | str, at: str | None = None,
                scope: str = "default", generation: str | None = None,
                budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """Retrieve exact committed bytes from a returned occurrence dict or short ``occ1_`` ID.

    Content is UTF-8 text when lossless, otherwise base64. A budget error is
    returned rather than truncating source. Occurrence dicts pin their generation.
    """
    return api.source(
        repo, occurrence, at=at, scope=scope, generation=generation, budget=budget,
        provenance=provenance,
    )


@_guard
def related_tool(repo: str, entity: str, scope: str | None = None,
                 generation: str | None = None, at: str | None = None,
                 limit: int = 15, min_co_changes: int = 1,
                 min_confidence: float = 0.0, max_commit_entities: int = 50,
                 include_removed: bool = False, budget: int = DEFAULT_BUDGET,
                 provenance: bool = False) -> dict[str, Any]:
    """Top historically co-changed entities and tests for one resolved entity.

    Mined from the indexed entity event log (historical co-change, not a static
    call graph). Works across files and languages and survives entity renames.
    """
    return api.related(
        repo, entity, scope=scope, generation=generation, at=at, limit=limit,
        min_co_changes=min_co_changes, min_confidence=min_confidence,
        max_commit_entities=max_commit_entities, include_removed=include_removed,
        budget=budget, provenance=provenance,
    )


@_guard
def impact_tool(repo: str, base: str = "HEAD", head: str | None = None,
                scope: str | None = None, generation: str | None = None,
                limit: int = 20, min_co_changes: int = 2,
                min_confidence: float = 0.3, max_commit_entities: int = 50,
                budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """Historically coupled live entities NOT yet modified in ``base..head`` or worktree.

    Pass base="HEAD", head=null (the default) to inspect uncommitted edits;
    pass base/head (or base="main...HEAD") for a committed range. Evaluates
    co-change strictly on history at or before the base commit (leakage-free).
    """
    return api.impact(
        repo, base=base, head=head, scope=scope, generation=generation,
        limit=limit, min_co_changes=min_co_changes,
        min_confidence=min_confidence, max_commit_entities=max_commit_entities,
        relax_if_empty=(min_co_changes <= 2),
        budget=budget, provenance=provenance,
    )


@_guard
def hotspots_tool(repo: str, scope: str | None = None,
                  generation: str | None = None, at: str | None = None,
                  since: str | None = None, limit: int = 20,
                  path_filter: str | None = None, category: str | None = None,
                  include_removed: bool = False, max_commit_entities: int = 50,
                  budget: int = DEFAULT_BUDGET, provenance: bool = False) -> dict[str, Any]:
    """Rank repository entities by churn, recency, signature instability, and oscillations.

    Supports time or commit windows via ``since`` (e.g., ``"30d"``, ``"90d"``,
    ``"50"``, ``"2026-08-01"``, or a commit SHA), optional ``path_filter``
    substring, and ``category`` (``code``, ``test``, ``config``, or ``doc``).
    """
    return api.hotspots(
        repo, scope=scope, generation=generation, at=at, since=since,
        limit=limit, path_filter=path_filter, category=category,
        include_removed=include_removed, max_commit_entities=max_commit_entities,
        budget=budget, provenance=provenance,
    )


@_guard
def context_tool(repo: str, entity: str, scope: str | None = None,
                 generation: str | None = None, at: str | None = None,
                 history_limit: int = 5, related_limit: int = 8,
                 include_source: bool = True, include_patches: bool = True,
                 include_worktree: bool = True, max_source_lines: int = 160,
                 max_patch_lines: int = 30, max_commit_entities: int = 50,
                 budget: int = 3000, provenance: bool = False) -> dict[str, Any]:
    """Flagship one-shot pre-edit briefing for one entity (< 3,000 tokens default).

    Returns identity + span + source, live single-file working-tree delta (if
    dirty), churn/oscillation/revert risk & repo percentile, last N material
    commits with patches, and top historically coupled siblings & tests. Never
    guesses on ambiguity; reports trimmed fields explicitly under ``budget``.
    """
    return api.context(
        repo, entity, scope=scope, generation=generation, at=at,
        history_limit=history_limit, related_limit=related_limit,
        include_source=include_source, include_patches=include_patches,
        include_worktree=include_worktree, max_source_lines=max_source_lines,
        max_patch_lines=max_patch_lines, max_commit_entities=max_commit_entities,
        budget=budget, provenance=provenance,
    )


SERVER_TOOLS = {
    "gita_diff": diff_tool,
    "gita_show": show_tool,
    "gita_context": context_tool,
    "gita_impact": impact_tool,
    "gita_related": related_tool,
    "gita_entity": entity_tool,
}

TOOLS = {
    **SERVER_TOOLS,
    "gita_expand": expand_tool,
    "gita_history": history_tool,
    "gita_id": id_tool,
    "gita_hotspots": hotspots_tool,
    "gita_index": index_tool,
    "gita_state": state_tool,
    "gita_source": source_tool,
    "gita_entities": entities_tool,
}
