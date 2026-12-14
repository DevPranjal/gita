"""Direct Python SDK for gita's structural and indexed engines.

Provides typed, transport-free operations consumed directly by the MCP server,
CLI, web explorer, and Python callers without CLI argument-parsing indirection.
"""

from __future__ import annotations

import base64
import difflib
import json
import sqlite3
from collections.abc import Sequence
from typing import Any, Literal

from .context import count_tokens, entity_diff, expand as expand_lines, expand_matches, focus, suggest_entities
from .context.answer import DEFAULT_BUDGET, compose, material_patch
from .context.patch import _absolute, change_diff
from .context.rank import Intent
from .context.resolve import Ambiguous, normalize_entity_query, resolve_entity
from .diff.changes import ChangeKind, EntityChange
from .index import builder, context_pack, coupling, hooks, query, store as storage, verify
from .index.compare import compare as indexed_compare, coverage_warning
from .index.model import GitOid, IndexContractError
from .index.query import QueryError
from .index.store import IndexStore, IndexStoreError
from .revisions import diff_revisions
from .vcs.git import CommittedRepo, GitError, GitObjectError, Repo


def _json_tokens(payload: dict[str, Any]) -> int:
    text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return count_tokens(text + "\n")


def _oid(oid: GitOid | None) -> dict[str, str] | None:
    return None if oid is None else {"object_format": oid.object_format, "hex": oid.digest.hex()}


def _envelope(command: str) -> dict[str, Any]:
    return {
        "schema_version": 1, "command": command, "status": "unknown", "engine": "indexed",
        "scope": None, "generation": None,
        "revision": {"requested": None, "resolved": None, "pinned": None},
        "boundary": None, "policy": None,
        "refs": {"input": None, "pinned": None, "current": None},
        "freshness": {"status": "unchecked"},
        "coverage": {"status": "unknown", "working_tree": "out_of_scope"},
        "results": [],
        "page": {"shown": 0, "total": None, "next_cursor": None,
                 "truncated": False, "reason": None},
        "omitted": {"count": None, "count_known": False}, "error": None,
    }


def _failure(payload: dict[str, Any], code: str, message: str, *, status: str | None = None) -> dict[str, Any]:
    recovery = "Correct the arguments and retry."
    if code in {"not_built", "parse_mismatch", "match_mismatch", "schema_mismatch", "rebuild_required"}:
        recovery = "Run gita index for this scope; use --rebuild for an incompatible index."
    elif code == "generation_gone":
        recovery = "Restart the query against a retained generation."
    elif code in {"corrupt", "digest_collision", "verification_failed", "invariant_failure", "invalid_record", "invalid_object"}:
        recovery = "Preserve the index for diagnosis; do not overwrite it."
    elif code in {"not_found", "not_live", "ambiguous", "identity_outside_scope"}:
        recovery = "Select an exact full EID, revision, or scope; inspect historical matches."
    elif code == "budget_too_small":
        recovery = "Increase --budget."
    elif code == "verification_unavailable":
        recovery = "Index verification is unavailable in this configuration; check installation and permissions."
    elif code in {"busy", "resource_limit", "permission_denied", "io_error", "source_unavailable",
                  "invalid_source", "generation_in_use", "git_timeout", "git_command_failed"}:
        recovery = "Resolve the reported resource, permission, or retention condition and retry."
    payload["status"] = status or code
    payload["error"] = {
        "code": code, "message": message, "retryable": code in {"busy", "git_timeout"},
        "recovery": recovery,
    }
    return payload


