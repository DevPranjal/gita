"""CLI adapter for indexed commands: thin rendering and exit-code layer over ``gita.api``."""

from __future__ import annotations

import json
import sys
from typing import Any

from .. import api
from ..context import count_tokens
from ..index import builder
from . import render

_VALUE_FLAGS = {
    "-C", "--repo", "--budget", "--scope", "--ref", "--since", "--until",
    "--at", "--generation", "--cursor", "--order", "--limit", "--base", "--head",
    "--workers", "--parse-timeout", "--checkpoint", "--intent", "--filter",
}
_INDEXED_FLAGS = {"--indexed", "--scope", "--at", "--generation", "--cursor", "--order", "--historical"}


def _arguments(argv):
    arguments = iter(argv)
    for argument in arguments:
        if argument == "--":
            break
        flag, separator, value = argument.partition("=")
        if flag in _VALUE_FLAGS:
            yield flag, value if separator else next(arguments, None)
        elif argument.startswith("-C") and argument != "-C":
            yield "-C", argument[2:]
        else:
            yield flag, value if separator else None


def intent(argv) -> str | None:
    command = None
    indexed = False
    for flag, _ in _arguments(argv):
        if command is None and not flag.startswith("-"):
            command = "history" if flag == "katha" else flag
        elif flag in _INDEXED_FLAGS:
            indexed = True
    if command in ("index", "id", "entity") or (command == "history" and indexed):
        return command
    return None


def _exit(code: str) -> int:
    if code in {"not_found", "not_live", "ambiguous", "identity_outside_scope"}:
        return 1
    if code in {"not_built", "parse_mismatch", "match_mismatch", "schema_mismatch",
                "rebuild_required", "generation_gone", "verification_unavailable"}:
        return 3
    if code in {"corrupt", "digest_collision", "verification_failed", "invariant_failure",
                "invalid_record", "invalid_object"}:
        return 5
    if code == "budget_too_small":
        return 6
    if code in {"busy", "resource_limit", "permission_denied", "io_error", "source_unavailable",
                "invalid_source", "generation_in_use", "git_timeout", "git_command_failed",
                "cleanup_failed", "object_unavailable", "object_missing", "object_read_failed",
                "invalid_metadata", "record_too_large"}:
        return 4
    return 2


def _short_id(identifier: str, verbose: bool) -> str:
    if verbose:
        return identifier
    prefix, sep, rest = identifier.partition("_")
    return f"{prefix}_{rest[:8]}" if sep and len(rest) > 8 else identifier


def _short_sha(hex_digest: str, verbose: bool) -> str:
    return hex_digest if verbose else hex_digest[:8]


