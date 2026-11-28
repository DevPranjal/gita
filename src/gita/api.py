"""Direct Python SDK for gita's structural and indexed engines.

Provides typed, transport-free operations consumed directly by the MCP server,
CLI, web explorer, and Python callers without CLI argument-parsing indirection.
"""

from __future__ import annotations

import base64
import difflib
import json
import re
import sqlite3
from typing import Any, Callable, Literal

from .context import count_tokens, entity_diff, focus, suggest_entities
from .context.answer import DEFAULT_BUDGET, compose, material_patch
from .context.patch import _absolute
from .context.rank import Intent
from .index import builder, hooks, query, store as storage, verify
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
        "schema_version": 1, "command": command, "status": "unknown",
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

    out: dict[str, Any] = {
        "command": payload["command"],
        "status": payload["status"],
        "scope": payload["scope"],
        "generation": payload["generation"],
        "coverage": compact_cov,
        "results": [_compact_item(item) for item in payload.get("results", ())],
        "page": payload["page"],
        "omitted": payload["omitted"],
        "error": payload["error"],
    }
    if payload.get("range") is not None:
        out["range"] = payload["range"]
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


def _validate_scope_gen(scope: str | None, generation: str | None) -> None:
    if scope is not None:
        if not scope or "\0" in scope:
            raise QueryError("invalid_scope", "Select a nonempty scope name")
        try:
            scope.encode("utf-8", errors="strict")
        except UnicodeEncodeError as error:
            raise QueryError("invalid_scope", "Scope must be strict UTF-8") from error
    if generation is not None and re.fullmatch(r"gen1_[0-9a-f]{32}", generation) is None:
        raise QueryError("invalid_generation", "Expected a full generation ID")


def _project(payload: dict[str, Any], provenance: bool) -> dict[str, Any]:
    return payload if provenance else compact_payload(payload)


def _budget_error(command: str, provenance: bool) -> dict[str, Any]:
    return _project(_failure(_envelope(command), "budget_too_small", "Budget cannot hold a complete answer."), provenance)


def _finalize(payload: dict[str, Any], budget: int, provenance: bool,
              measure: Callable[[dict[str, Any]], int] = _json_tokens) -> dict[str, Any]:
    projected = _project(payload, provenance)
    if measure(projected) > budget:
        return _budget_error(payload["command"], provenance)
    return projected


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


def _apply_patches(payload: dict[str, Any], session: query.IndexSession, budget: int, provenance: bool,
                   measure: Callable[[dict[str, Any]], int] = _json_tokens) -> dict[str, Any]:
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
        if measure(_project(payload, provenance)) > budget:
            payload["results"][position] = event
    return payload


def _page_payload(base: dict[str, Any], page: dict[str, Any], command: str, reason: str) -> dict[str, Any]:
    payload = {**base, **page}
    payload["page"] = {**page["page"], "truncated": page["omitted"]["count"] not in (None, 0),
                       "reason": reason if page["omitted"]["count"] not in (None, 0) else None}
    if page["status"] in ("not_found", "ambiguous"):
        code = page["status"]
        _failure(payload, code, "No matching identity." if code == "not_found" else "More than one identity matches.")
    elif command == "id" and page["status"] == "unique" and any(
        result["lifecycle"] in ("absent", "removed") for result in page["results"]
    ):
        _failure(payload, "not_live", "The identity is not live at this revision.", status=page["status"])
    return payload


def _fit_page(base: dict[str, Any], fetch, *, limit: int, budget: int, provenance: bool,
              session: query.IndexSession | None = None, brief: bool = False,
              measure: Callable[[dict[str, Any]], int] = _json_tokens) -> dict[str, Any]:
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
            _apply_patches(payload, session, budget, provenance, measure=measure)
        return _finalize(payload, budget, provenance, measure=measure)

    if measure(_project(base, provenance)) > budget:
        return _budget_error(base["command"], provenance)
    payload = payload_for(limit, "limit")
    if measure(_project(payload, provenance)) <= budget:
        return finish(payload)
    lower, upper = 1, min(limit - 1, len(payload["results"]) - 1)
    best = None
    while lower <= upper:
        mid = (lower + upper) // 2
        candidate = payload_for(mid, "budget")
        if measure(_project(candidate, provenance)) <= budget:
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
        if type(cursor) is not str or not 0 < len(cursor) <= 4096 or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None:
            raise ValueError("Invalid cursor encoding")
        fields = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        if (type(fields) is not dict or set(fields) != {
            "version", "scope", "generation", "context", "action", "filter", "at", "order", "last",
        } or type(fields["version"]) is not int or fields["version"] != 1
                or query.IndexSession._encode_cursor(fields) != cursor):
            raise ValueError("Invalid cursor fields")
        for name, pattern in (("generation", r"gen1_[0-9a-f]{32}"), ("context", r"ctx1_[0-9a-f]{64}")):
            if type(fields[name]) is not str or re.fullmatch(pattern, fields[name]) is None:
                raise ValueError("Invalid cursor identity")
        if (fields["scope"] != scope or type(fields["filter"]) is not dict or type(fields["last"]) is not list
                or fields["action"] not in allowed_actions):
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