def compact_occurrence(occurrence: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip redundant cryptographic fields from an occurrence while keeping verification keys."""
    if occurrence is None or not isinstance(occurrence, dict) or "id" not in occurrence:
        return occurrence
    compact: dict[str, Any] = {
        "id": occurrence["id"],
        "generation": occurrence["generation"],
        "commit": occurrence["commit"],
        "path": occurrence["path"],
        "names": occurrence["names"],
        "span": occurrence["span"],
    }
    if occurrence["path"] is None and "path_bytes_b64" in occurrence:
        compact["path_bytes_b64"] = occurrence["path_bytes_b64"]
    return compact


def _compact_item(item: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(item, dict):
        return item
    # Bare occurrence item (from `entities`)
    if "definition_id" in item and "span" in item and "eid" not in item:
        return compact_occurrence(item) or item
    out = dict(item)
    for key in ("source", "destination", "occurrence", "last_known_occurrence"):
        if key in out and isinstance(out[key], dict) and "span" in out[key]:
            out[key] = compact_occurrence(out[key])
    decision = out.get("decision")
    if isinstance(decision, dict):
        out["decision"] = {
            "status": decision["status"],
            "method": decision["method"],
            "reason": decision["reason"],
        }
    elif "decision" in out and decision is None:
        out.pop("decision", None)
    if out.get("candidates"):
        out["candidates"] = [
            {
                "id": cand["id"],
                "direction": cand["direction"],
                "accepted": cand["accepted"],
                "status": cand["status"],
                "method": cand["method"],
                "reason": cand["reason"],
                "similarity": cand["similarity"],
                "eid": cand["eid"],
                "occurrence": compact_occurrence(cand["occurrence"]),
            }
            for cand in out["candidates"]
        ]
    return out


def compact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a token-efficient view of an indexed envelope without losing actionable facts."""
    coverage = payload.get("coverage") or {}
    compact_cov: dict[str, Any] = {
        "status": coverage.get("status", "unknown"),
        "gaps": coverage.get("gaps", 0),
    }
    if coverage.get("boundary"):
        compact_cov["boundary"] = coverage["boundary"]
    if coverage.get("excluded"):
        compact_cov["excluded"] = coverage["excluded"]
    if coverage.get("working_tree") and (
        payload["command"] in ("impact", "context") or coverage.get("working_tree") != "out_of_scope"
    ):
        compact_cov["working_tree"] = coverage["working_tree"]

    out: dict[str, Any] = {
        "command": payload["command"],
        "status": payload["status"],
        "engine": payload["engine"],
        "scope": payload["scope"],
        "generation": payload["generation"],
        "coverage": compact_cov,
        "results": [_compact_item(item) for item in payload.get("results", ())],
        "page": payload["page"],
        "omitted": payload["omitted"],
        "error": payload["error"],
    }
    for extra in ("range", "target", "analysis", "changed_entities", "changed_history", "file_diagnostic"):
        if payload.get(extra) is not None:
            out[extra] = payload[extra]
    freshness = payload.get("freshness")
    if isinstance(freshness, dict):
        status = freshness.get("status")
        if status == "behind" or (payload["command"] == "index" and (status not in (None, "unchecked") or "hooks" in freshness)):
            out["freshness"] = freshness
    return out


def _provenance(payload: dict[str, Any], record: dict[str, Any], context) -> None:
    payload.update(
        scope={"name": record["scope"], "id": record["scope_id"], "first_parent": True},
        generation=record["id"],
        boundary={"kind": context.boundary, "anchor": _oid(context.anchor),
                  "parents": [_oid(parent) for parent in context.parents]},
        policy={"parse_fingerprint": context.parse_fingerprint.hex(),
                "match_fingerprint": context.match_fingerprint.hex(), "context": context.id},
    )
    payload["revision"]["pinned"] = _oid(record["tip"])
    payload["refs"]["pinned"] = _oid(record["tip"])


def _metadata(payload: dict[str, Any], session: query.IndexSession, repository: CommittedRepo,
              at: Any = None, input_ref: str | None = None) -> GitOid:
    with session._reading():
        record = session._store.generation(session.generation)
        _provenance(payload, record, session.context)
        selected, sequence = session._at(at)
        payload["revision"].update(requested=None if at is None else _oid(selected), resolved=_oid(selected))
        payload["coverage"] = session._coverage(sequence)
    check_ref = input_ref or "HEAD"
    current, freshness = hooks.compute_freshness(repository, session.tip, ref=check_ref)
    if input_ref is not None or current is not None:
        payload["refs"]["input"] = check_ref
    if current is not None:
        payload["refs"]["current"] = _oid(current)
    payload["freshness"] = freshness
    return selected


def _project(payload: dict[str, Any], provenance: bool) -> dict[str, Any]:
    return payload if provenance else compact_payload(payload)


def _budget_error(command: str, provenance: bool) -> dict[str, Any]:
    return _project(_failure(_envelope(command), "budget_too_small", "Budget cannot hold a complete answer."), provenance)


def _finalize(payload: dict[str, Any], budget: int, provenance: bool) -> dict[str, Any]:
    projected = _project(payload, provenance)
    if _json_tokens(projected) > budget:
        return _budget_error(payload["command"], provenance)
    return projected


def _finalize_entity(payload: dict[str, Any], budget: int, provenance: bool) -> dict[str, Any]:
    """Fit an entity response into budget, gracefully truncating oversized source bodies."""
    projected = _project(payload, provenance)
    if _json_tokens(projected) <= budget:
        return projected
    results = payload.get("results") or []
    if len(results) == 1 and isinstance(results[0], dict):
        source = results[0].get("source")
        if isinstance(source, dict) and isinstance(source.get("content"), str):
            lines = source["content"].splitlines(keepends=True)
            total_lines = len(lines)
            source["truncated"] = True
            source["total_lines"] = total_lines
            # Binary-search largest whole-line prefix that fits within budget.
            lo, hi = 0, total_lines
            best = -1
            while lo <= hi:
                mid = (lo + hi) // 2
                source["content"] = "".join(lines[:mid])
                source["shown_lines"] = mid
                if _json_tokens(_project(payload, provenance)) <= budget:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best >= 0:
                source["content"] = "".join(lines[:best])
                source["shown_lines"] = best
                return _project(payload, provenance)
    return _budget_error(payload["command"], provenance)


def _event_patch(session: query.IndexSession, event: dict[str, Any]) -> dict[str, Any]:
    source, destination = event["source"], event["destination"]
    if ((source is None and "added" not in event["flags"])
            or (destination is None and "removed" not in event["flags"])):
        return {"patch_status": "not_applicable"}
    before = b"" if source is None else session.source(source)
    after = b"" if destination is None else session.source(destination)
    if before == after:
        return {"patch_status": "unchanged"}
    try:
        old_lines = before.decode("utf-8", errors="strict").splitlines(keepends=True)
        new_lines = after.decode("utf-8", errors="strict").splitlines(keepends=True)
    except UnicodeDecodeError:
        return {"patch_status": "unavailable:non_utf8_source"}

    def label(occurrence, side):
        if occurrence is None:
            return "/dev/null"
        path = occurrence["path"] or "base64:" + occurrence["path_bytes_b64"]
        return f"{side}/{path}::{'::'.join(occurrence['names'])}"

    lines = difflib.unified_diff(old_lines, new_lines, fromfile=label(source, "a"),
                                 tofile=label(destination, "b"))
    patch = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                    for line in lines)
    patch = _absolute(patch, 0 if source is None else source["span"]["start_line"] - 1,
                      0 if destination is None else destination["span"]["start_line"] - 1)
    return {"patch_status": "included", "patch": patch}


def _apply_patches(payload: dict[str, Any], session: query.IndexSession, budget: int, provenance: bool) -> dict[str, Any]:
    for position, event in enumerate(payload["results"]):
        if "patch_status" not in event:
            continue
        try:
            details = _event_patch(session, event)
        except QueryError as error:
            if error.code != "source_unavailable":
                raise
            details = {"patch_status": f"unavailable:{error.code}"}
        payload["results"][position] = {**event, **details}
        if _json_tokens(_project(payload, provenance)) > budget:
            payload["results"][position] = event
    return payload


def _page_payload(base: dict[str, Any], page: dict[str, Any], command: str, reason: str) -> dict[str, Any]:
    payload = {**base, **page}
    payload["page"] = {**page["page"], "truncated": page["omitted"]["count"] not in (None, 0),
                       "reason": reason if page["omitted"]["count"] not in (None, 0) else None}
    if page["status"] in ("not_found", "ambiguous"):
        code = page["status"]
        if code == "not_found":
            diag = page.get("file_diagnostic")
            if isinstance(diag, dict) and diag.get("path"):
                diag_status = diag.get("status") or "unparsed"
                msg = (
                    f"{diag['path']} is unparsed in index ({diag_status}); "
                    "inspect this file directly instead of retrying index lookups."
                )
            else:
                msg = "No matching identity."
        else:
            msg = "More than one identity matches."
        _failure(payload, code, msg)
    elif command == "id" and page["status"] == "unique" and any(
        result["lifecycle"] in ("absent", "removed") for result in page["results"]
    ):
        _failure(payload, "not_live", "The identity is not live at this revision.", status=page["status"])
    return payload


def _fit_page(base: dict[str, Any], fetch, *, limit: int, budget: int, provenance: bool,
              session: query.IndexSession | None = None, brief: bool = False) -> dict[str, Any]:
    patches = session is not None and base["command"] == "history" and not brief

    def payload_for(size: int, reason: str) -> dict[str, Any]:
        payload = _page_payload(base, fetch(size), base["command"], reason)
        if patches:
            payload["results"] = [
                {**result, "patch_status": "omitted_budget"} if "flags" in result else result
                for result in payload["results"]
            ]
        return payload

    def finish(payload: dict[str, Any]) -> dict[str, Any]:
        if patches:
            assert session is not None
            _apply_patches(payload, session, budget, provenance)
        return _finalize(payload, budget, provenance)

    if _json_tokens(_project(base, provenance)) > budget:
        return _budget_error(base["command"], provenance)
    payload = payload_for(limit, "limit")
    if _json_tokens(_project(payload, provenance)) <= budget:
        return finish(payload)
    lower, upper = 1, min(limit - 1, len(payload["results"]) - 1)
    best = None
    while lower <= upper:
        mid = (lower + upper) // 2
        candidate = payload_for(mid, "budget")
        if _json_tokens(_project(candidate, provenance)) <= budget:
            best, lower = candidate, mid + 1
        else:
            upper = mid - 1
    if best is None:
        return _budget_error(base["command"], provenance)
    return finish(best)


