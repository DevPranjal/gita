"""Ablation study runner for AACR-Bench v2 on `claude-opus-5.5` (`medium`).

Evaluates two orthogonal ablation arms on the 20 Large PRs (`change_line_count > 134`)
from `manifest_v2_40.json` to form a clean 4-step causal decomposition ladder alongside
the existing `git` and `git_gita` runs:

  0. `git`              (existing) — Raw Git baseline (9 tools)
  1. `git_numbered`     (ablation) — Raw Git + 1-based head line numbering on `git_diff`
  2. `gita_patch_only`  (ablation) — Indexed AST entity diff + noise filtering + budgeted
                                     hunk ranking + line numbering ONLY (`gita_diff(patch=True)`
                                     + `gita_show`; strips headline/interface summary, commit
                                     summary, unmodified-caller alerts, orphan alerts, and
                                     auxiliary lineage/co-change index tools)
  3. `git_gita`         (existing) — Full Indexed Gita MCP suite (10 tools)

Protocol matches `runner.py` identically:
- Alternating arm order (`idx % 2`) between `git_numbered` and `gita_patch_only`
- Reuses exact cached zero-leakage Schema v4 SQLite indexes (`prepare_pr_repo`)
- Blinded official AACR-Bench v2 file-level semantic judge (`gpt-6.1-sol`, `low`)
- Crash-resumable append-only JSONL under `--out-dir`
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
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
)
from runner import (
    DEFAULT_MAX_TOOL_CALLS,
    DEFAULT_TIMEOUT_SEC,
    _append_jsonl,
    _load_jsonl,
    run_single_review,
)
from tasks import (
    BENCH_ROOT,
    DEFAULT_MANIFEST,
    REPOS_ROOT,
    load_manifest,
    prepare_pr_repo,
)

DEFAULT_ABLATION_OUT = BENCH_ROOT / "results_opus55_ablations"
DEFAULT_BASE_OPUS_DIR = Path(
    os.environ.get("GITA_AACR_BASE_RESULTS", str(BENCH_ROOT / "results_opus55_medium"))
)
ABLATION_ARMS = ("git_numbered", "gita_patch_only")
ALL_LADDER_ARMS = ("git", "git_numbered", "gita_patch_only", "git_gita")


def _wilcoxon_p(xs: list[float], ys: list[float]) -> float | None:
    try:
        from scipy.stats import wilcoxon

        diffs = [y - x for x, y in zip(xs, ys)]
        if all(abs(d) < 1e-12 for d in diffs):
            return 1.0
        return float(wilcoxon(diffs, zero_method="wilcox", alternative="two-sided").pvalue)
    except Exception:
        return None


def _uncached(run: dict[str, Any]) -> int:
    u = run.get("usage") or {}
    return max(0, int(u.get("input_tokens") or 0) - int(u.get("cache_read_tokens") or 0))


def _billing(run: dict[str, Any]) -> float:
    u = run.get("usage") or {}
    unc = _uncached(run)
    cr = int(u.get("cache_read_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    return 1.0 * unc + 0.1 * cr + 4.0 * out


def _llm_sec(run: dict[str, Any]) -> float:
    return float(run.get("wall_seconds") or 0.0) - float(run.get("tool_time_ms") or 0.0) / 1000.0


def summarize_ablation_ladder(
    base_dir: Path,
    ablation_dir: Path,
    task_ids: list[str],
) -> dict[str, Any]:
    """Compute a unified 4-arm ablation ladder over the exact same `task_ids`."""
    all_runs: dict[tuple[str, str], dict[str, Any]] = {}
    all_grades: dict[tuple[str, str], dict[str, Any]] = {}

    for src in (base_dir, ablation_dir):
        for r in _load_jsonl(src / "runs.jsonl"):
            if r.get("status") == "ok" and r["task_id"] in task_ids:
                all_runs[(r["task_id"], r["arm"])] = r
        for g in _load_jsonl(src / "grades.jsonl"):
            if g["task_id"] in task_ids:
                all_grades[(g["task_id"], g["arm"])] = g

    complete_tids = [
        tid
        for tid in task_ids
        if all((tid, a) in all_runs and (tid, a) in all_grades for a in ALL_LADDER_ARMS)
    ]

    arms_summary: dict[str, Any] = {}
    for arm in ALL_LADDER_ARMS:
        tids = [tid for tid in task_ids if (tid, arm) in all_runs and (tid, arm) in all_grades]
        if not tids:
            continue
        rs = [all_runs[(t, arm)] for t in tids]
        gs = [all_grades[(t, arm)] for t in tids]
        exp = sum(int(g.get("expected_notes") or 0) for g in gs)
        gen = sum(int(g.get("generated_notes") or 0) for g in gs)
        m_gt = sum(int(g.get("matched_file_semantic_notes") or 0) for g in gs)
        m_gen = sum(int(g.get("matched_generated_notes") or 0) for g in gs)
        micro_p = (m_gen / gen) if gen else 0.0
        micro_r = (m_gt / exp) if exp else 0.0
        micro_f1 = (2 * micro_p * micro_r / (micro_p + micro_r)) if (micro_p + micro_r) else 0.0

        macro_p = sum(float(g.get("precision") or 0.0) for g in gs) / len(gs)
        macro_r = sum(float(g.get("recall") or 0.0) for g in gs) / len(gs)
        macro_f1 = sum(float(g.get("balanced_score") or 0.0) for g in gs) / len(gs)

        mean_unc = sum(_uncached(r) for r in rs) / len(rs)
        mean_bill = sum(_billing(r) for r in rs) / len(rs)
        mean_tool_tok = sum(int(r.get("tool_output_tokens") or 0) for r in rs) / len(rs)
        mean_out = sum(int((r.get("usage") or {}).get("output_tokens") or 0) for r in rs) / len(rs)
        mean_wall = sum(float(r.get("wall_seconds") or 0.0) for r in rs) / len(rs)
        mean_llm = sum(_llm_sec(r) for r in rs) / len(rs)
        mean_tool_s = sum(float(r.get("tool_time_ms") or 0.0) / 1000.0 for r in rs) / len(rs)
        mean_turns = sum(int(r.get("turns") or 0) for r in rs) / len(rs)

        diff_tok = sum(
            sum(c.get("output_tokens", 0) for c in r.get("tool_calls", []) if c.get("tool") in ("git_diff", "gita_diff"))
            for r in rs
        ) / len(rs)
        read_tok = sum(
            sum(c.get("output_tokens", 0) for c in r.get("tool_calls", []) if c.get("tool") == "read_file")
            for r in rs
        ) / len(rs)
        search_tok = sum(
            sum(c.get("output_tokens", 0) for c in r.get("tool_calls", []) if c.get("tool") == "search_code")
            for r in rs
        ) / len(rs)

        f1_per_10k = (micro_f1 / (mean_unc / 10_000.0)) if mean_unc > 0 else 0.0
        indexed_ok = sum(
            1
            for r in rs
            for c in r.get("tool_calls", [])
            if c.get("family") == "gita" and c.get("ok") and c.get("engine") == "indexed"
        )
        gita_ok = sum(
            1
            for r in rs
            for c in r.get("tool_calls", [])
            if c.get("family") == "gita" and c.get("ok")
        )

        arms_summary[arm] = {
            "n": len(tids),
            "expected_notes": exp,
            "generated_notes": gen,
            "matched_file_semantic_notes": m_gt,
            "matched_generated_notes": m_gen,
            "micro_precision": round(micro_p, 6),
            "micro_recall": round(micro_r, 6),
            "micro_f1": round(micro_f1, 6),
            "macro_precision": round(macro_p, 6),
            "macro_recall": round(macro_r, 6),
            "macro_f1": round(macro_f1, 6),
            "mean_uncached_input_tokens": round(mean_unc, 1),
            "mean_billing_tokens": round(mean_bill, 1),
            "mean_tool_output_tokens": round(mean_tool_tok, 1),
            "mean_output_tokens": round(mean_out, 1),
            "mean_diff_tool_tokens": round(diff_tok, 1),
            "mean_read_file_tokens": round(read_tok, 1),
            "mean_search_code_tokens": round(search_tok, 1),
            "mean_wall_seconds": round(mean_wall, 2),
            "mean_llm_seconds": round(mean_llm, 2),
            "mean_tool_seconds": round(mean_tool_s, 2),
            "mean_turns": round(mean_turns, 2),
            "f1_per_10k_uncached": round(f1_per_10k, 4),
            "indexed_gita_calls": indexed_ok,
            "total_ok_gita_calls": gita_ok,
        }

    pairwise_vs_git: dict[str, Any] = {}
    if complete_tids:
        for arm in ("git_numbered", "gita_patch_only", "git_gita"):
            f0 = [float(all_grades[(t, "git")]["balanced_score"]) for t in complete_tids]
            f1 = [float(all_grades[(t, arm)]["balanced_score"]) for t in complete_tids]
            u0 = [float(_uncached(all_runs[(t, "git")])) for t in complete_tids]
            u1 = [float(_uncached(all_runs[(t, arm)])) for t in complete_tids]
            b0 = [float(_billing(all_runs[(t, "git")])) for t in complete_tids]
            b1 = [float(_billing(all_runs[(t, arm)])) for t in complete_tids]
            l0 = [_llm_sec(all_runs[(t, "git")]) for t in complete_tids]
            l1 = [_llm_sec(all_runs[(t, arm)]) for t in complete_tids]

            wins_f1 = sum(1 for a, b in zip(f0, f1) if b > a + 1e-9)
            ties_f1 = sum(1 for a, b in zip(f0, f1) if abs(b - a) <= 1e-9)
            loss_f1 = sum(1 for a, b in zip(f0, f1) if b < a - 1e-9)
            saved_tok = sum(1 for a, b in zip(u0, u1) if b < a)

            pairwise_vs_git[arm] = {
                "n": len(complete_tids),
                "macro_f1_pp": round((sum(f1) - sum(f0)) / len(complete_tids) * 100.0, 2),
                "macro_f1_p": _wilcoxon_p(f0, f1),
                "macro_f1_wtl": f"{wins_f1}W/{ties_f1}T/{loss_f1}L",
                "uncached_pct": round((sum(u1) - sum(u0)) / sum(u0) * 100.0, 2) if sum(u0) else 0.0,
                "uncached_p": _wilcoxon_p(u0, u1),
                "uncached_saved_count": f"{saved_tok}/{len(complete_tids)}",
                "billing_pct": round((sum(b1) - sum(b0)) / sum(b0) * 100.0, 2) if sum(b0) else 0.0,
                "billing_p": _wilcoxon_p(b0, b1),
                "llm_time_pct": round((sum(l1) - sum(l0)) / sum(l0) * 100.0, 2) if sum(l0) else 0.0,
                "llm_time_p": _wilcoxon_p(l0, l1),
            }

    return {
        "target_task_count": len(task_ids),
        "complete_4arm_count": len(complete_tids),
        "task_ids": task_ids,
        "arms": arms_summary,
        "pairwise_vs_git": pairwise_vs_git,
    }


def _print_ladder(summary: dict[str, Any]) -> None:
    print(
        f"\n================ OPUS 5.5 ABLATION LADDER (complete 4-arm n={summary['complete_4arm_count']}/{summary['target_task_count']}) ================",
        flush=True,
    )
    print(
        f"  {'Arm':<16s} | {'n':>2s} | {'MicF1':>6s} | {'MicP':>6s} | {'MicR':>6s} | {'MacF1':>6s} | {'UncTok':>7s} | {'DiffT':>6s} | {'SrchT':>6s} | {'Wall':>5s} | {'F1/10k':>6s}",
        flush=True,
    )
    print("  " + "-" * 106, flush=True)
    for arm in ALL_LADDER_ARMS:
        a = summary["arms"].get(arm)
        if not a:
            continue
        print(
            f"  {arm:<16s} | {a['n']:2d} | {a['micro_f1']*100:5.2f}% | {a['micro_precision']*100:5.2f}% | "
            f"{a['micro_recall']*100:5.2f}% | {a['macro_f1']*100:5.2f}% | {a['mean_uncached_input_tokens']:7.0f} | "
            f"{a['mean_diff_tool_tokens']:6.0f} | {a['mean_search_code_tokens']:6.0f} | {a['mean_wall_seconds']:4.1f}s | {a['f1_per_10k_uncached']:6.4f}",
            flush=True,
        )
    if summary.get("pairwise_vs_git"):
        print("\n  Deltas vs `git` (paired over complete 4-arm PRs):", flush=True)
        for arm, d in summary["pairwise_vs_git"].items():
            pf = f"{d['macro_f1_p']:.4f}" if d["macro_f1_p"] is not None else "n/a"
            pu = f"{d['uncached_p']:.4f}" if d["uncached_p"] is not None else "n/a"
            print(
                f"    {arm:<16s}: MacF1 {d['macro_f1_pp']:+6.2f} pp ({d['macro_f1_wtl']}, p={pf}) | "
                f"Uncached {d['uncached_pct']:+6.2f}% ({d['uncached_saved_count']}, p={pu}) | "
                f"Billing {d['billing_pct']:+6.2f}% | LLM {d['llm_time_pct']:+6.2f}%",
                flush=True,
            )
    print("=" * 110, flush=True)


async def run_ablations(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    tasks = [t for t in manifest["tasks"] if int(t.get("change_line_count") or 0) > args.min_loc]
    if args.limit:
        tasks = tasks[: args.limit]
    if args.task_ids:
        wanted = set(args.task_ids.split(","))
        tasks = [t for t in manifest["tasks"] if t["task_id"] in wanted]

    run_dir = Path(args.out_dir)
    runs_path = run_dir / "runs.jsonl"
    grades_path = run_dir / "grades.jsonl"
    summary_path = run_dir / "ablation_summary.json"
    run_dir.mkdir(parents=True, exist_ok=True)

    existing_runs = _load_jsonl(runs_path)
    existing_grades = _load_jsonl(grades_path)
    done_runs = {(r["task_id"], r["arm"]) for r in existing_runs if r.get("status") == "ok"}
    done_grades = {(g["task_id"], g["arm"]) for g in existing_grades}

    arms_to_run = tuple(a.strip() for a in args.arms.split(",") if a.strip())
    task_ids = [t["task_id"] for t in tasks]

    print(
        f"AACR-Bench v2 Ablation Runner | tasks={len(tasks)} (LOC>{args.min_loc}) | "
        f"arms={arms_to_run} | model={args.model} ({args.effort}) | "
        f"judge={args.judge_model} ({args.judge_effort}) | out={run_dir}",
        flush=True,
    )

    prepared: dict[str, dict[str, Any]] = {}
    for idx, task in enumerate(tasks):
        tid = task["task_id"]
        if all((tid, arm) in done_runs and (tid, arm) in done_grades for arm in arms_to_run):
            continue
        meta = prepare_pr_repo(
            task,
            repos_root=REPOS_ROOT,
            workers=args.index_workers,
            index_timeout_sec=args.index_timeout_sec,
        )
        prepared[tid] = meta
        print(f"  [prep {idx+1}/{len(tasks)}] {tid} ready (cached={meta['cached']}, index={meta['index_s']}s)", flush=True)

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
            ordered_arms = list(arms_to_run) if (idx % 2 == 0) else list(reversed(arms_to_run))
            need_run = any((tid, a) not in done_runs for a in ordered_arms)
            need_grade = any((tid, a) not in done_grades for a in ordered_arms)

            if not need_run and not need_grade:
                print(f"[{idx + 1}/{len(tasks)}] {tid} — already completed & graded, skipping.", flush=True)
                continue

            if prs_since_restart >= 3:
                print("  [client] recycling CopilotClient after 3 PRs...", flush=True)
                client = await _restart_client(client)
                prs_since_restart = 0

            repo_meta = prepared[tid]
            print(
                f"[{idx + 1}/{len(tasks)}] {tid} (LOC={task['change_line_count']}, lang={task['language']}, "
                f"order={ordered_arms})",
                flush=True,
            )

            for arm_pos, arm in enumerate(ordered_arms):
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
                        f"  [{arm}] recoverable SDK error ({rec['wall_seconds']}s: {err_text}); retrying once...",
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
                _append_jsonl(runs_path, rec)
                existing_runs.append(rec)
                if rec["status"] == "ok":
                    done_runs.add((tid, arm))
                unc = _uncached(rec)
                print(
                    f"  [{arm}] done status={rec['status']} comments={rec['comments_count']} ({rec['submit_mode']}) "
                    f"turns={rec['turns']} tools={rec['tool_calls_count']} uncached={unc} wall={rec['wall_seconds']}s",
                    flush=True,
                )

            run_lookup = {(r["task_id"], r["arm"]): r for r in existing_runs if r.get("status") == "ok"}
            for arm in arms_to_run:
                if (tid, arm) in done_grades or (tid, arm) not in run_lookup:
                    continue
                r = run_lookup[(tid, arm)]
                g = None
                for attempt in range(3):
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
                        if attempt >= 2:
                            raise
                        print(f"  [grade {arm}] judge error ({exc}); restarting client...", flush=True)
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
                    f"F1={g['balanced_score']*100:.1f}% (matched={g['matched_file_semantic_notes']}/{g['expected_notes']})",
                    flush=True,
                )

            prs_since_restart += 1
            summary = summarize_ablation_ladder(Path(args.base_dir), run_dir, task_ids)
            summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            if (idx + 1) % 5 == 0 or (idx + 1) == len(tasks):
                _print_ladder(summary)
    finally:
        try:
            await asyncio.wait_for(client.stop(), timeout=10.0)
        except Exception:
            pass

    final_summary = summarize_ablation_ladder(Path(args.base_dir), run_dir, task_ids)
    summary_path.write_text(json.dumps(final_summary, indent=2), encoding="utf-8")
    _print_ladder(final_summary)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run Opus 5.5 ablation ladder on AACR-Bench v2 Large PRs.")
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    p.add_argument("--out-dir", default=str(DEFAULT_ABLATION_OUT))
    p.add_argument("--base-dir", default=str(DEFAULT_BASE_OPUS_DIR))
    p.add_argument("--arms", default=",".join(ABLATION_ARMS))
    p.add_argument("--min-loc", type=int, default=134)
    p.add_argument("--model", default="claude-opus-5.5")
    p.add_argument("--effort", default="medium")
    p.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
    p.add_argument("--judge-effort", default=DEFAULT_JUDGE_EFFORT)
    p.add_argument("--timeout-sec", type=int, default=DEFAULT_TIMEOUT_SEC)
    p.add_argument("--max-tool-calls", type=int, default=DEFAULT_MAX_TOOL_CALLS)
    p.add_argument("--index-workers", type=int, default=4)
    p.add_argument("--index-timeout-sec", type=int, default=900)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--task-ids", default="")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run_ablations(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
