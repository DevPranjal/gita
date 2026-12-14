"""Paper-grade paired SWE-bench Verified pass@1 benchmark runner.

Evaluates the exact shipped `gita` (Schema v4 + 6-tool compact plain-text MCP)
against a standard `git` baseline on the frozen 50-task stratified SWE-bench
Verified manifest using GitHub Copilot SDK (`gpt-6.1-sol`,
`reasoning_effort="medium"`).

Design safeguards for paper rigor:
  - Alternating arm execution order (`task_idx % 2`) removes API time-of-day bias.
  - Strict zero-leakage verification on both the host `gita` index AND the
    container `/testbed` git state before every trial.
  - Identical base tools (`read_file`, `edit_file`, `create_file`, `search_code`,
    `list_files`, `run_tests`, `git_diff`, `git_log`, `git_show_commit`,
    `git_blame`) and budgets on both arms; treatment adds ONLY the 6 shipped
    `gita_*` MCP tools.
  - Official `swebench 5.0.2` Docker container pass@1 grading runs immediately
    after both arms finish a task, then prunes that task's Docker image so local
    disk usage stays bounded (<5 GB peak).
  - Append-only crash-resumable artifacts in `$GITA_PAPER_BENCH_DIR`
    (defaults to `evals/runs/paper_swebench/`):
      - `runs.jsonl`             (full per-trial telemetry, tool audit, patch)
      - `grades.jsonl`           (official SWE-bench Verified F2P/P2P verdicts)
      - `predictions_git.jsonl`  (standard SWE-bench submission format)
      - `predictions_gita.jsonl` (standard SWE-bench submission format)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from docker_env import TaskSandbox, ensure_image, get_docker_client, remove_image
from grader import GRADES_PATH, RUNS_PATH, analyze_results, grade_patch
from tasks import (
    PAPER_DATA_ROOT,
    SMOKE_TASK_ID,
    build_manifest,
    ensure_gita_index,
    ensure_repo,
)
from tools_adapter import ToolAuditLog, build_tools

PREDICTIONS_GIT_PATH = PAPER_DATA_ROOT / "predictions_git.jsonl"
PREDICTIONS_GITA_PATH = PAPER_DATA_ROOT / "predictions_gita.jsonl"

DEFAULT_MODEL = "gpt-6.1-sol"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT_SEC = 420
DEFAULT_MAX_TOOL_CALLS = 60

BASE_SYSTEM_PROMPT = """You are an experienced software engineer fixing a real bug in an open-source Python repository.

Your goal is to produce a clean, minimal, complete patch in the working tree that fixes the issue without breaking existing tests.

Rules:
- Edit the repository files directly using `edit_file` (or `create_file` when a new file is needed).
- Do NOT leave temporary debug files behind in the repository.
- Always verify your fix with `run_tests` on the relevant test modules before finishing (and a quick reproduction script if helpful).
- Check for cross-file callers, sibling implementations, or shared utilities that must stay consistent with your change.
- When you are done and tests pass, reply with a concise 2-4 sentence summary of the root cause and the files you modified."""

GIT_ARM_GUIDANCE = """

Workflow guidance:
- Use `search_code`, `list_files`, and `read_file` to locate the buggy code and related tests.
- Use `git_log`, `git_show_commit`, and `git_blame` when historical context or co-changed files help clarify invariants.
- Use `git_diff` before finishing to review your complete patch."""

GITA_ARM_GUIDANCE = """