def _decode_cursor(cursor: str | None, scope: str, allowed_actions: tuple[str, ...],
                   generation: str | None) -> dict[str, Any] | None:
    if cursor is None:
        return None
    try:
        if type(cursor) is not str or not 0 < len(cursor) <= 4096:
            raise ValueError("Invalid cursor length")
        fields = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        if (type(fields) is not dict or set(fields) != {
            "version", "scope", "generation", "context", "action", "filter", "at", "order", "last",
        } or fields["version"] != 1 or query.IndexSession._encode_cursor(fields) != cursor):
            raise ValueError("Invalid cursor fields")
        if fields["scope"] != scope or fields["action"] not in allowed_actions:
            raise ValueError("Cursor scope or action mismatch")
        if generation is not None and fields["generation"] != generation:
            raise ValueError("Cursor generation mismatch")
        if fields["action"] == "events_in":
            if type(fields["at"]) is not list or len(fields["at"]) != 2:
                raise ValueError("Invalid range endpoints")
            for endpoint in fields["at"]:
                query._json_oid(endpoint)
        else:
            query._json_oid(fields["at"])
        return fields
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError, QueryError) as error:
        raise QueryError("invalid_cursor", "Malformed or mismatched continuation cursor") from error


def _run_indexed(command: str, budget: int, provenance: bool, fn) -> dict[str, Any]:
    payload = _envelope(command)
    try:
        if type(budget) is not int or budget < 0:
            raise QueryError("invalid_budget", "Budget must be a nonnegative integer")
        if _json_tokens(_budget_error(command, provenance)) > budget:
            return _budget_error(command, provenance)
        return fn(payload)
    except (builder.BuildError, builder.EvidenceWorkerError, hooks.HookError, QueryError, IndexStoreError, IndexContractError, GitObjectError) as error:
        _failure(payload, error.code, str(error))
    except sqlite3.Error as error:
        classified = storage._storage_error(error, None)
        _failure(payload, classified.code, str(classified))
    except (OSError, GitError) as error:
        _failure(payload, "permission_denied" if isinstance(error, PermissionError) else "io_error", str(error))
    payload["results"] = []
    payload["page"] = {"shown": 0, "total": None, "next_cursor": None, "truncated": False, "reason": None}
    payload["omitted"] = {"count": None, "count_known": False}
    return _project(payload, provenance)


def index(
    repo_path: str, *, action: str = "status", scope: str | None = None,
    ref: str | None = None, since: str | None = None, rebuild: bool = False,
    workers: int | None = None, parse_timeout: float | None = None,
    strict_parse: bool = False, checkpoint_every: int | None = 100,
    generation: str | None = None, source_check: bool = False,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Inspect index status, manage auto-index hooks, or build/verify/collect a generation."""
    if action not in {"status", "build", "verify", "gc", "install_hook", "uninstall_hook"}:
        raise ValueError("action must be status, build, verify, gc, install_hook or uninstall_hook")

    def run(payload: dict[str, Any]) -> dict[str, Any]:
        selected_scope = scope or "default"
        diagnostic = action in {"status", "verify", "gc", "install_hook", "uninstall_hook"}
        if diagnostic and (workers is not None or parse_timeout is not None or strict_parse):
            raise QueryError("invalid_options", "workers, parse_timeout and strict_parse are build-only")
        if diagnostic and (ref is not None or since is not None or rebuild):
            raise QueryError("invalid_options", "ref, since and rebuild are build-only")
        if source_check and action != "verify":
            raise QueryError("invalid_options", "source_check requires action='verify'")
        if action == "gc" and generation is None:
            raise QueryError("invalid_options", "gc requires generation")
        if generation is not None and action not in {"gc", "verify"}:
            raise QueryError("invalid_options", "generation requires gc or verify")

        options: dict[str, Any] = {
            "strict_parse": strict_parse,
            "checkpoint_every": None if checkpoint_every == 0 else checkpoint_every,
        }
        if workers is not None:
            options["workers"] = workers
        if parse_timeout is not None:
            options["parse_timeout_seconds"] = parse_timeout
        limits = builder.BuildLimits(**options)

        repo = Repo(repo_path)
        with CommittedRepo(repo.root) as repository:
            if action == "install_hook":
                result = hooks.install_hooks(repo, scope=selected_scope)
                payload["status"] = "installed"
                payload["results"] = [result.to_dict()]
            elif action == "uninstall_hook":
                result = hooks.uninstall_hooks(repo)
                payload["status"] = "uninstalled"
                payload["results"] = [result.to_dict()]
            elif action == "gc":
                assert generation is not None
                with IndexStore.open(IndexStore.locate(repo), read_only=False) as store:
                    with store.transaction():
                        record = store.generation(generation)
                        if record["scope"] != selected_scope:
                            raise QueryError("outside_scope", "Generation belongs to a different scope")
                        _provenance(payload, record, store._context(record["context_id"]))
                        store.collect_generation(generation)
                payload["status"] = "collected"
                payload["results"] = [{"collected": generation}]
            elif action == "status":
                try:
                    with query.open_index(repository, selected_scope, generation) as session:
                        _metadata(payload, session, repository, input_ref="HEAD")
                        payload["status"] = "partial" if payload["coverage"]["status"] == "partial" else "ready"
                except QueryError as error:
                    if error.code != "not_built":
                        raise
                    payload["status"] = "not_built"
                payload["freshness"]["hooks"] = hooks.hook_status(repo)
            elif action == "verify":
                report, record, context, coverage = verify.verify_generation(
                    repository, selected_scope, generation, source_check=source_check,
                )
                if context is not None:
                    _provenance(payload, record, context)
                else:
                    payload.update(
                        scope={"name": record["scope"], "id": record["scope_id"], "first_parent": True},
                        generation=record["id"],
                    )
                    payload["revision"]["pinned"] = _oid(record["tip"])
                    payload["refs"]["pinned"] = _oid(record["tip"])
                payload["revision"]["resolved"] = _oid(record["tip"])
                payload["coverage"] = coverage
                payload["refs"]["input"] = "HEAD"
                current, freshness = hooks.compute_freshness(repository, record["tip"], ref="HEAD")
                if current is not None:
                    payload["refs"]["current"] = _oid(current)
                payload["freshness"] = freshness
                payload["results"] = [report.to_dict()]
                if report.ok:
                    payload["status"] = "verified"
                else:
                    _failure(
                        payload,
                        report.error_code or "verification_failed",
                        verify.format_failure_message(report),
                        status=report.status,
                    )
            else:
                target_ref = ref or "HEAD"
                try:
                    pinned = repository.resolve(target_ref)
                except GitObjectError as error:
                    if error.code in ("git_command_failed", "invalid_revision", "object_missing"):
                        raise QueryError("invalid_revision", "ref must resolve to an available commit") from error
                    raise
                since_hex = None
                if since is not None:
                    try:
                        since_hex = repository.resolve(since).digest.hex()
                    except GitObjectError as error:
                        raise QueryError("boundary_unavailable", "Cannot resolve the explicit committed boundary") from error
                path = IndexStore.locate(repo)
                try:
                    from .index import evidence as _evidence

                    _evidence.ensure_grammars()
                except Exception:
                    pass
                store = IndexStore.open_for_build(path, rebuild=rebuild)
                with store:
                    result = builder.build(repository, store, scope=selected_scope, ref=pinned.digest.hex(),
                                           since=since_hex, rebuild=rebuild, limits=limits)
                with query.open_index(repository, selected_scope, result.generation) as session:
                    _metadata(payload, session, repository, input_ref=target_ref)
                payload["revision"]["requested"] = _oid(pinned)
                payload["status"] = result.status
                summary: dict[str, Any] = {"commits": result.commits, "parsed_files": result.parsed_files,
                                           "cached_files": result.cached_files}
                if result.timeouts:
                    summary["timeouts"] = result.timeouts
                if result.checkpoints:
                    summary["checkpoints"] = result.checkpoints
                payload["results"] = [summary]
        count = len(payload["results"])
        payload["page"].update(shown=count, total=count)
        payload["omitted"].update(count=0, count_known=True)
        return _finalize(payload, budget, provenance)

    return _run_indexed("index", budget, provenance, run)


def resolve_id(
    repo_path: str, entity: str, *, scope: str | None = None, generation: str | None = None,
    at: str | None = None, historical: bool = False, limit: int = 20,
    cursor: str | None = None, budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Resolve a name, locator, or EID prefix against a pinned generation."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        query.IndexSession._limit(limit)
        if not entity:
            raise QueryError("invalid_query", "An entity token is required")
        selected_scope = scope or "default"
        fields = _decode_cursor(cursor, selected_scope, ("resolve",), generation)
        pinned_gen = generation if fields is None else fields["generation"]
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            target_at: Any = at
            if fields is not None:
                if target_at is None:
                    target_at = query._json_oid(fields["at"])
                elif _oid(repository.resolve(target_at)) != fields["at"]:
                    raise QueryError("invalid_cursor", "Cursor revision differs from at")
            with query.open_index(repository, selected_scope, pinned_gen) as session:
                selected = _metadata(payload, session, repository, target_at)
                return _fit_page(
                    payload,
                    lambda size: session.resolve(entity, at=selected, historical=historical,
                                                 cursor=cursor, limit=size),
                    limit=limit, budget=budget, provenance=provenance,
                )

    return _run_indexed("id", budget, provenance, run)


def entity(
    repo_path: str, token: str, *, scope: str | None = None, generation: str | None = None,
    at: str | None = None, historical: bool = False, include_source: bool = True,
    limit: int = 20, budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """One-shot lookup returning identity, lifecycle state, occurrence, and exact source."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        query.IndexSession._limit(limit)
        if not token:
            raise QueryError("invalid_query", "An entity name, EID, or occ1_ identifier is required")
        selected_scope = scope or "default"
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, selected_scope, generation) as session:
                selected = _metadata(payload, session, repository, at)
                page = session.entity(token, at=selected, historical=historical,
                                      include_source=include_source, limit=limit)
                final = _page_payload(payload, page, "entity", "limit")
                return _finalize_entity(final, budget, provenance)

    return _run_indexed("entity", budget, provenance, run)