def _run_indexed(command: str, budget: int, provenance: bool, fn,
                 measure: Callable[[dict[str, Any]], int] = _json_tokens) -> dict[str, Any]:
    payload = _envelope(command)
    try:
        if type(budget) is not int or budget < 0:
            raise QueryError("invalid_budget", "Budget must be a nonnegative integer")
        if measure(_budget_error(command, provenance)) > budget:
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
    progress: Callable[[builder.BuildProgress], None] | None = None,
    measure: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Inspect index status, manage auto-index hooks, or build/verify/collect a generation."""
    if action not in {"status", "build", "verify", "gc", "install_hook", "uninstall_hook"}:
        raise ValueError("action must be status, build, verify, gc, install_hook or uninstall_hook")
    token_count = measure or _json_tokens

    def run(payload: dict[str, Any]) -> dict[str, Any]:
        _validate_scope_gen(scope, generation)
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
                if path.exists():
                    store = IndexStore.open(path, read_only=False)
                else:
                    if since_hex is not None and since_hex != pinned.digest.hex():
                        boundary = GitOid.from_hex(pinned.object_format, since_hex)
                        shallow = repository.shallow_boundaries()
                        current = pinned
                        while current != boundary:
                            if current in shallow:
                                raise QueryError("boundary_unavailable", "Requested boundary is outside shallow history")
                            try:
                                committed = repository.commit(current)
                            except GitObjectError as error:
                                if error.code != "object_missing":
                                    raise
                                raise QueryError("boundary_unavailable", "First-parent history is unavailable locally") from error
                            if not committed.parents:
                                raise QueryError("boundary_unavailable", "Requested boundary is not reachable on the first-parent chain")
                            current = committed.parents[0]
                    try:
                        store = IndexStore.create(path)
                    except IndexStoreError as error:
                        if error.code != "exists":
                            raise
                        store = IndexStore.open(path, read_only=False)
                with store:
                    result = builder.build(repository, store, scope=selected_scope, ref=pinned.digest.hex(),
                                           since=since_hex, rebuild=rebuild, limits=limits, progress=progress)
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
        return _finalize(payload, budget, provenance, measure=token_count)

    return _run_indexed("index", budget, provenance, run, measure=token_count)


def resolve_id(
    repo_path: str, entity: str, *, scope: str | None = None, generation: str | None = None,
    at: str | None = None, historical: bool = False, limit: int = 20,
    cursor: str | None = None, budget: int = DEFAULT_BUDGET, provenance: bool = False,
    measure: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Resolve a name, locator, or EID prefix against a pinned generation."""
    token_count = measure or _json_tokens

    def run(payload: dict[str, Any]) -> dict[str, Any]:
        _validate_scope_gen(scope, generation)
        query.IndexSession._limit(limit)
        if not entity:
            raise QueryError("invalid_query", "An entity token is required")
        selected_scope = scope or "default"
        fields = _decode_cursor(cursor, selected_scope, ("resolve",), generation)
        pinned_gen = generation if fields is None else fields["generation"]
        with CommittedRepo(repo_path) as repository:
            target_at: Any = at
            if fields is not None:
                if target_at is None:
                    target_at = query._json_oid(fields["at"])
                else:
                    try:
                        resolved_at = repository.resolve(target_at)
                    except GitObjectError as error:
                        raise QueryError("invalid_cursor", "Cursor revision is unavailable") from error
                    if _oid(resolved_at) != fields["at"]:
                        raise QueryError("invalid_cursor", "Cursor revision differs from at")
                    target_at = resolved_at
            with query.open_index(repository, selected_scope, pinned_gen) as session:
                try:
                    selected = _metadata(payload, session, repository, target_at)
                except QueryError as error:
                    if fields is not None and error.code == "outside_scope":
                        raise QueryError("invalid_cursor", "Cursor revision is outside its generation") from error
                    raise
                return _fit_page(
                    payload,
                    lambda size: session.resolve(entity, at=selected, historical=historical,
                                                 cursor=cursor, limit=size),
                    limit=limit, budget=budget, provenance=provenance, measure=token_count,
                )

    return _run_indexed("id", budget, provenance, run, measure=token_count)


