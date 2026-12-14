"""Paired AACR-Bench v2 evaluation runner (`git` vs `git_gita`) with midway early-stop gates.

Features:
- Evaluates any Copilot SDK model (e.g., `claude-opus-5.5` or `gpt-6.1-sol` at
  `reasoning_effort="medium"`) on AACR-Bench v2 PRs.
- Alternating arm order (`task_idx % 2`) to eliminate API time-of-day bias.
- Zero-leakage repo preparation + Schema v4 `gita index` before every PR.
- Immediate blinded official AACR-Bench v2 file-level semantic grading after each PR.
- Crash-resumable append-only artifacts under `--out-dir` (defaults to
  `$GITA_AACR_BENCH_DIR/results`, or `evals/runs/paper_aacr/results`).
- Built-in **midway early-stop gate**: at configured checkpoints (e.g., n=10, n=20),
  verifies whether `git_gita` is clearly positive vs `git`; if not, stops cleanly
  and saves full analysis rather than burning credits on a negative run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from judge import (
    DEFAULT_JUDGE_EFFORT,
    DEFAULT_JUDGE_MODEL,
    evaluate_file_level_semantics,
    summarize_paired_results,
)
from tasks import (
    BENCH_ROOT,
    DEFAULT_MANIFEST,
    REPOS_ROOT,
    load_manifest,
    prepare_pr_repo,
)
from tools_adapter import ToolAuditLog, build_tools, extract_fallback_comments

RESULTS_ROOT = BENCH_ROOT / "results"
DEFAULT_MODEL = "gpt-6.1-sol"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT_SEC = 300
DEFAULT_MAX_TOOL_CALLS = 35

BASE_SYSTEM_PROMPT = """You are a senior software engineer conducting a thorough, high-signal pull request code review.

Your job is to inspect this pull request and report ONLY real, concrete, high-value issues — such as:
- Code defects, logic bugs, edge cases, incorrect state transitions, null/bounds/error-handling bugs, race conditions, or resource leaks
- Cross-file or repository-level breaks: removed/changed signatures whose callers, subclasses, configs, sibling implementations, or tests were missed or made inconsistent
- Security vulnerabilities or unsafe input/permission handling
- Concrete performance regressions or unnecessary hot-path allocations/recomputation
- High-impact maintainability issues (broken invariants, duplicated divergent logic, dead or misleading API contracts)

Rules for a great review:
- Verify every suspected issue against the actual code in the repository BEFORE reporting it. Never guess about callers, types, or invariants you did not inspect.
- Focus on precision AND recall: report every real bug or broken cross-file invariant you find, and avoid trivial style nitpicks, speculative "what if" comments, or praise.
- Anchor each comment to the exact repo-relative `path` and 1-based head line range (`from_line`, `to_line`) where the issue occurs (primarily in files modified by the PR, or in an unmodified file if a caller/contract directly breaks).
- Deduplicate: combine closely related occurrences of the same root issue into one crisp, actionable comment.
- When finished, call `submit_review(comments=[...])` ONCE with your final list of comments, then give a 1-2 sentence closing confirmation."""

GIT_ARM_GUIDANCE = """

Workflow guidance:
- Start with `git_diff_stat` and `git_diff` to understand all changes in the PR.
- Use `read_file`, `search_code`, and `list_files` to inspect full surrounding file context, callers, subclasses, sibling modules, and tests across the repository.
- Use `git_log`, `git_show_commit`, and `git_blame` when recent commit history or previously co-changed files clarify design invariants or reveal forgotten updates."""

GITA_ARM_GUIDANCE = """

Workflow guidance (gita MCP):
- On your first turn, call `gita_diff` and `gita_impact` together: `gita_diff` gives the complete noise-filtered semantic diff with 1-based head line numbers plus unmodified external callers for removed/signature-changed symbols; `gita_impact` surfaces historically coupled code and tests NOT modified in this PR.
- Use `gita_show` or `gita_diff(filter=...)` only if any entity hunk is truncated.
- Use `gita_entity(entities=[...])` or `gita_entity(path=...)` to read exact 1-based numbered symbol bodies or file symbol outlines instead of dumping large files with `read_file`.
- Use `gita_context` when you need a symbol's source, churn risk, recent commits, and coupled siblings/tests in one shot (and `gita_diff(base='<sha>~1', head='<sha>')` if you need to inspect a specific past commit).
- Use `search_code` and focused `read_file` ranges to verify static callers, imports, or surrounding file logic before calling `submit_review`."""


GITA_PATCH_ONLY_GUIDANCE = """