def _text(payload: dict[str, Any], *, verbose: bool = False) -> str:
    lines = [f"{payload['command']}: {payload['status']}"]
    if payload.get("scope") is not None:
        scope_id = _short_id(payload["scope"]["id"], verbose)
        gen_id = _short_id(payload["generation"], verbose) if payload.get("generation") else None
        lines.append(f"scope {payload['scope']['name']} {scope_id} generation {gen_id}")
    coverage = payload.get("coverage") or {}
    lines.append(f"coverage {coverage.get('status', 'unknown')}; working tree out_of_scope")
    freshness = payload.get("freshness") or {}
    if freshness.get("status") == "behind":
        summary = freshness.get("summary") or "behind HEAD"
        hint = "run gita index --rebuild to resync" if freshness.get("diverged") else "run gita index to update"
        lines.append(f"freshness {summary} ({hint})")
    hook_info = freshness.get("hooks")
    if isinstance(hook_info, dict) and payload["command"] == "index":
        hook_state = hook_info.get("status", "unknown")
        installed_hooks = hook_info.get("installed") or []
        suffix = f" ({', '.join(installed_hooks)})" if installed_hooks else ""
        lines.append(f"hooks {hook_state}{suffix}")
    if payload.get("error") is not None:
        error = payload["error"]
        lines.append(f"{error['code']}: {error['message']} {error['recovery']}")
    for result in payload.get("results") or ():
        if result.get("action") in ("install_hook", "uninstall_hook"):
            lines.append(f"hooks_dir {result['hooks_dir']}")
            for key in ("scope", "installed", "updated", "preserved", "removed", "cleaned", "untouched"):
                if key in result and result[key]:
                    val = ", ".join(result[key]) if isinstance(result[key], list) else result[key]
                    lines.append(f"{key} {val}")
            continue
        if "checks" in result and "counts" in result and "findings" in result:
            lines.append("checks " + " ".join(f"{name}={state}" for name, state in result["checks"].items()))
            counts = result["counts"]
            parts = [
                f"commits={counts.get('commits', 0)}",
                f"versions={counts.get('versions', 0)}",
                f"parses={counts.get('parse_results', 0)}",
                f"occurrences={counts.get('occurrences', 0)}",
                f"lineages={counts.get('lineages', 0)}",
                f"events={counts.get('events', 0)}",
            ]
            if result.get("source_checked"):
                parts.extend((
                    f"blobs_checked={counts.get('blobs_checked', 0)}",
                    f"slices_checked={counts.get('slices_checked', 0)}",
                ))
            lines.append("counts " + " ".join(parts))
            if not result.get("policy_compatible", True):
                lines.append("policy_compatible=false (stored records valid; rebuild required for current policy)")
            for finding in result["findings"]:
                loc = f" [{finding['table']}]" if finding.get("table") else ""
                rec = f" ({_short_id(finding['record_id'], verbose)})" if finding.get("record_id") else ""
                lines.append(f"  finding {finding['code']} {finding['check']}{loc}{rec}: {finding['message']}")
            continue
        if "eid" not in result:
            lines.append(" ".join(f"{key}={value}" for key, value in result.items()))
            continue
        details = [_short_id(result["eid"], verbose)]
        if "commit" in result:
            details.extend((_short_sha(result["commit"]["hex"], verbose), ",".join(result.get("flags", []))))
        else:
            details.append(result.get("lifecycle", "unknown"))
        for name in ("source", "destination", "occurrence", "last_known_occurrence"):
            occurrence = result.get(name)
            if isinstance(occurrence, dict) and "names" in occurrence:
                path = occurrence.get("path") or "base64:" + occurrence["path_bytes_b64"]
                occ_id = _short_id(occurrence["id"], verbose)
                details.append(f"{name} {path}::{'::'.join(occurrence['names'])} ({occ_id})")
        lines.append(" ".join(details))
        origin = result.get("origin")
        if isinstance(origin, dict) and origin.get("reason"):
            parents_str = ",".join(_short_sha(p["hex"], verbose) for p in origin.get("merge_parents") or ())
            suffix = f" via merge parent {parents_str}" if parents_str else ""
            lines.append(f"  origin {origin['reason']}{suffix}")
        for candidate in result.get("candidates") or ():
            occurrence = candidate["occurrence"]
            path = occurrence.get("path") or "base64:" + occurrence["path_bytes_b64"]
            sim = candidate.get("similarity")
            detail = candidate["reason"]
            if sim is not None:
                detail = f"{detail} {sim['numerator']}/{sim['denominator']}={sim['score']:.2f}"
            lines.append(
                f"  {candidate['status']} {candidate['direction']} (unaccepted, {detail}): "
                f"{_short_id(candidate['eid'], verbose)} {path}::{'::'.join(occurrence['names'])} "
                f"({_short_id(occurrence['id'], verbose)})"
            )
        source_block = result.get("source")
        if isinstance(source_block, dict) and "content" in source_block:
            lines.append(source_block["content"].replace("\r\n", "\n").rstrip("\n"))
        if "patch" in result:
            lines.append(result["patch"].replace("\r\n", "\n").rstrip("\n"))
        elif result.get("patch_status") == "omitted_budget":
            lines.append("patch omitted: budget; increase --budget or retrieve source with gita entity")
        elif result.get("patch_status", "").startswith("unavailable:"):
            lines.append(f"patch {result['patch_status']}; source/destination references retained")
        elif result.get("patch_status") == "not_applicable":
            lines.append("patch: no proven before/after transition")
        elif result.get("patch_status") == "unchanged":
            lines.append("patch: source bytes unchanged")
    page = payload["page"]
    lines.append(f"shown {page['shown']} total {page['total']} omitted {payload['omitted']['count']}")
    if page.get("truncated"):
        lines.append(f"truncated: {page['reason']}")
    if page.get("next_cursor"):
        lines.append(f"cursor {page['next_cursor']}")
    return "\n".join(lines)


def _serialized(payload: dict[str, Any], as_json: bool, *, verbose: bool = False) -> str:
    if as_json:
        text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    else:
        text = _text(payload, verbose=verbose).encode("ascii", errors="backslashreplace").decode("ascii")
    return text + "\n"


def _emit(out, payload: dict[str, Any], as_json: bool, budget: int, *,
          verbose: bool = False, provenance: bool = False) -> int:
    text = _serialized(payload, as_json, verbose=verbose)
    if count_tokens(text) > budget:
        err = api._budget_error(payload["command"], provenance=provenance)
        err_text = _serialized(err, as_json, verbose=verbose)
        if count_tokens(err_text) <= budget:
            render.write(out, err_text[:-1])
        else:
            render.write(sys.stderr, "gita: budget too small for a complete indexed response; increase --budget")
        return 6
    render.write(out, text[:-1])
    return 0 if payload.get("error") is None else _exit(payload["error"]["code"])