def entity(
    repo_path: str, token: str, *, scope: str | None = None, generation: str | None = None,
    at: str | None = None, historical: bool = False, include_source: bool = True,
    limit: int = 20, budget: int = DEFAULT_BUDGET, provenance: bool = False,
    measure: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """One-shot lookup returning identity, lifecycle state, occurrence, and exact source."""
    token_count = measure or _json_tokens

    def run(payload: dict[str, Any]) -> dict[str, Any]:
        _validate_scope_gen(scope, generation)
        query.IndexSession._limit(limit)
        if not token:
            raise QueryError("invalid_query", "An entity name, EID, or occ1_ identifier is required")
        selected_scope = scope or "default"
        with CommittedRepo(repo_path) as repository:
            with query.open_index(repository, selected_scope, generation) as session:
                selected = _metadata(payload, session, repository, at)
                page = session.entity(token, at=selected, historical=historical,
                                      include_source=include_source, limit=limit)
                final = _page_payload(payload, page, "entity", "limit")
                return _finalize(final, budget, provenance, measure=token_count)

    return _run_indexed("entity", budget, provenance, run, measure=token_count)


def state(
    repo_path: str, eid: str, *, at: str | None = None, scope: str = "default",
    generation: str | None = None, budget: int = DEFAULT_BUDGET, provenance: bool = False,
) -> dict[str, Any]:
    """State of a full EID at a committed revision: present, removed, absent or unknown."""
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        with CommittedRepo(repo_path) as repository:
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
        with CommittedRepo(repo_path) as repository:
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

        with CommittedRepo(repo_path) as repository:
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
    head: str | None = None, indexed: bool = False, scope: str | None = None,
    generation: str | None = None, at: str | None = None, order: str | None = None,
    limit: int = 20, cursor: str | None = None, brief: bool = False,
    budget: int = DEFAULT_BUDGET, provenance: bool = False,
    measure: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Trace one entity, or transitions across two explicit commits (indexed or derived)."""
    token_count = measure or _json_tokens
    if not indexed and not entity and (base is None or head is None):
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
        _validate_scope_gen(scope, generation)
        query.IndexSession._limit(limit)
        selected_scope = scope or "default"
        if not entity:
            if not base or not head:
                raise QueryError("invalid_query", "Select an entity or two explicit commits")
            if at is not None or order not in (None, "oldest"):
                raise QueryError("invalid_options", "Range history uses chronological order and rejects at")
            fields = _decode_cursor(cursor, selected_scope, ("events_in",), generation)
            pinned_gen = generation if fields is None else fields["generation"]
            with CommittedRepo(repo_path) as repository:
                try:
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
                        measure=token_count,
                    )
        if base is not None or head is not None:
            raise QueryError("invalid_options", "Indexed entity history rejects base/head; use at")
        fields = _decode_cursor(cursor, selected_scope, ("resolve", "history"), generation)
        pinned_gen = generation if fields is None else fields["generation"]
        with CommittedRepo(repo_path) as repository:
            target_at: Any = at
            if fields is not None:
                if target_at is None:
                    target_at = query._json_oid(fields["at"])
                else:
                    try:
                        resolved_at = repository.resolve(target_at)
                    except GitObjectError as error:
                        raise QueryError("invalid_cursor", "Cursor revision is unavailable") from error
                    if _oid(resolved_at) != fields["at"]:
                        raise QueryError("invalid_cursor", "Cursor revision differs from at")
                    target_at = resolved_at
            with query.open_index(repository, selected_scope, pinned_gen) as session:
                try:
                    selected = _metadata(payload, session, repository, target_at)
                except QueryError as error:
                    if fields is not None and error.code == "outside_scope":
                        raise QueryError("invalid_cursor", "Cursor revision is outside its generation") from error
                    raise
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
                        measure=token_count,
                    )
                if resolving:
                    raise QueryError("invalid_cursor", "A resolution cursor cannot page event history")
                eid = candidates["results"][0]["eid"]
                return _fit_page(
                    payload,
                    lambda size: session.history(eid, at=selected, order=order or "newest",
                                                 limit=size, cursor=cursor),
                    limit=limit, budget=budget, provenance=provenance, session=session, brief=brief,
                    measure=token_count,
                )

    return _run_indexed("history", budget, provenance, run, measure=token_count)


def diff(
    repo_path: str, *, base: str = "HEAD^", head: str | None = "HEAD",
    budget: int = DEFAULT_BUDGET, filter: str = "", interface_only: bool = False,
    brief: bool = False, intent: str = "", patch: bool = False,
    indexed: bool = False, scope: str | None = None, generation: str | None = None,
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
            with CommittedRepo(repo.root) as repository:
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
        patch_result = material_patch(repo, base, head, selected, budget=budget)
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
                     intent=parsed, surface=surface)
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
        "tokens": answer.tokens,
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