Workflow guidance (gita MCP installed):
- Use `search_code` or `list_files` to find candidate symbols, then call `gita_context` once per key symbol to get its line-numbered source, recent commits, churn risk, and historically co-changed siblings/tests in one shot (no need to re-read those lines with `read_file`).
- Use `gita_related` to find co-changed files/tests and `gita_entity(path=...)` to outline a file's symbols with line spans.
- After making your initial edits, call `gita_impact` once to check whether any historically coupled sibling functions, files, or tests were missed, and use `gita_diff` / `gita_show` to verify your patch semantically before finishing."""


def _build_system_prompt(arm: str) -> str:
    return BASE_SYSTEM_PROMPT + (GITA_ARM_GUIDANCE if arm == "git_gita" else GIT_ARM_GUIDANCE)


def _build_user_prompt(task: dict[str, Any]) -> str:
    statement = (task.get("problem_statement") or "").strip()
    if len(statement) > 12_000:
        statement = statement[:12_000] + "\n... [issue description truncated]"
    return (
        f"Repository: {task['repo']}\n"
        f"Base commit: {task['base_commit']}\n"
        f"Instance ID: {task['task_id']}\n\n"
        f"## Issue description\n\n{statement}\n\n"
        "Investigate the codebase, apply the fix directly to the repository files, "
        "verify with `run_tests`, and then briefly summarize your fix."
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
        days = int(m.group(1) or 0)
        hours = int(m.group(2))
        mins = int(m.group(3))
        secs = float(m.group(4))
        return ((days * 86400) + (hours * 3600) + (mins * 60) + secs) * 1000.0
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


def _load_completed_runs(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    done: dict[tuple[str, str], dict[str, Any]] = {}
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if rec.get("status") in ("ok", "timeout_with_patch"):
                done[(rec["task_id"], rec["arm"])] = rec
        except json.JSONDecodeError:
            continue
    return done


def _load_completed_grades(path: Path) -> set[tuple[str, str]]:
    done: set[tuple[str, str]] = set()
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            done.add((rec["task_id"], rec["arm"]))
        except json.JSONDecodeError:
            continue
    return done


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, default=str) + "\n")


async def run_single_trial(
    client,
    *,
    task: dict[str, Any],
    arm: str,
    repo_dir: Path,
    scope: str | None,
    docker_client,
    task_idx: int = 0,
    arm_position: int = 0,
    model: str = DEFAULT_MODEL,
    reasoning_effort: str = DEFAULT_EFFORT,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
) -> dict[str, Any]:
    """Run one fully isolated end-to-end SWE-bench Verified fixing trial."""
    from copilot import PermissionHandler

    tmp_dir = tempfile.mkdtemp(prefix=f"gita_paper_{arm}_")
    audit = ToolAuditLog()
    sys_prompt = _build_system_prompt(arm)
    user_prompt = _build_user_prompt(task)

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
    sdk_tool_events = 0
    turn_count = 0

    def on_event(event: Any) -> None:
        nonlocal usage_snapshot, sdk_tool_result_tokens, sdk_tool_events, turn_count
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
            sdk_tool_events += 1
            tt = data.get("toolTelemetry") or data.get("tool_telemetry") or {}
            metrics = tt.get("metrics") or {}
            sdk_tool_result_tokens += int(metrics.get("result_token_count") or 0)

    raw_response = ""
    model_patch = ""
    status = "ok"
    error_msg: str | None = None
    t0 = time.perf_counter()

    with TaskSandbox(task=task, repo_dir=repo_dir, arm=arm, client=docker_client) as sandbox:
        tools, tool_names = build_tools(
            arm=arm,
            sandbox=sandbox,
            base_commit=task["base_commit"],
            scope=scope,
            audit=audit,
            max_tool_calls=max_tool_calls,
        )

        session = await client.create_session(
            model=model,
            reasoning_effort=reasoning_effort,
            tools=tools,
            available_tools=tool_names,
            on_permission_request=PermissionHandler.approve_all,
            skip_custom_instructions=True,
            enable_config_discovery=False,
            enable_skills=False,
            enable_session_store=False,
            config_directory=tmp_dir,
            working_directory=tmp_dir,
            mcp_servers={},
            system_message={"mode": "replace", "content": sys_prompt},
        )
        session.on(on_event)

        try:
            res = await session.send_and_wait(user_prompt, timeout=timeout_sec)
            raw_response = (getattr(getattr(res, "data", None), "content", None) or "").strip()
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            status = "error"
        finally:
            try:
                model_patch = sandbox.extract_patch()
            except Exception as exc:
                error_msg = (error_msg + f" | extract_patch: {exc}") if error_msg else f"extract_patch: {exc}"
            if status == "error" and model_patch.strip():
                status = "timeout_with_patch"
            try:
                await session.disconnect()
            except Exception:
                pass

    wall_clock_sec = round(time.perf_counter() - t0, 2)

    if usage_snapshot:
        u = usage_snapshot.get("usage") or {}
        req = usage_snapshot.get("requests") or {}
        telemetry = {
            "input_tokens": int(u.get("inputTokens") or 0),
            "output_tokens": int(u.get("outputTokens") or 0),
            "cache_read_tokens": int(u.get("cacheReadTokens") or 0),
            "cache_write_tokens": int(u.get("cacheWriteTokens") or 0),
            "reasoning_tokens": int(u.get("reasoningTokens") or 0),
            "requests_count": int(req.get("count") or fallback_usage["requests_count"]),
            "requests_cost": float(req.get("cost") or fallback_usage["requests_cost"]),
            "total_api_duration_ms": float(usage_snapshot.get("totalApiDurationMs") or fallback_usage["total_api_duration_ms"]),
            "total_nano_aiu": int(usage_snapshot.get("totalNanoAiu") or 0),
            "source": "session.usage_checkpoint",
        }
    else:
        telemetry = {**fallback_usage, "total_nano_aiu": 0, "source": "assistant.usage"}

    by_tool: dict[str, int] = {}
    by_tool_tokens: dict[str, int] = {}
    by_tool_ms: dict[str, float] = {}
    gita_calls = 0
    git_calls = 0
    base_calls = 0
    tool_errors = 0
    total_tool_tokens = 0
    total_tool_ms = 0.0
    gita_tool_ms = 0.0
    test_tool_ms = 0.0
    first_edit_call_idx: int | None = None
    first_test_call_idx: int | None = None
    for c_idx, c in enumerate(audit.calls):
        tn = c["tool"]
        ms = float(c.get("elapsed_ms") or 0.0)
        by_tool[tn] = by_tool.get(tn, 0) + 1
        by_tool_tokens[tn] = by_tool_tokens.get(tn, 0) + int(c["output_tokens"])
        by_tool_ms[tn] = round(by_tool_ms.get(tn, 0.0) + ms, 1)
        total_tool_tokens += int(c["output_tokens"])
        total_tool_ms += ms
        if c["family"] == "gita":
            gita_calls += 1
            gita_tool_ms += ms
        elif c["family"] == "git":
            git_calls += 1
        else:
            base_calls += 1
        if tn == "run_tests":
            test_tool_ms += ms
            if first_test_call_idx is None:
                first_test_call_idx = c_idx
        if tn in ("edit_file", "create_file") and first_edit_call_idx is None:
            first_edit_call_idx = c_idx
        if not c["ok"]:
            tool_errors += 1

    return {
        "task_id": task["task_id"],
        "task_idx": task_idx,
        "arm_position": arm_position,
        "repo": task["repo"],
        "edit_scope": task["edit_scope"],
        "cohort": task["cohort"],
        "difficulty": task["difficulty"],
        "arm": arm,
        "model": model,
        "reasoning_effort": reasoning_effort,
        "status": status,
        "error": error_msg,
        "wall_clock_sec": wall_clock_sec,
        "turns": turn_count,
        "tool_calls_total": len(audit.calls),
        "tool_calls_base": base_calls,
        "tool_calls_git": git_calls,
        "tool_calls_gita": gita_calls,
        "tool_errors": tool_errors,
        "tool_output_tokens": total_tool_tokens,
        "tool_total_ms": round(total_tool_ms, 1),
        "gita_total_ms": round(gita_tool_ms, 1),
        "test_total_ms": round(test_tool_ms, 1),
        "first_edit_call_idx": first_edit_call_idx,
        "first_test_call_idx": first_test_call_idx,
        "sdk_tool_result_tokens": sdk_tool_result_tokens,
        "sdk_tool_events": sdk_tool_events,
        "by_tool": by_tool,
        "by_tool_tokens": by_tool_tokens,
        "by_tool_ms": by_tool_ms,
        "telemetry": telemetry,
        "patch_chars": len(model_patch),
        "patch_lines": len(model_patch.splitlines()),
        "model_patch": model_patch,
        "final_summary": raw_response[:2000],
        "tool_trace": audit.calls,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _select_tasks(manifest: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    tasks = list(manifest["tasks"])
    if args.smoke:
        tasks = [t for t in tasks if t["task_id"] == SMOKE_TASK_ID]
    elif args.tasks:
        wanted = {x.strip() for x in args.tasks.split(",") if x.strip()}
        tasks = [t for t in tasks if t["task_id"] in wanted]
    if args.repo:
        tasks = [t for t in tasks if args.repo.lower() in t["repo"].lower()]
    if args.limit and args.limit > 0:
        tasks = tasks[:args.limit]
    return tasks


async def _run_benchmark(args: argparse.Namespace) -> None:
    manifest = build_manifest(force=False)
    tasks = _select_tasks(manifest, args)
    if not tasks:
        print("No tasks matched filters.")
        return

    completed_runs = _load_completed_runs(RUNS_PATH)
    completed_grades = _load_completed_grades(GRADES_PATH)
    docker_client = get_docker_client()

    if args.dry_run:
        print(f"DRY RUN (0 LLM calls): {len(tasks)} task(s), model={args.model}, effort={args.effort}")
        for idx, t in enumerate(tasks):
            order = ("git", "git_gita") if idx % 2 == 0 else ("git_gita", "git")
            done_flags = [
                f"{arm}={'DONE' if (t['task_id'], arm) in completed_runs else 'pending'}"
                f"/grade={'DONE' if (t['task_id'], arm) in completed_grades else 'pending'}"
                for arm in order
            ]
            print(f"  [{idx + 1:02d}/{len(tasks):02d}] {t['task_id']} ({t['edit_scope']}, {t['difficulty']}) -> {' | '.join(done_flags)}")
        return

    from copilot import CopilotClient

    copilot_client = CopilotClient()
    await copilot_client.start()
    try:
        for idx, task in enumerate(tasks):
            tid = task["task_id"]
            arm_order = ("git", "git_gita") if idx % 2 == 0 else ("git_gita", "git")
            arms_needed = [a for a in arm_order if (tid, a) not in completed_runs]
            grades_needed = [a for a in arm_order if (tid, a) not in completed_grades]

            if not arms_needed and not grades_needed:
                print(f"[{idx + 1:02d}/{len(tasks):02d}] {tid}: both arms & grades already complete (skipping)")
                continue

            print(f"\n[{idx + 1:02d}/{len(tasks):02d}] === {tid} ({task['repo']} | {task['edit_scope']} | {task['difficulty']}) ===")
            repo_dir = ensure_repo(task["repo"], [task["base_commit"]])
            idx_info = ensure_gita_index(task, repo_dir, verify=True)
            scope = idx_info["scope"]
            pulled, pull_s = ensure_image(docker_client, task["image"])
            if pulled:
                print(f"  Pulled image {task['image']} in {pull_s}s")

            # 1. Run any pending arms (alternating order)
            for arm_pos, arm in enumerate(arm_order):
                if (tid, arm) in completed_runs:
                    print(f"  [{arm}] already completed (reusing)")
                    continue
                print(f"  [{arm}] running {args.model} ({args.effort})...", flush=True)
                rec = await run_single_trial(
                    copilot_client,
                    task=task,
                    arm=arm,
                    repo_dir=repo_dir,
                    scope=scope if arm == "git_gita" else None,
                    docker_client=docker_client,
                    task_idx=idx,
                    arm_position=arm_pos,
                    model=args.model,
                    reasoning_effort=args.effort,
                    timeout_sec=args.timeout,
                    max_tool_calls=args.max_tool_calls,
                )
                _append_jsonl(RUNS_PATH, rec)
                completed_runs[(tid, arm)] = rec

                pred_path = PREDICTIONS_GITA_PATH if arm == "git_gita" else PREDICTIONS_GIT_PATH
                _append_jsonl(
                    pred_path,
                    {
                        "instance_id": tid,
                        "model_name_or_path": f"{args.model}_{arm}",
                        "model_patch": rec["model_patch"],
                    },
                )
                tel = rec["telemetry"]
                uncached = max(0, tel["input_tokens"] - tel["cache_read_tokens"])
                print(
                    f"  [{arm}] status={rec['status']} turns={rec['turns']} calls={rec['tool_calls_total']} "
                    f"(gita={rec['tool_calls_gita']}) uncached_in={uncached:,} out={tel['output_tokens']:,} "
                    f"patch_lines={rec['patch_lines']} wall={rec['wall_clock_sec']}s",
                    flush=True,
                )

            # 2. Immediately grade both arms in official SWE-bench Verified containers
            #    while the task's Docker image is already cached locally!
            for arm in arm_order:
                if (tid, arm) in completed_grades:
                    continue
                rec = completed_runs.get((tid, arm))
                if not rec:
                    continue
                print(f"  [grade:{arm}] running official SWE-bench Verified container...", flush=True)
                g = grade_patch(
                    task,
                    rec.get("model_patch", ""),
                    model_name=f"{args.model}_{arm}",
                    run_id=f"paper_{arm}",
                    client=docker_client,
                    timeout=300,
                )
                g["arm"] = arm
                _append_jsonl(GRADES_PATH, g)
                completed_grades.add((tid, arm))
                print(
                    f"  [grade:{arm}] resolved={g['resolved']} applied={g['patch_applied']} "
                    f"F2P={g['f2p_passed']}/{g['f2p_total']} P2P={g['p2p_passed']}/{g['p2p_total']} ({g['elapsed_sec']}s)",
                    flush=True,
                )

            # 3. Prune this task's Docker image immediately after both arms are graded
            #    so local disk usage stays under ~5 GB peak!
            if not args.no_prune:
                if remove_image(docker_client, task["image"]):
                    print(f"  Pruned image {task['image']} to keep disk free", flush=True)

            # 4. Update live paper analysis summary after every completed task
            try:
                live_summary = analyze_results()
                (PAPER_DATA_ROOT / "analysis_summary.json").write_text(
                    json.dumps(live_summary, indent=2), encoding="utf-8"
                )
                ov = live_summary.get("overall") or {}
                if ov.get("n"):
                    print(
                        f"  [running total n={ov['n']}/{len(tasks)}] "
                        f"git={ov['git']['resolved']}/{ov['n']} ({ov['git']['pass_at_1']*100:.1f}%) | "
                        f"git_gita={ov['git_gita']['resolved']}/{ov['n']} ({ov['git_gita']['pass_at_1']*100:.1f}%) | "
                        f"delta={ov['delta_pass_at_1']*100:+.1f}pp (p={ov['mcnemar']['p_value']})",
                        flush=True,
                    )
            except Exception as exc:
                print(f"  [warn] live summary update failed: {exc}", flush=True)

    finally:
        await copilot_client.stop()

    summary = analyze_results()
    print("\n=== Running Summary ===")
    print(json.dumps(summary, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper-grade SWE-bench Verified pass@1 paired runner.")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--effort", default=DEFAULT_EFFORT)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC)
    parser.add_argument("--max-tool-calls", type=int, default=DEFAULT_MAX_TOOL_CALLS)
    parser.add_argument("--smoke", action="store_true", help=f"Run only the smoke task ({SMOKE_TASK_ID}).")
    parser.add_argument("--tasks", default="", help="Comma-separated list of instance IDs.")
    parser.add_argument("--repo", default="", help="Substring filter on repository slug.")
    parser.add_argument("--limit", type=int, default=0, help="Run at most N tasks.")
    parser.add_argument("--no-prune", action="store_true", help="Do not delete each task's Docker image after grading.")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without making any LLM or Docker calls.")
    args = parser.parse_args()
    asyncio.run(_run_benchmark(args))


if __name__ == "__main__":
    main()