def entities_batch(
    repo_path: str, tokens: Sequence[str], *, scope: str | None = None,
    generation: str | None = None, at: str | None = None,
    historical: bool = False, include_source: bool = True,
    limit: int = 20, budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> list[dict[str, Any]]:
    """Resolve and inspect multiple entities reusing one CommittedRepo + IndexSession."""
    cleaned = [t for t in tokens if isinstance(t, str) and t.strip()]
    if not cleaned:
        return []
    query.IndexSession._limit(limit)
    selected_scope = scope or "default"
    out: list[dict[str, Any]] = []
    with CommittedRepo(repo_path, fast_objects=True) as repository:
        with query.open_index(repository, selected_scope, generation) as session:
            # Resolve `at` once across the whole batch.
            first_payload = _envelope("entity")
            selected = _metadata(first_payload, session, repository, at)
            per_budget = max(800, budget // max(1, len(cleaned)))
            for tok in cleaned:
                def run(payload: dict[str, Any], _tok: str = tok) -> dict[str, Any]:
                    _metadata(payload, session, repository, selected)
                    page = session.entity(
                        _tok, at=selected, historical=historical,
                        include_source=include_source, limit=limit,
                    )
                    final = _page_payload(payload, page, "entity", "limit")
                    return _finalize_entity(final, per_budget, provenance)
                out.append(_run_indexed("entity", per_budget, provenance, run))
    return out


def state(
    repo_path: str, eid: str, *, at: str | None = None, scope: str = "default",
    generation: str | None = None, budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """State of a full EID at a committed revision: present, removed, absent or unknown."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, scope, generation) as session:
                selected = _metadata(payload, session, repository, at)
                result = session.state_at(eid, selected)
                payload.update(status="ok", results=[result])
                payload["page"].update(shown=1, total=1)
                payload["omitted"].update(count=0, count_known=True)
                return _finalize(payload, budget, provenance)

    return _run_indexed("state", budget, provenance, run)


def entities(
    repo_path: str, path: str, *, at: str | None = None, scope: str = "default",
    generation: str | None = None, limit: int = 20, cursor: str | None = None,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Page exact occurrences in a repository-relative file at a pinned revision."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        query.IndexSession._limit(limit)
        fields = _decode_cursor(cursor, scope, ("entities_in",), generation)
        pinned_gen = generation if fields is None else fields["generation"]
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            target_at: Any = at
            if fields is not None:
                if target_at is None:
                    target_at = query._json_oid(fields["at"])
                elif _oid(repository.resolve(target_at)) != fields["at"]:
                    raise QueryError("invalid_cursor", "Cursor revision differs from at")
            with query.open_index(repository, scope, pinned_gen) as session:
                selected = _metadata(payload, session, repository, target_at)
                return _fit_page(
                    payload,
                    lambda size: session.entities_in(path.encode("utf-8"), selected, limit=size, cursor=cursor),
                    limit=limit, budget=budget, provenance=provenance,
                )

    return _run_indexed("entities", budget, provenance, run)


def catalog(
    repo_path: str, *, at: str | None = None, scope: str = "default",
    generation: str | None = None, include_entities_up_to: int = 500,
) -> dict[str, Any]:
    """Return SQL-backed file summaries (and inline entities for small repos) at a revision."""
    try:
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, scope, generation) as session:
                selected = repository.resolve(at) if isinstance(at, str) else (session.tip if at is None else at)
                result = session.catalog(selected, include_entities_up_to=include_entities_up_to)
                return {
                    "status": "ok",
                    "scope": session.scope,
                    "generation": session.generation,
                    "error": None,
                    **result,
                }
    except (QueryError, IndexStoreError, IndexContractError, GitObjectError) as error:
        return {"status": error.code, "error": {"code": error.code, "message": str(error)}}
    except sqlite3.Error as error:
        classified = storage._storage_error(error, None)
        return {"status": classified.code, "error": {"code": classified.code, "message": str(classified)}}
    except (OSError, GitError) as error:
        code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
        return {"status": code, "error": {"code": code, "message": str(error)}}


def file_entities(
    repo_path: str, path: str, *, at: str | None = None, scope: str = "default",
    generation: str | None = None, limit: int = 1000,
) -> dict[str, Any]:
    """Return named entities in one repository-relative file at a pinned revision."""
    try:
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, scope, generation) as session:
                selected = repository.resolve(at) if isinstance(at, str) else (session.tip if at is None else at)
                result = session.file_entities(path.encode("utf-8"), selected, limit=limit)
                return {
                    "status": "ok",
                    "scope": session.scope,
                    "generation": session.generation,
                    "error": None,
                    **result,
                }
    except (QueryError, IndexStoreError, IndexContractError, GitObjectError) as error:
        return {"status": error.code, "error": {"code": error.code, "message": str(error)}}
    except sqlite3.Error as error:
        classified = storage._storage_error(error, None)
        return {"status": classified.code, "error": {"code": classified.code, "message": str(classified)}}
    except (OSError, GitError) as error:
        code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
        return {"status": code, "error": {"code": code, "message": str(error)}}


def search_entities(
    repo_path: str, query_text: str, *, at: str | None = None, scope: str = "default",
    generation: str | None = None, limit: int = 100,
) -> dict[str, Any]:
    """Search named entities across active indexed files at a pinned revision via SQL."""
    try:
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, scope, generation) as session:
                selected = repository.resolve(at) if isinstance(at, str) else (session.tip if at is None else at)
                result = session.search_entities(query_text, selected, limit=limit)
                return {
                    "status": "ok",
                    "scope": session.scope,
                    "generation": session.generation,
                    "error": None,
                    **result,
                }
    except (QueryError, IndexStoreError, IndexContractError, GitObjectError) as error:
        return {"status": error.code, "error": {"code": error.code, "message": str(error)}}
    except sqlite3.Error as error:
        classified = storage._storage_error(error, None)
        return {"status": classified.code, "error": {"code": classified.code, "message": str(classified)}}
    except (OSError, GitError) as error:
        code = "permission_denied" if isinstance(error, PermissionError) else "io_error"
        return {"status": code, "error": {"code": code, "message": str(error)}}


def source(
    repo_path: str, occurrence: dict[str, Any] | str, *, at: str | None = None,
    scope: str = "default", generation: str | None = None,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Retrieve exact committed source bytes from an occurrence dict or short ``occ1_`` ID."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        pinned_gen = generation
        target_at: Any = at
        if isinstance(occurrence, dict):
            target_at = query._json_oid(occurrence.get("commit"))
            occ_gen = occurrence.get("generation")
            if pinned_gen is not None and pinned_gen != occ_gen:
                raise QueryError("invalid_source", "Generation differs from the occurrence")
            pinned_gen = occ_gen
        elif not isinstance(occurrence, str):
            raise QueryError("invalid_source", "Expected an occurrence dict or occ1_ identifier")

        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, scope, pinned_gen) as session:
                selected = _metadata(payload, session, repository, target_at)
                if isinstance(occurrence, str):
                    resolved_occ, _ = session.resolve_occurrence(occurrence, at=selected)
                    raw = session.source(resolved_occ)
                    returned_occ = resolved_occ
                else:
                    raw = session.source(occurrence)
                    returned_occ = occurrence
                try:
                    content, encoding = raw.decode("utf-8", errors="strict"), "utf-8"
                except UnicodeDecodeError:
                    content, encoding = base64.b64encode(raw).decode("ascii"), "base64"
                payload.update(
                    status="ok",
                    results=[{"occurrence": returned_occ, "content": content,
                              "encoding": encoding, "byte_length": len(raw)}],
                )
                payload["page"].update(shown=1, total=1)
                payload["omitted"].update(count=0, count_known=True)
                return _finalize(payload, budget, provenance)

    return _run_indexed("source", budget, provenance, run)


def history(
    repo_path: str, *, entity: str | None = None, base: str | None = None,
    head: str | None = None, indexed: bool = True, scope: str | None = None,
    generation: str | None = None, at: str | None = None, order: str | None = None,
    limit: int = 20, cursor: str | None = None, brief: bool = False,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Trace one entity, or transitions across two explicit commits (indexed or derived)."""
    if not entity and (base is None or head is None):
        raise ValueError("Select an entity or both base and head")
    if not indexed:
        from .history import entity_history as derived_entity_history, series as derived_series

        repo = Repo(repo_path)
        until = head or "HEAD"
        if base and not repo.resolve(base):
            raise GitError(f"unknown revision '{base}' in {repo_path}")
        if not repo.resolve(until):
            raise GitError(f"unknown revision '{until}' in {repo_path}")
        if entity:
            events = derived_entity_history(repo, entity, since=base, until=until, limit=limit)
            if not events:
                return {"entity": entity, "events": [], "error": "no history"}
            spent = 0
            payload_events = []
            for event in events:
                entry: dict[str, Any] = {
                    "sha": event.sha, "subject": event.subject,
                    "date": event.date, "kind": event.kind.value,
                }
                if not brief:
                    patch = entity_diff(repo, f"{event.sha}^", event.sha, event.entity_id)
                    cost = count_tokens(patch)
                    if patch and spent + cost <= budget:
                        entry["patch"] = patch
                        spent += cost
                payload_events.append(entry)
            return {"entity": entity, "events": payload_events}
        summaries = derived_series(repo, since=base, until=until, limit=limit)
        return {
            "commits": [
                {"sha": s.sha, "subject": s.subject, "date": s.date,
                 "changes": [c.entity.id for c in s.material()]}
                for s in summaries
            ],
        }

    def run(payload: dict[str, Any]) -> dict[str, Any]:
        query.IndexSession._limit(limit)
        selected_scope = scope or "default"
        if not entity:
            if at is not None or order not in (None, "oldest"):
                raise QueryError("invalid_options", "Range history uses chronological order and rejects at")
            fields = _decode_cursor(cursor, selected_scope, ("events_in",), generation)
            pinned_gen = generation if fields is None else fields["generation"]
            with CommittedRepo(repo_path, fast_objects=True) as repository:
                try:
                    assert base is not None and head is not None
                    base_oid = repository.resolve(base)
                    head_oid = repository.resolve(head)
                except GitObjectError as error:
                    raise QueryError("invalid_cursor" if fields else "invalid_revision",
                                     "Range endpoints must resolve to commits") from error
                endpoints = [_oid(base_oid), _oid(head_oid)]
                if fields is not None and fields["at"] != endpoints:
                    raise QueryError("invalid_cursor", "Range differs from the cursor; use the returned pinned range")
                with query.open_index(repository, selected_scope, pinned_gen) as session:
                    _metadata(payload, session, repository, head_oid)
                    payload["range"] = {"base": endpoints[0], "head": endpoints[1]}
                    return _fit_page(
                        payload,
                        lambda size: session.events_in(base_oid, head_oid, limit=size, cursor=cursor),
                        limit=limit, budget=budget, provenance=provenance, session=session, brief=brief,
                    )
        if base is not None or head is not None:
            raise QueryError("invalid_options", "Indexed entity history rejects base/head; use at")
        fields = _decode_cursor(cursor, selected_scope, ("resolve", "history"), generation)
        pinned_gen = generation if fields is None else fields["generation"]
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            target_at: Any = at
            if fields is not None:
                if target_at is None:
                    target_at = query._json_oid(fields["at"])
                elif _oid(repository.resolve(target_at)) != fields["at"]:
                    raise QueryError("invalid_cursor", "Cursor revision differs from at")
            with query.open_index(repository, selected_scope, pinned_gen) as session:
                selected = _metadata(payload, session, repository, target_at)
                resolving = fields is not None and fields["action"] == "resolve"
                candidates = session.resolve(entity, at=selected, limit=limit,
                                             cursor=cursor if resolving else None)
                if candidates["status"] != "unique":
                    if fields is not None and not resolving:
                        raise QueryError("invalid_cursor", "Cursor identity no longer resolves in this query")
                    return _fit_page(
                        payload,
                        lambda size: session.resolve(entity, at=selected, limit=size,
                                                     cursor=cursor if resolving else None),
                        limit=limit, budget=budget, provenance=provenance, session=session, brief=brief,
                    )
                if resolving:
                    raise QueryError("invalid_cursor", "A resolution cursor cannot page event history")
                eid = candidates["results"][0]["eid"]
                return _fit_page(
                    payload,
                    lambda size: session.history(eid, at=selected, order=order or "newest",
                                                 limit=size, cursor=cursor),
                    limit=limit, budget=budget, provenance=provenance, session=session, brief=brief,
                )

    return _run_indexed("history", budget, provenance, run)


def related(
    repo_path: str, entity: str, *, scope: str | None = None,
    generation: str | None = None, at: str | None = None,
    limit: int = coupling.DEFAULT_RELATED_LIMIT,
    min_co_changes: int = 1,
    min_confidence: float = 0.0,
    max_commit_entities: int = coupling.DEFAULT_MAX_COMMIT_ENTITIES,
    include_removed: bool = False,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Top historically co-changed entities and tests for one resolved entity."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        if not entity:
            raise QueryError("invalid_query", "An entity name, locator, or EID prefix is required")
        coupling._validate_thresholds(
            limit=limit, min_co_changes=min_co_changes,
            min_confidence=min_confidence, max_commit_entities=max_commit_entities,
        )
        selected_scope = scope or "default"
        with CommittedRepo(repo_path, fast_objects=True) as repository:
            with query.open_index(repository, selected_scope, generation) as session:
                selected = _metadata(payload, session, repository, at)
                candidates = session.resolve(entity, at=selected, limit=limit)
                if candidates["status"] != "unique":
                    return _fit_page(
                        payload,
                        lambda size: session.resolve(entity, at=selected, limit=size),
                        limit=limit, budget=budget, provenance=provenance,
                    )
                target_eid = candidates["results"][0]["eid"]
                full = coupling.related_entities(
                    session, target_eid, at=selected, limit=limit,
                    min_co_changes=min_co_changes, min_confidence=min_confidence,
                    max_commit_entities=max_commit_entities,
                    include_removed=include_removed,
                )
                payload["target"] = full["target"]
                payload["analysis"] = full["analysis"]
                all_items = full["results"]
                total = full["page"]["total"]

                def slice_page(size: int) -> dict[str, Any]:
                    shown = all_items[:size]
                    return {
                        "status": "ok",
                        "results": shown,
                        "page": {"shown": len(shown), "total": total, "next_cursor": None},
                        "omitted": {"count": max(0, total - len(shown)), "count_known": True},
                    }

                return _fit_page(
                    payload, slice_page, limit=limit, budget=budget, provenance=provenance,
                )

    return _run_indexed("related", budget, provenance, run)


def impact(
    repo_path: str, *, base: str = "HEAD", head: str | None = None,
    scope: str | None = None, generation: str | None = None,
    limit: int = coupling.DEFAULT_IMPACT_LIMIT,
    min_co_changes: int = coupling.DEFAULT_IMPACT_MIN_CO_CHANGES,
    min_confidence: float = coupling.DEFAULT_IMPACT_MIN_CONFIDENCE,
    max_commit_entities: int = coupling.DEFAULT_MAX_COMMIT_ENTITIES,
    relax_if_empty: bool = False,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Historically coupled live entities NOT yet modified in ``base..head`` or worktree."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        coupling._validate_thresholds(
            limit=limit, min_co_changes=min_co_changes,
            min_confidence=min_confidence, max_commit_entities=max_commit_entities,
        )
        selected_scope = scope or "default"
        repo = Repo(repo_path)
        with CommittedRepo(repo.root, fast_objects=True) as repository:
            base_rev, head_rev = base, head
            if head_rev is None and base_rev.count("...") == 1:
                left, right = base_rev.split("...")
                left = left or "HEAD"
                right = right or "HEAD"
                try:
                    repository.resolve(left)
                    repository.resolve(right)
                    base_rev = repo.merge_base(left, right)
                    head_rev = right
                except (GitObjectError, GitError) as error:
                    raise QueryError("invalid_revision", "Revisions must resolve to commits") from error
            with query.open_index(repository, selected_scope, generation) as session:
                try:
                    base_oid = repository.resolve(base_rev)
                    head_oid = None if head_rev is None else repository.resolve(head_rev)
                except GitObjectError as error:
                    raise QueryError("invalid_revision", "Revisions must resolve to commits") from error
                _metadata(payload, session, repository, head_oid if head_oid is not None else base_oid)
                payload["range"] = {
                    "base": _oid(base_oid),
                    "head": "working_tree" if head_oid is None else _oid(head_oid),
                }
                full = coupling.impact_analysis(
                    repo, repository, session,
                    base=base_rev, head=head_rev, limit=limit,
                    min_co_changes=min_co_changes, min_confidence=min_confidence,
                    max_commit_entities=max_commit_entities,
                    relax_if_empty=relax_if_empty,
                )
                payload["coverage"].update(full["coverage"])
                payload["changed_entities"] = full["changed_entities"]
                if full.get("changed_history"):
                    payload["changed_history"] = full["changed_history"]
                payload["analysis"] = full["analysis"]
                all_items = full["results"]
                total = full["page"]["total"]

                # In compact mode, trim changed_entities / changed_history preview lists before
                # failing with budget_too_small so the blast-radius results still fit cleanly.
                if not provenance:
                    ce = payload["changed_entities"]
                    ents = ce.get("entities") or []
                    ch = payload.get("changed_history") or []
                    for cap, hcap in ((12, 6), (5, 3), (0, 0)):
                        probe = {
                            **payload,
                            "status": "ok",
                            "results": all_items[:1] if all_items else [],
                            "page": {"shown": min(1, len(all_items)), "total": total, "next_cursor": None},
                            "omitted": {"count": max(0, total - min(1, len(all_items))), "count_known": True},
                        }
                        if _json_tokens(compact_payload(probe)) <= budget:
                            break
                        if len(ents) > cap:
                            payload["changed_entities"] = {
                                **ce,
                                "entities": ents[:cap],
                                "entities_truncated": True,
                            }
                        if len(ch) > hcap:
                            if hcap == 0:
                                payload.pop("changed_history", None)
                            else:
                                payload["changed_history"] = ch[:hcap]

                def slice_page(size: int) -> dict[str, Any]:
                    shown = all_items[:size]
                    return {
                        "status": "ok",
                        "results": shown,
                        "page": {"shown": len(shown), "total": total, "next_cursor": None},
                        "omitted": {"count": max(0, total - len(shown)), "count_known": True},
                    }

                return _fit_page(
                    payload, slice_page, limit=limit, budget=budget, provenance=provenance,
                )

    return _run_indexed("impact", budget, provenance, run)


def hotspots(
    repo_path: str, *, scope: str | None = None, generation: str | None = None,
    at: str | None = None, since: str | None = None,
    limit: int = context_pack.DEFAULT_HOTSPOTS_LIMIT,
    path_filter: str | None = None, category: str | None = None,
    include_removed: bool = False,
    max_commit_entities: int = coupling.DEFAULT_MAX_COMMIT_ENTITIES,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """Rank repository entities by churn, recency, signature instability, and oscillations."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        selected_scope = scope or "default"
        repo = Repo(repo_path)
        with CommittedRepo(repo.root, fast_objects=True) as repository:
            with query.open_index(repository, selected_scope, generation) as session:
                selected = _metadata(payload, session, repository, at)
                full = context_pack.hotspots(
                    session,
                    repo=repo,
                    at=selected,
                    since=since,
                    limit=limit,
                    path_filter=path_filter,
                    category=category,
                    include_removed=include_removed,
                    max_commit_entities=max_commit_entities,
                )
                payload["analysis"] = full["analysis"]
                all_items = full["results"]
                total = full["page"]["total"]

                def slice_page(size: int) -> dict[str, Any]:
                    shown = all_items[:size]
                    return {
                        "status": "ok",
                        "results": shown,
                        "page": {"shown": len(shown), "total": total, "next_cursor": None},
                        "omitted": {"count": max(0, total - len(shown)), "count_known": True},
                    }

                return _fit_page(
                    payload, slice_page, limit=limit, budget=budget, provenance=provenance,
                )

    return _run_indexed("hotspots", budget, provenance, run)


def context(
    repo_path: str, entity: str, *, scope: str | None = None,
    generation: str | None = None, at: str | None = None,
    history_limit: int = context_pack.DEFAULT_CONTEXT_HISTORY_LIMIT,
    related_limit: int = context_pack.DEFAULT_CONTEXT_RELATED_LIMIT,
    include_source: bool = True,
    include_patches: bool = True,
    include_worktree: bool = True,
    max_source_lines: int = context_pack.DEFAULT_MAX_SOURCE_LINES,
    max_patch_lines: int = context_pack.DEFAULT_MAX_PATCH_LINES,
    max_commit_entities: int = coupling.DEFAULT_MAX_COMMIT_ENTITIES,
    budget: int = context_pack.DEFAULT_CONTEXT_BUDGET,
    provenance: bool = False,
) -> dict[str, Any]:
    """One-shot pre-edit briefing for a single entity (source, worktree, history, churn, coupling)."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        if not entity:
            raise QueryError("invalid_query", "An entity name, locator, EID prefix, or occ1_ ID is required")
        selected_scope = scope or "default"
        repo = Repo(repo_path)
        with CommittedRepo(repo.root, fast_objects=True) as repository:
            with query.open_index(repository, selected_scope, generation) as session:
                selected = _metadata(payload, session, repository, at)
                # Leave room for envelope overhead when fitting inner pack to budget.
                inner_budget = max(200, budget - 220) if budget >= 420 else budget
                full = context_pack.entity_context(
                    repo,
                    repository,
                    session,
                    entity,
                    at=None if at is None else selected,
                    history_limit=history_limit,
                    related_limit=related_limit,
                    include_source=include_source,
                    include_patches=include_patches,
                    include_worktree=include_worktree,
                    max_source_lines=max_source_lines,
                    max_patch_lines=max_patch_lines,
                    max_commit_entities=max_commit_entities,
                    budget=inner_budget,
                )
                if full["status"] != "unique":
                    # Honest ambiguity / not_found refusal from resolve()
                    extra = {"file_diagnostic": full["file_diagnostic"]} if "file_diagnostic" in full else {}
                    return _fit_page(
                        payload,
                        lambda size: {
                            "status": full["status"],
                            "results": full["results"][:size],
                            "page": {
                                "shown": min(size, len(full["results"])),
                                "total": full["page"]["total"],
                                "next_cursor": None,
                            },
                            "omitted": {
                                "count": max(0, full["page"]["total"] - min(size, len(full["results"]))),
                                "count_known": True,
                            },
                            **extra,
                        },
                        limit=max(1, len(full["results"])),
                        budget=budget,
                        provenance=provenance,
                    )
                if "working_tree" in full:
                    payload["coverage"]["working_tree"] = full["working_tree"]
                payload["status"] = "ok"
                payload["results"] = full["results"]
                payload["page"] = full["page"]
                payload["omitted"] = full["omitted"]
                return payload if provenance else compact_payload(payload)

    return _run_indexed("context", budget, provenance, run)


def diff(
    repo_path: str, *, base: str = "HEAD^", head: str | None = "HEAD",
    budget: int = DEFAULT_BUDGET, filter: str = "", interface_only: bool = False,
    brief: bool = False, intent: str = "", patch: bool = False,
    indexed: bool = True, scope: str | None = None, generation: str | None = None,
    surface: Literal["cli", "mcp"] = "cli",
) -> dict[str, Any]:
    """Direct structural or indexed net endpoint diff."""
    if (scope is not None or generation is not None) and not indexed:
        raise ValueError("scope and generation require indexed=true")
    repo = Repo(repo_path)
    coverage = None
    if indexed:
        selected_scope = scope or "default"
        try:
            with CommittedRepo(repo.root, fast_objects=True) as repository:
                changeset, coverage = indexed_compare(
                    repository, base, head, scope=selected_scope, generation=generation,
                )
        except QueryError as error:
            return {"error": "indexed unavailable", "code": error.code, "detail": str(error)}
    else:
        for rev in (base, head):
            if rev is not None and not repo.resolve(rev):
                raise GitError(f"unknown revision '{rev}' in {repo_path}")
        changeset = diff_revisions(repo, base, head)

    selected = focus(changeset, filter, interface_only)
    parsed = Intent.parse(intent)
    if patch:
        patch_result = material_patch(
            repo, base, head, selected, budget=budget,
            matches=list(changeset) if indexed else None,
        )
        return {
            "base": base,
            "head": head,
            "patch": patch_result.patch,
            "answer": patch_result.patch,
            "tokens": patch_result.tokens,
            "status": patch_result.status,
            "truncated": patch_result.truncated,
            "budget": patch_result.budget,
            "requested_budget": patch_result.requested_budget,
            "detailed": patch_result.detailed,
            "omitted": patch_result.omitted,
            "engine": "indexed" if indexed else "derived",
            "coverage": coverage,
            "files_changed": selected.files_changed,
            "noise_filtered": len(changeset) - len(changeset.material()),
            "changes": [
                {"id": c.entity.id, "kind": c.kind.value, "interface": c.affects_interface}
                for c in selected.material()
            ],
        }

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
        if coverage:
            caveat = coverage_warning(coverage)
            if caveat:
                text = f"{text}\n\n{caveat}"
        suggestions = (suggest_entities([c.entity.id for c in all_material], filter)
                       if filter.strip() else [])
        return {
            "base": base,
            "head": head,
            "text": text,
            "answer": text,
            "tokens": count_tokens(text),
            "budget": budget,
            "truncated": False,
            "detailed": [],
            "omitted": [],
            "names_hidden": 0,
            "capped_by_raw": False,
            "unreferenced": [],
            "engine": "indexed" if indexed else "derived",
            "coverage": coverage,
            "intent": intent,
            "intent_terms": list(parsed.terms),
            "files_changed": changeset.files_changed,
            "noise_filtered": len(changeset) - len(all_material),
            "changes": [],
            "available_files": changed_files[:20],
            "suggestions": suggestions,
        }

    answer = compose(repo, base, head, selected, budget=budget, detail=not brief,
                     intent=parsed, surface=surface,
                     matches=list(changeset) if indexed else None)
    text = answer.text
    if coverage:
        caveat = coverage_warning(coverage)
        if caveat:
            text = f"{text}\n\n{caveat}" if text else caveat
    return {
        "base": base,
        "head": head,
        "text": text,
        "answer": text,
        "tokens": count_tokens(text),
        "budget": budget,
        "truncated": answer.truncated,
        "detailed": answer.detailed,
        "omitted": answer.omitted,
        "names_hidden": answer.names_hidden,
        "capped_by_raw": answer.capped_by_raw,
        "unreferenced": answer.unreferenced,
        "engine": "indexed" if indexed else "derived",
        "coverage": coverage,
        "intent": intent,
        "intent_terms": list(parsed.terms),
        "files_changed": selected.files_changed,
        "noise_filtered": len(changeset) - len(all_material),
        "changes": [
            {"id": c.entity.id, "kind": c.kind.value, "interface": c.affects_interface}
            for c in selected.material()
        ],
    }


def setup(
    repo_path: str = ".",
    *,
    clients: list[str] | tuple[str, ...] | str | None = None,
    scope: Literal["project", "global"] = "project",
    install_hooks: bool | None = None,
    index_scope: str = "default",
    build_index: bool = False,
    command: str | None = None,
    uvx: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    status_only: bool = False,
) -> dict[str, Any]:
    """Configure, inspect, or remove gita MCP server entries and auto-index Git hooks."""
    from .setup import run_setup

    return run_setup(
        repo_path,
        clients=clients,
        scope=scope,
        install_hooks=install_hooks,
        index_scope=index_scope,
        build_index=build_index,
        command=command,
        uvx=uvx,
        dry_run=dry_run,
        uninstall=uninstall,
        status_only=status_only,
    ).to_dict()


def _indexed_drilldown(
    repo_path: str, base: str, head: str | None, scope: str | None, generation: str | None,
):
    repo = Repo(repo_path)
    with CommittedRepo(repo.root, fast_objects=True) as repository:
        changeset, coverage = indexed_compare(
            repository, base, head, scope=scope or "default", generation=generation,
        )
    return repo, changeset, coverage


def show(
    repo_path: str, entity: str, *, base: str = "HEAD^", head: str | None = "HEAD",
    scope: str | None = None, generation: str | None = None,
) -> dict[str, Any]:
    """Exact source hunks using the index's endpoint pairing, including moves."""
    try:
        repo, changeset, coverage = _indexed_drilldown(repo_path, base, head, scope, generation)
    except QueryError as error:
        return {"error": "indexed unavailable", "code": error.code, "detail": str(error)}
    by_id: dict[str, list[EntityChange]] = {}
    for change in changeset:
        for locator in {o.id for o in (change.previous, change.current) if o is not None}:
            by_id.setdefault(locator, []).append(change)
    target = normalize_entity_query(entity) or entity
    try:
        target = resolve_entity(by_id, target) or target
    except Ambiguous as error:
        return {"error": "ambiguous", "entity": entity, "matches": error.matches,
                "engine": "indexed", "coverage": coverage}
    selected = by_id.get(target, [])
    material = [change for change in selected if not change.is_noise]
    if material:
        selected = material
    for occurrences in ([c.previous for c in selected], [c.current for c in selected]):
        if sum(o is not None and o.id == target for o in occurrences) > 1:
            return {"error": "ambiguous", "entity": entity, "matches": [target],
                    "detail": "Multiple indexed occurrences share this locator; inspect the file.",
                    "engine": "indexed", "coverage": coverage}
    patch = ""
    if len(selected) == 2:
        rems = [c for c in selected if c.previous is not None and c.current is None]
        adds = [c for c in selected if c.previous is None and c.current is not None]
        if len(rems) == 1 and len(adds) == 1:
            prev_e, curr_e = rems[0].previous, adds[0].current
            paired_kind = (
                ChangeKind.SIGNATURE_CHANGED
                if prev_e.signature_hash != curr_e.signature_hash
                else ChangeKind.BODY_CHANGED
            )
            paired = EntityChange(
                kind=paired_kind,
                previous=prev_e,
                current=curr_e,
            )
            patch = change_diff(repo, base, head, paired)
    if not patch:
        patch = "\n".join(filter(None, (change_diff(repo, base, head, c) for c in selected)))
    if patch and len(selected) > 1:
        patch = "[separate indexed transitions; identity continuity is not established]\n" + patch
    if not patch and target and "::" not in target:
        raw = repo.raw_diff(base, head, [target])
        if raw.strip():
            return {"entity": target, "patch": raw, "tokens": count_tokens(raw),
                    "engine": "indexed", "coverage": coverage}
    if not patch:
        return {
            "error": f"no indexed change for entity '{entity}'", "entity": entity,
            "suggestions": suggest_entities(list(by_id), entity),
            "changed_files": sorted({c.entity.path for c in changeset.material()})[:20],
            "engine": "indexed", "coverage": coverage,
        }
    return {"entity": target, "patch": patch, "tokens": count_tokens(patch),
            "engine": "indexed", "coverage": coverage}


def expand(
    repo_path: str, entity: str, *, base: str = "HEAD^", head: str | None = "HEAD",
    scope: str | None = None, generation: str | None = None,
    budget: int = DEFAULT_BUDGET, intent: str = "",
) -> dict[str, Any]:
    """Changed descendants selected from indexed endpoint transitions."""
    try:
        _, changeset, coverage = _indexed_drilldown(repo_path, base, head, scope, generation)
    except QueryError as error:
        return {"error": "indexed unavailable", "code": error.code, "detail": str(error)}
    target = normalize_entity_query(entity) or entity
    matched = expand_matches(changeset, target)
    if not matched:
        try:
            target = resolve_entity([c.entity.id for c in changeset.material()], target) or target
        except Ambiguous as error:
            return {"error": "ambiguous", "entity": entity, "matches": error.matches,
                    "engine": "indexed", "coverage": coverage}
        matched = expand_matches(changeset, target)
    lines = expand_lines(changeset, target, budget=budget, intent=Intent.parse(intent)) if matched else []
    if not lines:
        return {
            "error": f"no nested changes under '{entity}'", "entity": entity,
            "suggestions": suggest_entities([c.entity.id for c in changeset.material()], entity),
            "changed_files": sorted({c.entity.path for c in changeset.material()})[:20],
            "engine": "indexed", "coverage": coverage,
        }
    return {"entity": target, "lines": lines, "tokens": count_tokens("\n".join(lines)),
            "engine": "indexed", "coverage": coverage,
            "next": [{"tool": "gita_show", "entity": c.entity.id} for c in matched[:5]]}
