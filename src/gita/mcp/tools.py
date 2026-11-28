"""Tool implementations for the MCP server.

Kept free of the MCP SDK so the contract an agent depends on is testable without
a transport. Delegates directly to ``gita.api`` without CLI arg-parsing.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from .. import api
from ..context import (
    count_tokens,
    entity_diff,
    expand,
    expand_matches,
    normalize_entity_query,
    suggest_entities,
)
from ..context.answer import DEFAULT_BUDGET as ANSWER_BUDGET
from ..context.rank import Intent
from ..context.resolve import Ambiguous, resolve_entity
from ..index.model import IndexContractError
from ..index.query import QueryError
from ..index.store import IndexStoreError
from ..revisions import diff_revisions
from ..telemetry import record, timed
from ..vcs.git import GitError, GitObjectError, Repo

DEFAULT_BASE = "HEAD^"
DEFAULT_HEAD = "HEAD"
DEFAULT_BUDGET = ANSWER_BUDGET

_MAX_SUGGESTIONS = 5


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


def _open(repo_path: str, *revs: str | None) -> Repo:
    repo = Repo(repo_path)
    for rev in revs:
        if rev is None or rev == "":
            continue
        if not repo.resolve(rev):
            raise GitError(f"unknown revision '{rev}' in {repo_path}")
    return repo


@_guard
def diff_tool(repo: str, base: str = DEFAULT_BASE, head: str | None = DEFAULT_HEAD,
              budget: int = DEFAULT_BUDGET, filter: str = "",
              interface_only: bool = False, brief: bool = False,
              intent: str = "", patch: bool = False, indexed: bool = False,
              scope: str | None = None, generation: str | None = None) -> dict[str, Any]:
    """A complete answer in one call: summary, files, entities and the code.

    Returns `next` only when the budget forced something out; otherwise there is
    nothing left to drill into and a follow-up call would waste a whole turn.
    """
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


@_guard
def expand_tool(repo: str, entity: str, base: str = DEFAULT_BASE,
                head: str | None = DEFAULT_HEAD,
                budget: int = DEFAULT_BUDGET,
                intent: str = "") -> dict[str, Any]:
    """Descendants of a rolled-up container or changed entities in a file."""
    repository = _open(repo, base, head)
    changeset = diff_revisions(repository, base, head, collapse_files=False)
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
              head: str | None = DEFAULT_HEAD) -> dict[str, Any]:
    """L2: the exact hunks for one entity (or file path). The expensive layer."""
    repository = _open(repo, base, head)
    target = normalize_entity_query(entity) or entity
    patch = entity_diff(repository, base, head, target)
    if not patch:
        changeset = diff_revisions(repository, base, head)
        material = changeset.material()
        ids = [c.entity.id for c in material]
        try:
            resolved = resolve_entity(ids, entity)
        except Ambiguous as error:
            return {"error": "ambiguous", "entity": entity, "matches": error.matches}
        if resolved:
            target = resolved
            patch = entity_diff(repository, base, head, target)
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
                 head: str | None = None, indexed: bool = False,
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
def entity_tool(repo: str, entity: str | None = None, path: str | None = None,
                scope: str | None = None, generation: str | None = None,
                at: str | None = None, historical: bool = False,
                include_source: bool = True, limit: int = 20,
                cursor: str | None = None, budget: int = DEFAULT_BUDGET,
                provenance: bool = False) -> dict[str, Any]:
    """One-shot lookup for one entity (identity, state, location, exact source) or all entities in a file.

    Pass ``entity`` (bare name, ``path::name`` locator, ``eid1_``/``oeid1_`` prefix,
    or short ``occ1_`` occurrence prefix) to inspect one entity, or pass ``path``
    to list all indexed entities in a repository-relative file.
    """
    if path is not None and entity is not None:
        raise ValueError("Supply either entity or path, not both")
    if path is not None:
        return api.entities(
            repo, path, at=at, scope=scope or "default", generation=generation,
            limit=limit, cursor=cursor, budget=budget, provenance=provenance,
        )
    if not entity:
        raise ValueError("Supply either entity or path")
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


TOOLS = {
    "gita_diff": diff_tool,
    "gita_show": show_tool,
    "gita_history": history_tool,
    "gita_entity": entity_tool,
    "gita_index": index_tool,
}
