"""Explicit indexed commands, snapshot ownership, and bounded CLI envelopes."""

from __future__ import annotations

import base64
import difflib
import io
import json
import re
import sqlite3
import sys
from typing import Any

from .. import api
from ..context import count_tokens
from ..context.patch import _absolute
from ..index import builder, context_pack, coupling, hooks, query, store as storage, verify
from ..index.model import GitOid, IndexContractError
from ..index.store import IndexStore, IndexStoreError
from ..vcs.git import CommittedRepo, GitError, GitObjectError
from . import render


_VALUE_FLAGS = {
    "-C", "--repo", "--budget", "--scope", "--ref", "--since", "--until",
    "--at", "--generation", "--cursor", "--order", "--limit", "--base", "--head",
    "--workers", "--parse-timeout", "--checkpoint",
    "--min-co-changes", "--min-confidence", "--max-commit-entities",
    "--category", "--history-limit", "--related-limit",
    "--max-source-lines", "--max-patch-lines",
    # Consumed so free text like `--intent "fix the parser"` can never have its
    # value mistaken for a subcommand name.
    "--intent", "--filter",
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
    indexed = True
    for flag, unused_value in _arguments(argv):
        if command is None and not flag.startswith("-"):
            command = "history" if flag == "katha" else flag
        elif flag == "--derived":
            indexed = False
        elif flag in _INDEXED_FLAGS:
            indexed = True
    if command in ("index", "id", "entity", "related", "impact", "hotspots", "context") or command == "history" and indexed:
        return command
    return None


def _envelope(command):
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


def _failure(payload, code, message, *, status=None):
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
        recovery = "Verification requires the not-yet-implemented F4 verifier."
    elif code in {"busy", "resource_limit", "permission_denied", "io_error", "source_unavailable",
                  "invalid_source", "generation_in_use", "git_timeout", "git_command_failed"}:
        recovery = "Resolve the reported resource, permission, or retention condition and retry."
    payload["status"] = status or code
    payload["error"] = {
        "code": code, "message": message, "retryable": code in {"busy", "git_timeout"},
        "recovery": recovery,
    }
    return payload


def _exit(code):
    if code in {"not_found", "not_live", "ambiguous", "identity_outside_scope"}:
        return 1
    if code in {"not_built", "parse_mismatch", "match_mismatch", "schema_mismatch",
                "rebuild_required", "generation_gone", "verification_unavailable"}:
        return 3
    if code in {"corrupt", "digest_collision", "verification_failed", "invariant_failure", "invalid_record", "invalid_object"}:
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


def _text(payload, *, verbose: bool = False):
    lines = [f"{payload['command']}: {payload['status']}"]
    if payload["scope"] is not None:
        scope_id = _short_id(payload["scope"]["id"], verbose)
        gen_id = _short_id(payload["generation"], verbose) if payload["generation"] else None
        lines.append(f"scope {payload['scope']['name']} {scope_id} generation {gen_id}")
    coverage = payload["coverage"] or {}
    wt = coverage.get("working_tree", "out_of_scope")
    lines.append(f"coverage {coverage.get('status', 'unknown')}; working tree {wt}")
    target = payload.get("target")
    if isinstance(target, dict) and target.get("locator"):
        t_eid = _short_id(target["eid"], verbose)
        lines.append(
            f"target {target['locator']} ({target.get('kind', 'entity')}, "
            f"{target.get('support', 0)} commits, {t_eid})"
        )
    changed_entities = payload.get("changed_entities")
    if isinstance(changed_entities, dict):
        entities_list = changed_entities.get("entities") or []
        total_changed = int(changed_entities.get("total", len(entities_list)))
        preview = ", ".join(item["locator"] for item in entities_list[:5])
        if total_changed > 5:
            preview += f", +{total_changed - 5} more"
        suffix = f" ({preview})" if preview else ""
        lines.append(f"changed {total_changed} entities{suffix}")
    analysis = payload.get("analysis")
    if isinstance(analysis, dict) and analysis.get("kind"):
        bits = [analysis["kind"]]
        if "commits_analyzed" in analysis:
            bits.append(f"commits_analyzed={analysis['commits_analyzed']}")
        if "excluded_bulk_commits" in analysis:
            bits.append(f"bulk_skipped={analysis['excluded_bulk_commits']}")
        if "max_commit_entities" in analysis:
            bits.append(f"max_commit_entities={analysis['max_commit_entities']}")
        lines.append("analysis " + " ".join(bits))
        if analysis.get("note"):
            lines.append(f"note: {analysis['note']}")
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
    if payload["error"] is not None:
        error = payload["error"]
        lines.append(f"{error['code']}: {error['message']} {error['recovery']}")
    for result in payload["results"]:
        if result.get("action") in ("install_hook", "uninstall_hook"):
            lines.append(f"hooks_dir {result['hooks_dir']}")
            for key in ("scope", "installed", "updated", "preserved", "removed", "cleaned", "untouched"):
                if key in result and result[key]:
                    val = ", ".join(result[key]) if isinstance(result[key], list) else result[key]
                    lines.append(f"{key} {val}")
            continue
        if "checks" in result and "counts" in result and "findings" in result:
            checks_line = " ".join(f"{name}={state}" for name, state in result["checks"].items())
            lines.append(f"checks {checks_line}")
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
        if "identity" in result and "churn" in result and "recent_history" in result:
            ident = result["identity"]
            churn = result["churn"]
            wt = result.get("worktree") or {}
            span = ident.get("span") or {}
            lines.append(
                f"entity {ident['locator']}  [{ident.get('category', 'code')}] "
                f"{ident.get('kind', '')} {ident.get('language', '')} "
                f"L{span.get('start_line', '?')}-{span.get('end_line', '?')}  "
                f"({_short_id(ident['eid'], verbose)})"
            )
            if wt.get("status") not in (None, "clean", "out_of_scope"):
                wt_flags = ",".join(wt.get("flags") or ())
                lines.append(f"worktree {wt['status']}" + (f" ({wt_flags})" if wt_flags else ""))
                if wt.get("patch"):
                    lines.append(wt["patch"].replace("\r\n", "\n").rstrip("\n"))
            elif wt.get("status") == "clean":
                lines.append("worktree clean")
            reasons = "; ".join(churn.get("risk_reasons") or ())
            pct = churn.get("hotspot_percentile", 0.0)
            c30 = churn.get("commits_30d")
            c90 = churn.get("commits_90d")
            win = f" (30d={c30}, 90d={c90})" if c30 is not None else ""
            lines.append(
                f"risk {churn.get('risk_level', 'low')}  churn={churn.get('total_commits', 0)}{win}  "
                f"P{pct:.1f}  sig_changes={churn.get('signature_changes', 0)}  "
                f"oscillations={churn.get('oscillations', 0)}  reverts={churn.get('revert_commits', 0)}"
                + (f"  -- {reasons}" if reasons else "")
            )
            src = result.get("source")
            if isinstance(src, dict) and isinstance(src.get("content"), str):
                trunc = f" (shown {src['lines_shown']}/{src['total_lines']} lines)" if src.get("truncated") else ""
                lines.append(f"source{trunc}:")
                lines.append(src["content"].replace("\r\n", "\n").rstrip("\n"))
            rh = result.get("recent_history") or {}
            events = rh.get("events") or []
            if events:
                lines.append(f"recent_history ({rh.get('shown', len(events))}/{rh.get('total_material_events', len(events))} material):")
                for ev in events:
                    dt = ev.get("date") or "unknown-date"
                    subj = (ev.get("subject") or "")[:72]
                    lines.append(f"  {ev['short_commit']} {dt} [{ev['change_kind']}] {subj}")
                    if ev.get("patch"):
                        lines.append(ev["patch"].replace("\r\n", "\n").rstrip("\n"))
            coupled = result.get("coupled") or []
            if coupled:
                lines.append(f"coupled ({len(coupled)}, historical co-change, not call-graph):")
                for c in coupled:
                    pct_c = round(float(c.get("confidence", 0.0)) * 100)
                    tags = []
                    if c.get("cross_language"):
                        tags.append("cross-lang")
                    elif c.get("cross_file"):
                        tags.append("cross-file")
                    else:
                        tags.append("same-file")
                    lines.append(
                        f"  [{c.get('category', 'code')}] {c['locator']}  "
                        f"{c['co_change_count']}/{c['support_a']} ({pct_c}%)  [{','.join(tags)}]"
                    )
            tests = result.get("coupled_tests") or []
            if tests:
                lines.append("coupled_tests: " + ", ".join(t["locator"] for t in tests))
            binfo = result.get("budget") or {}
            if binfo:
                trimmed = ",".join(binfo.get("trimmed") or ()) or "none"
                lines.append(f"context_budget {binfo.get('estimated_tokens', 0)}/{binfo.get('limit', 0)} tokens (trimmed={trimmed})")
            continue
        if "churn_count" in result and "hotspot_score" in result and "locator" in result:
            cat = result.get("category", "code")
            risk = result.get("risk_level", "low")
            c30 = result.get("commits_30d")
            c90 = result.get("commits_90d")
            win = f" 30d={c30} 90d={c90}" if c30 is not None else ""
            pct = result.get("hotspot_percentile", 0.0)
            eid_str = _short_id(result["eid"], verbose)
            extras = []
            sig_changes = result.get("signature_changes") or (result.get("breakdown") or {}).get("signature_changed", 0)
            if sig_changes:
                extras.append(f"sig={sig_changes}")
            if result.get("oscillations"):
                extras.append(f"osc={result['oscillations']}")
            if result.get("revert_commits"):
                extras.append(f"rev={result['revert_commits']}")
            if not result.get("live", True):
                extras.append("removed")
            extra_str = ("  " + " ".join(extras)) if extras else ""
            lines.append(
                f"  [{risk:6s}] [{cat:6s}] {result['locator']}  "
                f"churn={result['churn_count']}{win}  P{pct:.1f}{extra_str}  ({eid_str})"
            )
            continue
        if "triggers" in result and "locator" in result:
            cat = result.get("category", "code")
            conf_pct = round(float(result.get("confidence", 0.0)) * 100)
            top_trigger = result["triggers"][0] if result.get("triggers") else None
            trigger_str = (
                f" <- {top_trigger['locator']} ({top_trigger['co_change_count']}/{top_trigger['support']})"
                if top_trigger else ""
            )
            if len(result.get("triggers") or ()) > 1:
                trigger_str += f" (+{len(result['triggers']) - 1} more)"
            shas = ",".join(
                _short_sha(s, verbose)
                for s in ((top_trigger.get("commits") if top_trigger else None) or ())[:3]
            )
            eid_str = _short_id(result["eid"], verbose)
            lines.append(
                f"  [{cat}] {result['locator']}  {conf_pct}%{trigger_str}  "
                f"commits={shas}  ({eid_str})"
            )
            if result.get("reason"):
                lines.append(f"    {result['reason']}")
            continue
        if "co_change_count" in result and "locator" in result:
            cat = result.get("category", "code")
            conf_pct = round(float(result.get("confidence", 0.0)) * 100)
            tags = []
            if result.get("cross_language"):
                tags.append("cross-lang")
            elif result.get("cross_file"):
                tags.append("cross-file")
            else:
                tags.append("same-file")
            if not result.get("live", True):
                tags.append("removed")
            tag_str = ",".join(tags)
            shas = ",".join(_short_sha(s, verbose) for s in (result.get("commits") or ())[:3])
            eid_str = _short_id(result["eid"], verbose)
            lines.append(
                f"  [{cat}] {result['locator']}  "
                f"{result['co_change_count']}/{result['support_a']} ({conf_pct}%)  "
                f"recency={result.get('recency_score', 0.0):.2f}  [{tag_str}]  "
                f"commits={shas}  ({eid_str})"
            )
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
            cand_eid = _short_id(candidate["eid"], verbose)
            cand_occ = _short_id(occurrence["id"], verbose)
            lines.append(
                f"  {candidate['status']} {candidate['direction']} (unaccepted, {detail}): "
                f"{cand_eid} {path}::{'::'.join(occurrence['names'])} ({cand_occ})"
            )
        source_block = result.get("source")
        if isinstance(source_block, dict) and "content" in source_block:
            lines.append(source_block["content"].replace("\r\n", "\n").rstrip("\n"))
        if "patch" in result:
            lines.append(result["patch"].replace("\r\n", "\n").rstrip("\n"))
        elif result.get("patch_status") == "omitted_budget":
            lines.append("patch omitted: budget; increase --budget or retrieve source/destination with gita_source")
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
    if page["next_cursor"]:
        lines.append(f"cursor {page['next_cursor']}")
    return "\n".join(lines)


def _use_compact_json(command: str, args) -> bool:
    if getattr(args, "verbose", False):
        return False
    if getattr(args, "compact", False):
        return True
    return command in ("entity", "related", "impact", "hotspots", "context")


def _serialized(payload, as_json, *, compact: bool = False, verbose: bool = False):
    if as_json:
        projected = api.compact_payload(payload) if compact else payload
        text = json.dumps(projected, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    else:
        text = _text(payload, verbose=verbose)
        text = text.encode("ascii", errors="backslashreplace").decode("ascii")
    return text + "\n"


def _budget_failure(out, command, as_json, budget, *, compact: bool = False, verbose: bool = False):
    payload = _failure(_envelope(command), "budget_too_small", "Budget cannot hold a complete answer.")
    text = _serialized(payload, as_json, compact=compact, verbose=verbose)
    if count_tokens(text) <= budget:
        render.write(out, text[:-1])
    else:
        render.write(sys.stderr, "gita: budget too small for a complete indexed response; increase --budget")
    return 6


def _emit(out, payload, as_json, budget, *, compact: bool = False, verbose: bool = False):
    text = _serialized(payload, as_json, compact=compact, verbose=verbose)
    if count_tokens(text) > budget:
        return _budget_failure(out, payload["command"], as_json, budget, compact=compact, verbose=verbose)
    render.write(out, text[:-1])
    return 0 if payload["error"] is None else _exit(payload["error"]["code"])


def syntax_error(out, command, argv, message, default_budget):
    budget, as_json = default_budget, False
    for flag, value in _arguments(argv):
        if flag == "--json":
            as_json = True
        elif flag == "--budget":
            try:
                budget = int(value)
            except (TypeError, ValueError):
                pass
    payload = _failure(_envelope(command), "invalid_options", message)
    return _emit(out, payload, as_json, max(0, budget))


def _validate(command, args):
    if args.budget < 0:
        raise query.QueryError("invalid_budget", "Budget must be nonnegative")
    if args.scope is not None and (not args.scope or "\0" in args.scope):
        raise query.QueryError("invalid_scope", "Select a nonempty scope name")
    if args.scope is not None:
        try:
            args.scope.encode("utf-8", errors="strict")
        except UnicodeEncodeError as error:
            raise query.QueryError("invalid_scope", "Scope must be strict UTF-8") from error
    if args.generation is not None and re.fullmatch(r"gen1_[0-9a-f]{32}", args.generation) is None:
        raise query.QueryError("invalid_generation", "Expected a full generation ID")
    if command == "index":
        diagnostic = args.status or args.verify or args.gc or args.install_hook or args.uninstall_hook
        if diagnostic and (
            args.workers is not None or args.parse_timeout is not None
            or args.strict_parse or args.checkpoint is not None
        ):
            raise query.QueryError("invalid_options", "--workers, --parse-timeout, --strict-parse and --checkpoint are build-only")
        _build_limits(args)
        if diagnostic and (args.ref is not None or args.since is not None or args.rebuild):
            raise query.QueryError("invalid_options", "--ref, --since and --rebuild are build-only")
        if args.source_check and not args.verify:
            raise query.QueryError("invalid_options", "--source-check requires --verify")
        if args.gc and args.generation is None:
            raise query.QueryError("invalid_options", "--gc requires --generation")
        if args.generation is not None and not (args.gc or args.verify):
            raise query.QueryError("invalid_options", "--generation requires --gc or --verify")
    else:
        if command == "context":
            query.IndexSession._limit(args.history_limit)
            query.IndexSession._limit(args.related_limit)
            if args.max_commit_entities < 2:
                raise query.QueryError("invalid_options", "max_commit_entities must be an integer >= 2")
            if args.budget < 200:
                raise query.QueryError("invalid_options", "context --budget must be at least 200 tokens")
        else:
            query.IndexSession._limit(args.limit)
        if command in ("id", "entity", "related", "context") and not args.entity:
            raise query.QueryError("invalid_query", "An entity token is required")
        if command in ("entity", "related", "impact", "hotspots", "context") and args.cursor is not None:
            raise query.QueryError("invalid_options", f"{command} does not accept --cursor")
        if command == "impact" and args.at is not None:
            raise query.QueryError("invalid_options", "impact uses base/head revisions and rejects --at")
        if command in ("related", "impact"):
            coupling._validate_thresholds(
                limit=args.limit,
                min_co_changes=args.min_co_changes,
                min_confidence=args.min_confidence,
                max_commit_entities=args.max_commit_entities,
            )
        if command == "hotspots" and args.max_commit_entities < 2:
            raise query.QueryError("invalid_options", "max_commit_entities must be an integer >= 2")
        if command == "history":
            if not args.indexed:
                raise query.QueryError("invalid_options", "Indexed history options require --indexed")
            if not args.entity:
                if not (args.since or args.base) or not (args.until or args.head):
                    raise query.QueryError("invalid_query", "Select an entity or two explicit commits")
                if args.at is not None or args.order not in (None, "oldest"):
                    raise query.QueryError("invalid_options", "Range history uses chronological order and rejects --at")
            elif any(getattr(args, name) is not None for name in ("base", "head", "since", "until")):
                raise query.QueryError("invalid_options", "Indexed entity history rejects legacy revisions; use --at")


def _build_limits(args):
    options = {}
    if args.workers is not None:
        options["workers"] = args.workers
    if args.parse_timeout is not None:
        options["parse_timeout_seconds"] = args.parse_timeout
    if getattr(args, "strict_parse", False):
        options["strict_parse"] = True
    checkpoint = getattr(args, "checkpoint", None)
    if checkpoint is not None:
        if checkpoint == 0:
            options["checkpoint_every"] = None
        else:
            options["checkpoint_every"] = checkpoint
    return builder.BuildLimits(**options)


def _tty_progress(scope: str, err=None):
    """Emit concise, throttled progress lines to stderr only when attached to a TTY."""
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
        line = (
            f"\rgita index [{scope}]: {update.done}/{update.total} commits | "
            f"{update.parsed} parsed, {update.cached} cached{suffix} | {now:.1f}s"
        )
        stream.write(line + ("\n" if update.phase == "done" else ""))
        stream.flush()

    return report


def _cursor(args, command):
    cursor = args.cursor
    if cursor is None:
        return None
    try:
        if not 0 < len(cursor) <= 4096 or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None:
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
        if (fields["scope"] != (args.scope if args.scope is not None else "default")
                or type(fields["filter"]) is not dict or type(fields["last"]) is not list
                or fields["action"] not in (("resolve",) if command == "id" else
                                            (("resolve", "history") if args.entity else ("events_in",)))
                or args.generation is not None and fields["generation"] != args.generation):
            raise ValueError("Cursor does not select this query")
        if fields["action"] == "events_in":
            if type(fields["at"]) is not list or len(fields["at"]) != 2:
                raise ValueError("Invalid range endpoints")
            for endpoint in fields["at"]:
                query._json_oid(endpoint)
        else:
            query._json_oid(fields["at"])
        return fields
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError, query.QueryError) as error:
        raise query.QueryError("invalid_cursor", "Malformed or mismatched continuation cursor") from error


def _oid(oid):
    return None if oid is None else {"object_format": oid.object_format, "hex": oid.digest.hex()}


def _provenance(payload, record, context):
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


def _metadata(payload, session, repository, at=None, input_ref=None):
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


def _page_payload(base, page, command, reason):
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


def _event_patch(session, event):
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


def _history_patches(payload, session, args, *, compact: bool = False, verbose: bool = False):
    for position, event in enumerate(payload["results"]):
        if "patch_status" not in event:
            continue
        try:
            details = _event_patch(session, event)
        except query.QueryError as error:
            if error.code != "source_unavailable":
                raise
            details = {"patch_status": f"unavailable:{error.code}"}
        payload["results"][position] = {**event, **details}
        if count_tokens(_serialized(payload, args.as_json, compact=compact, verbose=verbose)) > args.budget:
            payload["results"][position] = event
    return payload


def _emit_page(out, base, fetch, args, *, session=None):
    patches = session is not None and base["command"] == "history" and not args.brief
    compact = _use_compact_json(base["command"], args)
    verbose = bool(getattr(args, "verbose", False))

    def payload_for(limit, reason):
        payload = _page_payload(base, fetch(limit), base["command"], reason)
        if patches:
            payload["results"] = [
                {**result, "patch_status": "omitted_budget"} if "flags" in result else result
                for result in payload["results"]
            ]
        return payload

    def emit(payload):
        if patches:
            _history_patches(payload, session, args, compact=compact, verbose=verbose)
        return _emit(out, payload, args.as_json, args.budget, compact=compact, verbose=verbose)

    if count_tokens(_serialized(base, args.as_json, compact=compact, verbose=verbose)) > args.budget:
        return _budget_failure(out, base["command"], args.as_json, args.budget, compact=compact, verbose=verbose)
    payload = payload_for(args.limit, "limit")
    if count_tokens(_serialized(payload, args.as_json, compact=compact, verbose=verbose)) <= args.budget:
        return emit(payload)
    lower, upper = 1, min(args.limit - 1, len(payload["results"]) - 1)
    best = None
    while lower <= upper:
        limit = (lower + upper) // 2
        candidate = payload_for(limit, "budget")
        if count_tokens(_serialized(candidate, args.as_json, compact=compact, verbose=verbose)) <= args.budget:
            best, lower = candidate, limit + 1
        else:
            upper = limit - 1
    if best is None:
        return _budget_failure(out, base["command"], args.as_json, args.budget, compact=compact, verbose=verbose)
    return emit(best)


def _queries(command, out, repository, args, payload, repo=None):
    if command == "impact":
        scope = args.scope if args.scope is not None else "default"
        base_rev, head_rev = args.base, args.head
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
                raise query.QueryError("invalid_revision", "Revisions must resolve to commits") from error
        try:
            base_oid = repository.resolve(base_rev)
            head_oid = None if head_rev is None else repository.resolve(head_rev)
        except GitObjectError as error:
            raise query.QueryError("invalid_revision", "Revisions must resolve to commits") from error
        with query.open_index(repository, scope, args.generation) as session:
            _metadata(payload, session, repository, head_oid if head_oid is not None else base_oid)
            payload["range"] = {
                "base": _oid(base_oid),
                "head": "working_tree" if head_oid is None else _oid(head_oid),
            }
            full = coupling.impact_analysis(
                repo, repository, session,
                base=base_rev, head=head_rev, limit=args.limit,
                min_co_changes=args.min_co_changes,
                min_confidence=args.min_confidence,
                max_commit_entities=args.max_commit_entities,
            )
            payload["coverage"].update(full["coverage"])
            payload["changed_entities"] = full["changed_entities"]
            payload["analysis"] = full["analysis"]
            all_items = full["results"]
            total = full["page"]["total"]

            def fetch(limit):
                shown = all_items[:limit]
                return {
                    "status": "ok",
                    "results": shown,
                    "page": {"shown": len(shown), "total": total, "next_cursor": None},
                    "omitted": {"count": max(0, total - len(shown)), "count_known": True},
                }

            return _emit_page(out, payload, fetch, args, session=session)
    fields = _cursor(args, command)
    generation = args.generation if fields is None else fields["generation"]
    if command == "history" and not args.entity:
        scope = args.scope if args.scope is not None else "default"
        try:
            base = repository.resolve(args.since or args.base)
            head = repository.resolve(args.until or args.head)
        except GitObjectError as error:
            raise query.QueryError("invalid_cursor" if fields else "invalid_revision", "Range endpoints must resolve to commits") from error
        endpoints = [_oid(base), _oid(head)]
        if fields is not None and fields["at"] != endpoints:
            raise query.QueryError("invalid_cursor", "Range differs from the cursor; use the returned pinned range")
        with query.open_index(repository, scope, generation) as session:
            _metadata(payload, session, repository, head)
            payload["range"] = {"base": endpoints[0], "head": endpoints[1]}
            def fetch(limit):
                return session.events_in(base, head, limit=limit, cursor=args.cursor)
            return _emit_page(out, payload, fetch, args, session=session)
    at = args.at
    if fields is not None:
        if at is None:
            at = query._json_oid(fields["at"])
        else:
            try:
                at = repository.resolve(at)
            except GitObjectError as error:
                raise query.QueryError("invalid_cursor", "Cursor revision is unavailable") from error
            if _oid(at) != fields["at"]:
                raise query.QueryError("invalid_cursor", "Cursor revision differs from --at")
    scope = args.scope if args.scope is not None else "default"
    with query.open_index(repository, scope, generation) as session:
        try:
            selected = _metadata(payload, session, repository, at)
        except query.QueryError as error:
            if fields is not None and error.code == "outside_scope":
                raise query.QueryError("invalid_cursor", "Cursor revision is outside its generation") from error
            raise
        if command == "id":
            def fetch(limit):
                return session.resolve(args.entity, at=selected, historical=args.historical,
                                       cursor=args.cursor, limit=limit)
        elif command == "entity":
            page = session.entity(
                args.entity, at=selected, historical=args.historical,
                include_source=not args.no_source, limit=args.limit,
            )
            final = _page_payload(payload, page, "entity", "limit")
            return _emit(
                out, final, args.as_json, args.budget,
                compact=_use_compact_json("entity", args),
                verbose=bool(getattr(args, "verbose", False)),
            )
        elif command == "hotspots":
            full = context_pack.hotspots(
                session,
                repo=repo,
                at=selected,
                since=args.since,
                limit=args.limit,
                path_filter=args.filter,
                category=args.category,
                include_removed=args.include_removed,
                max_commit_entities=args.max_commit_entities,
            )
            payload["analysis"] = full["analysis"]
            all_items = full["results"]
            total = full["page"]["total"]

            def fetch(limit):
                shown = all_items[:limit]
                return {
                    "status": "ok",
                    "results": shown,
                    "page": {"shown": len(shown), "total": total, "next_cursor": None},
                    "omitted": {"count": max(0, total - len(shown)), "count_known": True},
                }
        elif command == "context":
            inner_budget = max(200, args.budget - 220) if args.budget >= 420 else args.budget
            full = context_pack.entity_context(
                repo,
                repository,
                session,
                args.entity,
                at=None if args.at is None else selected,
                history_limit=args.history_limit,
                related_limit=args.related_limit,
                include_source=not args.no_source,
                include_patches=not args.no_patches,
                include_worktree=not args.no_worktree,
                max_source_lines=args.max_source_lines,
                max_patch_lines=args.max_patch_lines,
                max_commit_entities=args.max_commit_entities,
                budget=inner_budget,
            )
            if full["status"] != "unique":
                def fetch(limit):
                    shown = full["results"][:limit]
                    return {
                        "status": full["status"],
                        "results": shown,
                        "page": {"shown": len(shown), "total": full["page"]["total"], "next_cursor": None},
                        "omitted": {"count": max(0, full["page"]["total"] - len(shown)), "count_known": True},
                    }
                # Ensure _emit_page has a valid limit on args for ambiguous resolve fallback.
                args.limit = max(1, min(20, len(full["results"]) or 1))
                return _emit_page(out, payload, fetch, args, session=session)
            if "working_tree" in full:
                payload["coverage"]["working_tree"] = full["working_tree"]
            full_ok = {**full, "status": "ok"}
            final = _page_payload(payload, full_ok, "context", "limit")
            return _emit(
                out, final, args.as_json, args.budget,
                compact=_use_compact_json("context", args),
                verbose=bool(getattr(args, "verbose", False)),
            )
        elif command == "related":
            candidates = session.resolve(args.entity, at=selected, limit=args.limit)
            if candidates["status"] != "unique":
                def fetch(limit):
                    return session.resolve(args.entity, at=selected, limit=limit)
            else:
                eid = candidates["results"][0]["eid"]
                full = coupling.related_entities(
                    session, eid, at=selected, limit=args.limit,
                    min_co_changes=args.min_co_changes,
                    min_confidence=args.min_confidence,
                    max_commit_entities=args.max_commit_entities,
                    include_removed=args.include_removed,
                )
                payload["target"] = full["target"]
                payload["analysis"] = full["analysis"]
                all_items = full["results"]
                total = full["page"]["total"]

                def fetch(limit):
                    shown = all_items[:limit]
                    return {
                        "status": "ok",
                        "results": shown,
                        "page": {"shown": len(shown), "total": total, "next_cursor": None},
                        "omitted": {"count": max(0, total - len(shown)), "count_known": True},
                    }
        else:
            resolving = fields is not None and fields["action"] == "resolve"
            candidates = session.resolve(args.entity, at=selected, limit=args.limit,
                                         cursor=args.cursor if resolving else None)
            if candidates["status"] != "unique":
                if fields is not None and not resolving:
                    raise query.QueryError("invalid_cursor", "Cursor identity no longer resolves in this query")
                def fetch(limit):
                    return session.resolve(args.entity, at=selected, limit=limit,
                                           cursor=args.cursor if resolving else None)
            else:
                if resolving:
                    raise query.QueryError("invalid_cursor", "A resolution cursor cannot page event history")
                eid = candidates["results"][0]["eid"]
                def fetch(limit):
                    return session.history(eid, at=selected, order=args.order or "newest",
                                           limit=limit, cursor=args.cursor)
        return _emit_page(out, payload, fetch, args, session=session)


def _index(out, repository, repo, args, payload):
    scope = args.scope if args.scope is not None else "default"
    if args.install_hook:
        result = hooks.install_hooks(repo, scope=scope)
        payload["status"] = "installed"
        payload["results"] = [result.to_dict()]
    elif args.uninstall_hook:
        result = hooks.uninstall_hooks(repo)
        payload["status"] = "uninstalled"
        payload["results"] = [result.to_dict()]
    elif args.gc:
        with IndexStore.open(IndexStore.locate(repo), read_only=False) as store:
            with store.transaction():
                record = store.generation(args.generation)
                if record["scope"] != scope:
                    raise query.QueryError("outside_scope", "Generation belongs to a different scope")
                _provenance(payload, record, store._context(record["context_id"]))
                store.collect_generation(args.generation)
        payload["status"] = "collected"
        payload["results"] = [{"collected": args.generation}]
    elif args.status:
        try:
            with query.open_index(repository, scope, args.generation) as session:
                _metadata(payload, session, repository, input_ref="HEAD")
                payload["status"] = "partial" if payload["coverage"]["status"] == "partial" else "ready"
        except query.QueryError as error:
            if error.code != "not_built":
                raise
            payload["status"] = "not_built"
        payload["freshness"]["hooks"] = hooks.hook_status(repo)
    elif args.verify:
        report, record, context, coverage = verify.verify_generation(
            repository, scope, args.generation, source_check=args.source_check,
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
        ref = "HEAD" if args.ref is None else args.ref
        try:
            pinned = repository.resolve(ref)
        except GitObjectError as error:
            if error.code in ("git_command_failed", "invalid_revision", "object_missing"):
                raise query.QueryError("invalid_revision", "--ref must resolve to an available commit") from error
            raise
        since = args.since
        if since is not None:
            try:
                since = repository.resolve(since).digest.hex()
            except GitObjectError as error:
                raise query.QueryError("boundary_unavailable", "Cannot resolve the explicit committed boundary") from error
        path = IndexStore.locate(repo)
        if not path.exists() and since is not None and since != pinned.digest.hex():
            boundary = GitOid.from_hex(pinned.object_format, since)
            shallow = repository.shallow_boundaries()
            current = pinned
            while current != boundary:
                if current in shallow:
                    raise query.QueryError("boundary_unavailable", "Requested boundary is outside shallow history")
                try:
                    committed = repository.commit(current)
                except GitObjectError as error:
                    if error.code != "object_missing":
                        raise
                    raise query.QueryError("boundary_unavailable", "First-parent history is unavailable locally") from error
                if not committed.parents:
                    raise query.QueryError("boundary_unavailable", "Requested boundary is not reachable on the first-parent chain")
                current = committed.parents[0]
        try:
            from ..index import evidence as _evidence

            _evidence.ensure_grammars()
        except Exception:
            pass
        store = IndexStore.open_for_build(path, rebuild=args.rebuild)
        with store:
            result = builder.build(repository, store, scope=scope, ref=pinned.digest.hex(),
                                   since=since, rebuild=args.rebuild, limits=_build_limits(args),
                                   progress=_tty_progress(scope))
        with query.open_index(repository, scope, result.generation) as session:
            _metadata(payload, session, repository, input_ref=ref)
        payload["revision"]["requested"] = _oid(pinned)
        payload["status"] = result.status
        summary = {"commits": result.commits, "parsed_files": result.parsed_files,
                   "cached_files": result.cached_files}
        if result.timeouts:
            summary["timeouts"] = result.timeouts
        if result.checkpoints:
            summary["checkpoints"] = result.checkpoints
        payload["results"] = [summary]
    count = len(payload["results"])
    payload["page"].update(shown=count, total=count)
    payload["omitted"].update(count=0, count_known=True)
    return _emit(
        out, payload, args.as_json, args.budget,
        compact=_use_compact_json(payload["command"], args),
        verbose=bool(getattr(args, "verbose", False)),
    )


def handle(command, out, repo, args):
    payload: dict[str, Any] = _envelope(command)
    pending = io.StringIO()
    compact = _use_compact_json(command, args)
    verbose = bool(getattr(args, "verbose", False))
    try:
        _validate(command, args)
        minimum = _failure(_envelope(command), "budget_too_small", "Budget cannot hold a complete answer.")
        if count_tokens(_serialized(minimum, args.as_json, compact=compact, verbose=verbose)) > args.budget:
            code = _budget_failure(pending, command, args.as_json, args.budget, compact=compact, verbose=verbose)
        else:
            with CommittedRepo(repo.root) as repository:
                if command == "index":
                    code = _index(pending, repository, repo, args, payload)
                else:
                    code = _queries(command, pending, repository, args, payload, repo=repo)
    except (builder.BuildError, builder.EvidenceWorkerError, hooks.HookError, query.QueryError, IndexStoreError, IndexContractError, GitObjectError) as error:
        _failure(payload, error.code, str(error))
    except sqlite3.Error as error:
        classified = storage._storage_error(error, None)
        _failure(payload, classified.code, str(classified))
    except (OSError, GitError) as error:
        _failure(payload, "permission_denied" if isinstance(error, PermissionError) else "io_error", str(error))
    else:
        text = pending.getvalue()
        pending.close()
        if text:
            render.write(out, text.removesuffix("\n"))
        return code
    pending.close()
    payload["results"] = []
    payload["page"] = {"shown": 0, "total": None, "next_cursor": None,
                       "truncated": False, "reason": None}
    payload["omitted"] = {"count": None, "count_known": False}
    return _emit(out, payload, args.as_json, max(0, args.budget), compact=compact, verbose=verbose)