Workflow guidance (gita patch-only):
- Start with `gita_diff` to inspect the noise-filtered, entity-scoped diff hunks with 1-based head line numbers.
- Use `gita_show` or `gita_diff(filter=...)` only if any entity hunk is omitted.
- Use `read_file`, `search_code`, and `list_files` to inspect surrounding file logic, callers, subclasses, sibling modules, and tests across the repository before calling `submit_review`."""


def _build_system_prompt(arm: str) -> str:
    if arm == "git_gita":
        return BASE_SYSTEM_PROMPT + GITA_ARM_GUIDANCE
    if arm == "gita_patch_only":
        return BASE_SYSTEM_PROMPT + GITA_PATCH_ONLY_GUIDANCE
    return BASE_SYSTEM_PROMPT + GIT_ARM_GUIDANCE


def _build_user_prompt(task: dict[str, Any], diff_files: list[str]) -> str:
    shown_files = diff_files[:40]
    files_block = "\n".join(f"- {f}" for f in shown_files)
    if len(diff_files) > 40:
        files_block += f"\n- ... (+{len(diff_files) - 40} more files)"
    return (
        f"Repository: {task['owner']}/{task['repo']} (PR #{task['pr_number']})\n"
        f"Main language: {task['language']}\n"
        f"PR range: {task['base_sha'][:12]}..{task['head_sha'][:12]} (~{task['change_line_count']} changed lines, {len(diff_files)} files)\n\n"
        f"Changed files:\n{files_block}\n\n"
        "Inspect this PR thoroughly (diff, surrounding file logic, cross-file callers/contracts, and relevant history), "
        "then call `submit_review` with your deduplicated list of high-value review comments."
    )


def _parse_duration_ms(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if hasattr(val, "total_seconds"):
        return float(val.total_seconds()) * 1000.0
    s = str(val).strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        pass
    m = re.match(r"^(?:(\d+)\s+days?,\s+)?(\d+):(\d+):(\d+(?:\.\d+)?)$", s)
    if m:
        return ((int(m.group(1) or 0) * 86400) + (int(m.group(2)) * 3600) + (int(m.group(3)) * 60) + float(m.group(4))) * 1000.0
    return 0.0


def _to_plain(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(x) for x in obj]
    if hasattr(obj, "model_dump"):
        try:
            return _to_plain(obj.model_dump())
        except Exception:
            pass
    if hasattr(obj, "__dict__"):
        return {k: _to_plain(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


def _append_jsonl(path: Path, rec: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


async def run_single_review(
    client: Any,
    *,
    task: dict[str, Any],
    repo_meta: dict[str, Any],
    arm: str,
    task_idx: int,
    arm_position: int,
    model: str = DEFAULT_MODEL,
    reasoning_effort: str = DEFAULT_EFFORT,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
) -> dict[str, Any]:
    from copilot import PermissionHandler

    repo_dir = Path(repo_meta["repo_dir"])
    base_sha = repo_meta["base_sha"]
    head_sha = repo_meta["head_sha"]
    diff_files = repo_meta.get("diff_files") or task.get("comment_files") or []

    tmp_dir = tempfile.mkdtemp(prefix=f"aacr_{arm}_")
    audit = ToolAuditLog()
    tools, tool_names = build_tools(
        arm=arm,
        repo_dir=repo_dir,
        base_sha=base_sha,
        head_sha=head_sha,
        audit=audit,
        max_tool_calls=max_tool_calls,
    )

    usage_snapshot: dict[str, Any] = {}
    fallback_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "requests_count": 0,
        "requests_cost": 0.0,
        "total_api_duration_ms": 0.0,
    }
    sdk_tool_result_tokens = 0
    turn_count = 0

    def on_event(event: Any) -> None:
        nonlocal usage_snapshot, sdk_tool_result_tokens, turn_count
        etype = getattr(event, "type", None)
        etype_val = etype.value if hasattr(etype, "value") else str(etype)
        data = _to_plain(getattr(event, "data", None)) or {}

        if etype_val == "assistant.turn_end":
            turn_count += 1
        elif etype_val == "assistant.usage":
            fallback_usage["requests_count"] += 1
            fallback_usage["input_tokens"] += int(data.get("input_tokens") or data.get("inputTokens") or 0)
            fallback_usage["output_tokens"] += int(data.get("output_tokens") or data.get("outputTokens") or 0)
            fallback_usage["cache_read_tokens"] += int(data.get("cache_read_tokens") or data.get("cacheReadTokens") or 0)
            fallback_usage["cache_write_tokens"] += int(data.get("cache_write_tokens") or data.get("cacheWriteTokens") or 0)
            fallback_usage["reasoning_tokens"] += int(data.get("reasoning_tokens") or data.get("reasoningTokens") or 0)
            fallback_usage["requests_cost"] += float(data.get("cost") or 0.0)
            fallback_usage["total_api_duration_ms"] += _parse_duration_ms(data.get("duration"))
        elif etype_val == "session.usage_checkpoint":
            acct = data.get("accountingSnapshot") or data.get("accounting_snapshot") or {}
            mm = acct.get("modelMetrics") or acct.get("model_metrics") or {}
            if model in mm:
                usage_snapshot = mm[model]
            elif mm:
                usage_snapshot = next(iter(mm.values()))
        elif etype_val == "tool.execution_complete":
            tt = data.get("toolTelemetry") or data.get("tool_telemetry") or {}
            metrics = tt.get("metrics") or {}
            sdk_tool_result_tokens += int(metrics.get("result_token_count") or 0)

    raw_response = ""
    status = "ok"
    error_msg: str | None = None
    t0 = time.perf_counter()

    session = None
    unsub = None
    try:
        try:
            session = await asyncio.wait_for(
                client.create_session(
                    model=model,
                    reasoning_effort=reasoning_effort,
                    system_message={"mode": "replace", "content": _build_system_prompt(arm)},
                    tools=tools,
                    available_tools=tool_names,
                    working_directory=tmp_dir,
                    on_permission_request=PermissionHandler.approve_all,
                    infinite_sessions={"enabled": False},
                ),
                timeout=30.0,
            )
            unsub = session.on(on_event)
            resp = await asyncio.wait_for(
                session.send_and_wait(
                    _build_user_prompt(task, diff_files),
                    timeout=timeout_sec,
                ),
                timeout=timeout_sec + 30.0,
            )
            data = getattr(resp, "data", None)
            raw_response = (getattr(data, "content", None) or "").strip()
            # Symmetric safeguard for both arms: if the model ended a turn without
            # calling submit_review (and without emitting fallback JSON), nudge once.
            if audit.submitted_comments is None and not extract_fallback_comments(raw_response):
                nudge_timeout = min(120, timeout_sec)
                resp2 = await asyncio.wait_for(
                    session.send_and_wait(
                        "You have not called `submit_review` yet. Please call `submit_review(comments=[...])` now "
                        "with your final deduplicated list of concrete issues found in this PR (or an empty list if none).",
                        timeout=nudge_timeout,
                    ),
                    timeout=nudge_timeout + 20.0,
                )
                data2 = getattr(resp2, "data", None)
                text2 = (getattr(data2, "content", None) or "").strip()
                if text2:
                    raw_response = text2
        except Exception as exc:
            status = "error"
            error_msg = f"{type(exc).__name__}: {exc}"
    finally:
        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass
        if session is not None:
            try:
                await asyncio.wait_for(session.destroy(), timeout=10.0)
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)

    wall_s = time.perf_counter() - t0

    # Assemble comments (prefer submit_review; fall back to JSON extraction)
    if audit.submitted_comments is not None:
        comments = audit.submitted_comments
        submit_mode = "submit_review"
    else:
        comments = extract_fallback_comments(raw_response)
        submit_mode = "fallback_json" if comments else "none"

    # Reconcile usage from checkpoint or assistant.usage fallback
    if usage_snapshot:
        u_req = usage_snapshot.get("requests") or {}
        u_tok = usage_snapshot.get("usage") or {}
        usage = {
            "input_tokens": int(u_tok.get("inputTokens") or fallback_usage["input_tokens"]),
            "output_tokens": int(u_tok.get("outputTokens") or fallback_usage["output_tokens"]),
            "cache_read_tokens": int(u_tok.get("cacheReadTokens") or fallback_usage["cache_read_tokens"]),
            "cache_write_tokens": int(u_tok.get("cacheWriteTokens") or fallback_usage["cache_write_tokens"]),
            "reasoning_tokens": int(u_tok.get("reasoningTokens") or fallback_usage["reasoning_tokens"]),
            "requests_count": int(u_req.get("count") or fallback_usage["requests_count"]),
            "requests_cost": float(u_req.get("cost") or fallback_usage["requests_cost"]),
            "total_api_duration_ms": float(u_req.get("totalDurationMs") or fallback_usage["total_api_duration_ms"]),
        }
    else:
        usage = fallback_usage

    tool_out_tokens = sum(c["output_tokens"] for c in audit.calls)
    tool_time_ms = sum(c["elapsed_ms"] for c in audit.calls)

    return {
        "task_id": task["task_id"],
        "arm": arm,
        "task_idx": task_idx,
        "arm_position": arm_position,
        "language": task["language"],
        "max_context_level": task["max_context_level"],
        "change_line_count": task["change_line_count"],
        "model": model,
        "reasoning_effort": reasoning_effort,
        "status": status,
        "error": error_msg,
        "submit_mode": submit_mode,
        "turns": turn_count,
        "wall_seconds": round(wall_s, 2),
        "tool_calls_count": len(audit.calls),
        "tool_output_tokens": tool_out_tokens,
        "sdk_tool_result_tokens": sdk_tool_result_tokens,
        "tool_time_ms": round(tool_time_ms, 1),
        "usage": usage,
        "comments_count": len(comments),
        "comments": comments,
        "tool_calls": audit.calls,
        "raw_response_preview": raw_response[:800],
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _print_scoreboard(summary: dict[str, Any], header: str = "SCOREBOARD") -> None:
    n = summary.get("paired_count", 0)
    if n == 0:
        print(f"\n[{header}] No completed pairs yet.")
        return
    g0 = summary["arms"]["git"]
    g1 = summary["arms"]["git_gita"]
    d = summary["deltas"]
    print(f"\n==================== {header} (n={n} paired PRs) ====================")
    print(
        f"  Balanced F1 (micro):   git={g0['micro_balanced_score']*100:5.1f}%  |  gita={g1['micro_balanced_score']*100:5.1f}%  |  delta={d['micro_balanced_score_pp']:+5.2f} pp  (W/T/L: {d['wtl_balanced_score']['gita_wins']}/{d['wtl_balanced_score']['ties']}/{d['wtl_balanced_score']['git_wins']})"
    )
    print(
        f"  Precision   (micro):   git={g0['micro_precision']*100:5.1f}%  |  gita={g1['micro_precision']*100:5.1f}%  |  delta={d['micro_precision_pp']:+5.2f} pp  (gen: {g0['generated_notes']} vs {g1['generated_notes']})"
    )
    print(
        f"  Recall      (micro):   git={g0['micro_recall']*100:5.1f}%  |  gita={g1['micro_recall']*100:5.1f}%  |  delta={d['micro_recall_pp']:+5.2f} pp  (matched: {g0['matched_file_semantic_notes']}/{g0['expected_notes']} vs {g1['matched_file_semantic_notes']}/{g1['expected_notes']})"
    )
    for lvl in ("Repo Level", "File Level", "Diff Level"):
        r0 = g0["recall_by_context"].get(lvl, {})
        r1 = g1["recall_by_context"].get(lvl, {})
        if r0.get("expected", 0) > 0:
            diff_pp = (r1.get("recall", 0) - r0.get("recall", 0)) * 100.0
            print(
                f"    {lvl:<12s} Rec:   git={r0['recall']*100:5.1f}% ({r0['matched']}/{r0['expected']}) | gita={r1['recall']*100:5.1f}% ({r1['matched']}/{r1['expected']}) | delta={diff_pp:+5.2f} pp"
            )
    print(
        f"  Uncached input toks:   git={g0['mean_uncached_input_tokens']:8.0f}  |  gita={g1['mean_uncached_input_tokens']:8.0f}  |  delta={d['uncached_input_tokens_pct']:+6.1f}%  (W/T/L: {d['wtl_uncached_tokens']['gita_wins']}/{d['wtl_uncached_tokens']['ties']}/{d['wtl_uncached_tokens']['git_wins']})"
    )
    print(
        f"  Tool output tokens:    git={g0['mean_tool_output_tokens']:8.0f}  |  gita={g1['mean_tool_output_tokens']:8.0f}  |  delta={d['tool_output_tokens_pct']:+6.1f}%"
    )
    print(
        f"  Turns / Wall time:     git={g0['mean_turns']:4.1f}t / {g0['mean_wall_seconds']:5.1f}s  |  gita={g1['mean_turns']:4.1f}t / {g1['mean_wall_seconds']:5.1f}s  |  wall={d['wall_seconds_pct']:+5.1f}%"
    )
    print(
        f"  F1 per 10k uncached:   git={g0['f1_per_10k_uncached']:.4f}  |  gita={g1['f1_per_10k_uncached']:.4f}"
    )
    print("=" * 72, flush=True)


def _check_early_stop_gate(summary: dict[str, Any], gate_n: int) -> tuple[bool, str]:
    """Return (should_stop, reason) when evaluated at a midpoint gate."""
    d = summary["deltas"]
    f1_pp = d["micro_balanced_score_pp"]
    repo_pp = d["repo_level_recall_pp"]
    unc_pct = d["uncached_input_tokens_pct"]

    # Gate rule: require positive movement on quality OR strong efficiency without hurting quality.
    # Stop if F1 is clearly negative (<-1.5pp) OR if BOTH F1 <= 0 AND uncached tokens are not better (>= 0%).
    if f1_pp < -1.5:
        return True, f"GATE STOP at n={gate_n}: micro Balanced F1 is negative ({f1_pp:+.2f} pp, Repo-Level recall {repo_pp:+.2f} pp)."
    if f1_pp <= 0.0 and unc_pct >= 0.0:
        return True, f"GATE STOP at n={gate_n}: neither quality (F1 {f1_pp:+.2f} pp) nor uncached tokens ({unc_pct:+.1f}%) is positive."
    return False, f"GATE PASS at n={gate_n}: F1 {f1_pp:+.2f} pp, Repo-Level recall {repo_pp:+.2f} pp, uncached tokens {unc_pct:+.1f}%."


def _prepare_task(task: dict[str, Any], args: argparse.Namespace, run_dir: Path) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        meta = prepare_pr_repo(
            task, repos_root=REPOS_ROOT, workers=args.index_workers,
            index_timeout_sec=args.index_timeout_sec,
        )
    except Exception as exc:
        _append_jsonl(run_dir / "preparations.jsonl", {
            "task_id": task["task_id"], "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": time.perf_counter() - started,
            "index_timeout_sec": args.index_timeout_sec,
        })
        raise
    _append_jsonl(run_dir / "preparations.jsonl", {
        **meta, "status": "ok", "index_timeout_sec": args.index_timeout_sec,
    })
    return meta


async def run_benchmark(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    tasks = manifest["tasks"]
    if args.smoke:
        tasks = [t for t in tasks if t.get("is_smoke")]
    elif args.limit:
        tasks = tasks[: args.limit]
    if args.task_ids:
        wanted = set(args.task_ids.split(","))
        tasks = [t for t in tasks if t["task_id"] in wanted]

    run_dir = Path(args.out_dir)
    runs_path = run_dir / "runs.jsonl"
    grades_path = run_dir / "grades.jsonl"
    summary_path = run_dir / "analysis_summary.json"
    run_dir.mkdir(parents=True, exist_ok=True)

    existing_runs = _load_jsonl(runs_path)
    existing_grades = _load_jsonl(grades_path)
    if any(
        call.get("ok") and call.get("family") == "gita" and call.get("engine") != "indexed"
        for rec in existing_runs if rec.get("arm") == "git_gita"
        for call in rec.get("tool_calls", [])
    ):
        print(
            "[ERROR] Saved treatment calls lack indexed provenance; use a fresh output directory "
            "instead of mixing legacy and indexed experiments.", flush=True,
        )
        return 1
    done_runs = {(r["task_id"], r["arm"]) for r in existing_runs if r.get("status") == "ok"}
    done_grades = {(g["task_id"], g["arm"]) for g in existing_grades}

    gate_points = {int(x) for x in args.gates.split(",") if x.strip()} if args.gates else set()

    print(
        f"AACR-Bench v2 Paired Runner | tasks={len(tasks)} | model={args.model} ({args.effort}) | "
        f"judge={args.judge_model} ({args.judge_effort}) | gates={sorted(gate_points)} | out={run_dir}",
        flush=True,
    )

    prepared = {}
    for idx, task in enumerate(tasks):
        tid = task["task_id"]
        if not args.prepare_only and all(
            (tid, arm) in done_runs and (tid, arm) in done_grades for arm in ("git", "git_gita")
        ):
            continue
        print(f"[{idx + 1}/{len(tasks)}] Preparing {tid} (no model calls)...", flush=True)
        try:
            meta = _prepare_task(task, args, run_dir)
        except Exception as exc:
            print(f"  [ERROR] Preparation failed: {exc}", flush=True)
            if not args.prepare_only:
                summary = summarize_paired_results(existing_runs, existing_grades)
                summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            return 1
        prepared[tid] = meta
        print(f"  Ready: index={meta['index_s']}s, cached={meta['cached']}", flush=True)
    if args.prepare_only:
        return 0

    from copilot import CopilotClient

    async def _restart_client(old_client: Any | None) -> Any:
        if old_client is not None:
            try:
                await asyncio.wait_for(old_client.stop(), timeout=10.0)
            except Exception:
                pass
        new_client = CopilotClient()
        await asyncio.wait_for(new_client.start(), timeout=30.0)
        return new_client

    client = await _restart_client(None)
    prs_since_restart = 0
    try:
        for idx, task in enumerate(tasks):
            tid = task["task_id"]
            arms = ["git", "git_gita"] if (idx % 2 == 0) else ["git_gita", "git"]
            need_run = any((tid, a) not in done_runs for a in arms)
            need_grade = any((tid, a) not in done_grades for a in arms)

            if not need_run and not need_grade:
                print(f"[{idx + 1}/{len(tasks)}] {tid} — already completed & graded, skipping.", flush=True)
                continue

            if prs_since_restart >= 3:
                print("  [client] recycling CopilotClient after 3 PRs...", flush=True)
                client = await _restart_client(client)
                prs_since_restart = 0

            repo_meta = prepared[tid]
            print(
                f"  Repo ready: commits={repo_meta['commit_count']} (PR={repo_meta['pr_commit_count']}), "
                f"files={len(repo_meta['diff_files'])}, fetch={repo_meta['fetch_s']}s, "
                f"index={repo_meta['index_s']}s ({repo_meta['index_mb']}MB, cached={repo_meta['cached']})",
                flush=True,
            )

            for arm_pos, arm in enumerate(arms):
                if (tid, arm) in done_runs:
                    print(f"  [{arm}] already run, reusing.", flush=True)
                    continue
                print(f"  [{arm}] starting review (order={arm_pos})...", flush=True)
                rec = await run_single_review(
                    client,
                    task=task,
                    repo_meta=repo_meta,
                    arm=arm,
                    task_idx=idx,
                    arm_position=arm_pos,
                    model=args.model,
                    reasoning_effort=args.effort,
                    timeout_sec=args.timeout_sec,
                    max_tool_calls=args.max_tool_calls,
                )
                err_text = rec.get("error") or ""
                is_cli_crash = any(k in err_text for k in ("ProcessExitedError", "CLI process exited"))
                is_zero_turn_timeout = rec["turns"] == 0 and "TimeoutError" in err_text
                if rec["status"] == "error" and (is_cli_crash or is_zero_turn_timeout):
                    print(
                        f"  [{arm}] recoverable SDK error ({rec['wall_seconds']}s, turns={rec['turns']}: {err_text}); "
                        f"restarting CopilotClient and retrying once...",
                        flush=True,
                    )
                    client = await _restart_client(client)
                    prs_since_restart = 0
                    rec = await run_single_review(
                        client,
                        task=task,
                        repo_meta=repo_meta,
                        arm=arm,
                        task_idx=idx,
                        arm_position=arm_pos,
                        model=args.model,
                        reasoning_effort=args.effort,
                        timeout_sec=args.timeout_sec,
                        max_tool_calls=args.max_tool_calls,
                    )
                    if rec["status"] == "error" and any(
                        k in (rec.get("error") or "") for k in ("ProcessExitedError", "CLI process exited")
                    ):
                        # Ensure the next arm/PR never inherits a dead client process
                        client = await _restart_client(client)
                        prs_since_restart = 0
                _append_jsonl(runs_path, rec)
                existing_runs.append(rec)
                if rec["status"] == "ok":
                    done_runs.add((tid, arm))
                u = rec["usage"]
                unc = max(0, int(u.get("input_tokens") or 0) - int(u.get("cache_read_tokens") or 0))
                print(
                    f"  [{arm}] done status={rec['status']} comments={rec['comments_count']} ({rec['submit_mode']}) "
                    f"turns={rec['turns']} tools={rec['tool_calls_count']} uncached={unc} wall={rec['wall_seconds']}s",
                    flush=True,
                )

            # Grade both arms immediately with official blinded AACR-Bench v2 judge
            run_lookup = {(r["task_id"], r["arm"]): r for r in existing_runs if r.get("status") == "ok"}
            for arm in ("git", "git_gita"):
                if (tid, arm) in done_grades or (tid, arm) not in run_lookup:
                    continue
                r = run_lookup[(tid, arm)]
                g = None
                for judge_attempt in range(3):
                    try:
                        g = await evaluate_file_level_semantics(
                            task["comments"],
                            r["comments"],
                            client=client,
                            judge_model=args.judge_model,
                            judge_effort=args.judge_effort,
                        )
                        break
                    except Exception as exc:
                        if judge_attempt >= 2:
                            raise
                        print(
                            f"  [grade {arm}] judge error ({type(exc).__name__}: {exc}); "
                            f"restarting CopilotClient and retrying ({judge_attempt + 1}/2)...",
                            flush=True,
                        )
                        client = await _restart_client(client)
                        prs_since_restart = 0
                assert g is not None
                grade_rec = {
                    "task_id": tid,
                    "arm": arm,
                    "language": task["language"],
                    "max_context_level": task["max_context_level"],
                    "judge_model": args.judge_model,
                    "judge_effort": args.judge_effort,
                    **g,
                }
                _append_jsonl(grades_path, grade_rec)
                existing_grades.append(grade_rec)
                done_grades.add((tid, arm))
                print(
                    f"  [grade {arm}] P={g['precision']*100:.1f}% R={g['recall']*100:.1f}% "
                    f"F1={g['balanced_score']*100:.1f}% (matched {g['matched_file_semantic_notes']}/{g['expected_notes']}, "
                    f"gen={g['generated_notes']}, judge_calls={g['judge_calls']})",
                    flush=True,
                )

            prs_since_restart += 1

            # Update running summary after every PR
            summary = summarize_paired_results(existing_runs, existing_grades)
            summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            n_paired = summary.get("paired_count", 0)
            _print_scoreboard(summary, header=f"RUNNING SCOREBOARD after {tid}")

            # Check early-stop gates
            if n_paired in gate_points:
                stop, msg = _check_early_stop_gate(summary, n_paired)
                print(f"\n>>> {msg}", flush=True)
                if stop:
                    print(">>> Stopping benchmark early per midway quality/efficiency gate.", flush=True)
                    return 2
    finally:
        try:
            await asyncio.wait_for(client.stop(), timeout=10.0)
        except Exception:
            pass

    summary = summarize_paired_results(existing_runs, existing_grades)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    _print_scoreboard(summary, header="FINAL SCOREBOARD")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Run paired AACR-Bench v2 benchmark (git vs git_gita).")
    ap.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    ap.add_argument("--out-dir", default=str(RESULTS_ROOT))
    ap.add_argument("--smoke", action="store_true", help="Run only the 3-PR stratified smoke subset.")
    ap.add_argument("--limit", type=int, default=0, help="Cap number of PRs from manifest.")
    ap.add_argument("--task-ids", default="", help="Comma-separated specific task IDs to run.")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--effort", default=DEFAULT_EFFORT)
    ap.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
    ap.add_argument("--judge-effort", default=DEFAULT_JUDGE_EFFORT)
    ap.add_argument("--timeout-sec", type=int, default=DEFAULT_TIMEOUT_SEC)
    ap.add_argument("--max-tool-calls", type=int, default=DEFAULT_MAX_TOOL_CALLS)
    ap.add_argument("--index-workers", type=int, default=8)
    ap.add_argument("--index-timeout-sec", type=int, default=900, help="Cold-index preparation deadline; recorded separately from review latency.")
    ap.add_argument("--prepare-only", action="store_true", help="Prepare selected repositories without starting any model sessions.")
    ap.add_argument("--gates", default="10,20", help="Comma-separated paired-count checkpoints for early-stop gate.")
    args = ap.parse_args()
    return asyncio.run(run_benchmark(args))


if __name__ == "__main__":
    raise SystemExit(main())