def syntax_error(out, command: str, argv, message: str, default_budget: int) -> int:
    budget, as_json, provenance = default_budget, False, False
    for flag, value in _arguments(argv):
        if flag == "--json":
            as_json = True
        elif flag in ("--provenance", "--verbose"):
            provenance = True
        elif flag == "--budget":
            try:
                budget = int(value)
            except (TypeError, ValueError):
                pass
    payload = api._project(api._failure(api._envelope(command), "invalid_options", message), provenance=provenance)
    return _emit(out, payload, as_json, max(0, budget), provenance=provenance)


def _tty_progress(scope: str, err=None):
    stream = sys.stderr if err is None else err
    if not getattr(stream, "isatty", lambda: False)():
        return None
    state = {"last": 0.0, "printed": False}

    def report(update: builder.BuildProgress) -> None:
        now = update.elapsed_seconds
        if update.phase == "running" and now - state["last"] < 0.4:
            return
        if update.phase == "done" and not state["printed"]:
            return
        state["last"] = now
        state["printed"] = True
        extras = []
        if update.timeouts:
            extras.append(f"{update.timeouts} timeout" + ("s" if update.timeouts != 1 else ""))
        if update.checkpoints:
            extras.append(f"{update.checkpoints} checkpoint" + ("s" if update.checkpoints != 1 else ""))
        suffix = f" ({', '.join(extras)})" if extras else ""
        stream.write(
            f"\rgita index [{scope}]: {update.done}/{update.total} commits | "
            f"{update.parsed} parsed, {update.cached} cached{suffix} | {now:.1f}s"
            + ("\n" if update.phase == "done" else "")
        )
        stream.flush()

    return report


def handle(command: str, out, repo, args) -> int:
    verbose = bool(getattr(args, "verbose", False))
    provenance = verbose or bool(getattr(args, "provenance", False))
    budget = args.budget
    measure = (
        api._json_tokens
        if args.as_json
        else (lambda p: count_tokens(_serialized(p, False, verbose=verbose)))
    )

    if command == "index":
        action = (
            "install_hook" if args.install_hook else
            "uninstall_hook" if args.uninstall_hook else
            "gc" if args.gc else
            "verify" if args.verify else
            "status" if args.status else
            "build"
        )
        checkpoint = getattr(args, "checkpoint", None)
        if action != "build" and checkpoint is not None:
            payload = api._project(
                api._failure(api._envelope("index"), "invalid_options", "--checkpoint is build-only"),
                provenance=provenance,
            )
            return _emit(out, payload, args.as_json, max(0, budget), verbose=verbose, provenance=provenance)
        payload = api.index(
            str(repo.root), action=action, scope=args.scope, ref=args.ref, since=args.since,
            rebuild=args.rebuild, workers=args.workers, parse_timeout=args.parse_timeout,
            strict_parse=bool(getattr(args, "strict_parse", False)),
            checkpoint_every=100 if checkpoint is None else checkpoint,
            generation=args.generation, source_check=args.source_check,
            budget=budget, provenance=provenance,
            progress=_tty_progress(args.scope or "default"), measure=measure,
        )
    elif command == "id":
        payload = api.resolve_id(
            str(repo.root), args.entity, scope=args.scope, generation=args.generation,
            at=args.at, historical=args.historical, limit=args.limit, cursor=args.cursor,
            budget=budget, provenance=provenance, measure=measure,
        )
    elif command == "entity":
        if args.cursor is not None:
            payload = api._project(
                api._failure(api._envelope("entity"), "invalid_options", "entity does not accept --cursor"),
                provenance=provenance,
            )
            return _emit(out, payload, args.as_json, max(0, budget), verbose=verbose, provenance=provenance)
        payload = api.entity(
            str(repo.root), args.entity, scope=args.scope, generation=args.generation,
            at=args.at, historical=args.historical, include_source=not args.no_source,
            limit=args.limit, budget=budget, provenance=provenance, measure=measure,
        )
    elif command == "history":
        if not args.indexed:
            payload = api._project(
                api._failure(api._envelope("history"), "invalid_options", "Indexed history options require --indexed"),
                provenance=provenance,
            )
            return _emit(out, payload, args.as_json, max(0, budget), verbose=verbose, provenance=provenance)
        base = args.since or args.base
        head = args.until or args.head
        payload = api.history(
            str(repo.root), entity=args.entity, base=base, head=head, indexed=True,
            scope=args.scope, generation=args.generation, at=args.at, order=args.order,
            limit=args.limit, cursor=args.cursor, brief=args.brief,
            budget=budget, provenance=provenance, measure=measure,
        )
    else:
        payload = api._project(
            api._failure(api._envelope(command), "invalid_options", f"Unknown indexed command: {command}"),
            provenance=provenance,
        )
    return _emit(out, payload, args.as_json, max(0, budget), verbose=verbose, provenance=provenance)
