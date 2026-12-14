"""Official AACR-Bench v2 blinded file-level semantic coverage judge + paired statistics.

Implements the exact file-level semantic matching algorithm from
`alibaba/aacr-bench` (`evaluation/judge.py` & `docs/metrics.md`, v2):
  1. Group reference comments and generated comments by normalized file path.
  2. For each generated comment in a file that has reference comments, call the
     blinded judge LLM once with the exact AACR-Bench v2 prompt to return the
     1-based indices of all reference comments semantically covered (one-to-many).
  3. Compute greedy `hit_new_gt` deduplication in generation order:
     - Precision = matched_generated_notes / generated_notes
     - Recall    = matched_file_semantic_notes / expected_notes
     - Balanced Score (F1) = 2 * P * R / (P + R)
  4. Also stratify Recall by AACR-Bench v2 context level (`Repo Level`,
     `File Level`, `Diff Level`) and defect category, and compute paired
     bootstrap 95% CIs and exact/Monte Carlo paired permutation p-values.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_JUDGE_MODEL = "gpt-6.1-sol"
DEFAULT_JUDGE_EFFORT = "low"


def normalize_path(path: str) -> str:
    """Match AACR-Bench v2 `_normalize_path` behavior."""
    if not path:
        return ""
    p = str(path).strip().replace("\\", "/")
    while p.startswith("./") or p.startswith("/"):
        if p.startswith("./"):
            p = p[2:]
        elif p.startswith("/"):
            p = p[1:]
    if p.startswith("a/") or p.startswith("b/"):
        p = p[2:]
    return p


def strip_thinking_tags(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", str(text), flags=re.IGNORECASE)
    return cleaned.strip()


def build_official_v2_judge_prompt(
    *,
    gen_note: str,
    gen_lines: str,
    ref_notes: list[str],
    ref_lines: list[str],
    file_path: str,
) -> str:
    """Exact official AACR-Bench v2 `match_llm_file_level` prompt (blinded, zero arm info)."""
    numbered_refs = "\n".join(
        f"{i + 1}. [L{ref_lines[i]}] {note}" for i, note in enumerate(ref_notes)
    )
    return f"""-Role-

You are an expert code reviewer comparing review comments for semantic equivalence.

-Task-

Given a Generated Comment and a numbered list of Reference Comments (all from the same file: {file_path}), determine which Reference Comments express the same concern or suggestion as the Generated Comment.

Focus solely on semantic equivalence of the underlying issue — ignore differences in wording, tone, formatting, or exact line numbers. If the Generated Comment addresses the same core problem as a Reference Comment, include that Reference Comment's number.

-Generated Comment-
[L{gen_lines}] {gen_note}

-Reference Comments-
{numbered_refs}

-Output-

For each Reference Comment, briefly state whether it matches and why (one line each).
Then return a JSON array of matched numbers on the LAST line. If none match, return [].

Example:
1. Match — both flag the uninitialized variable risk
2. No match — ref discusses naming, generated discusses null check
3. Match — same concern about missing error handling

[1, 3]

Your answer:
"""


def parse_judge_indices(result_text: str, num_refs: int) -> list[int]:
    """Exact official AACR-Bench v2 output parser."""
    text = (result_text or "").strip()
    matches = re.findall(r"\[[\d,\s]*\]", text)
    if not matches:
        return []
    try:
        indices = json.loads(matches[-1])
    except Exception:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for i in indices:
        if isinstance(i, int) and 1 <= i <= num_refs and i not in seen:
            out.append(i)
            seen.add(i)
    return out


async def _sdk_judge_call(
    client: Any,
    prompt: str,
    *,
    model: str = DEFAULT_JUDGE_MODEL,
    reasoning_effort: str = DEFAULT_JUDGE_EFFORT,
    timeout_sec: float = 90.0,
) -> str:
    """Run one blinded, zero-tool Copilot SDK judge call (with hard asyncio timeouts)."""
    from copilot import PermissionHandler

    last_exc: Exception | None = None
    for attempt in range(2):
        tmp_dir = tempfile.mkdtemp(prefix="aacr_judge_")
        session = None
        try:
            session = await asyncio.wait_for(
                client.create_session(
                    model=model,
                    reasoning_effort=reasoning_effort,
                    tools=[],
                    available_tools=[],
                    working_directory=tmp_dir,
                    on_permission_request=PermissionHandler.approve_all,
                    infinite_sessions={"enabled": False},
                ),
                timeout=30.0,
            )
            resp = await asyncio.wait_for(
                session.send_and_wait(prompt, timeout=timeout_sec),
                timeout=timeout_sec + 15.0,
            )
            data = getattr(resp, "data", None)
            return (getattr(data, "content", None) or "").strip()
        except (TimeoutError, asyncio.TimeoutError) as exc:
            last_exc = TimeoutError(f"judge call timed out after {timeout_sec}s: {exc}")
            if attempt == 0:
                continue
            raise last_exc from exc
        finally:
            if session is not None:
                try:
                    await asyncio.wait_for(session.destroy(), timeout=10.0)
                except Exception:
                    pass
            try:
                import shutil

                shutil.rmtree(tmp_dir, ignore_errors=True)
            except Exception:
                pass
    assert last_exc is not None
    raise last_exc


async def evaluate_file_level_semantics(
    reference_comments: list[dict[str, Any]],
    generated_comments: list[dict[str, Any]],
    *,
    client: Any | None = None,
    judge_fn: Any | None = None,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    judge_effort: str = DEFAULT_JUDGE_EFFORT,
    concurrency: int = 1,
) -> dict[str, Any]:
    """Run exact AACR-Bench v2 file-level semantic evaluation on one PR review.

    `judge_fn`, if provided (e.g. for Stage 0 unit tests), has signature:
        async def judge_fn(gen_note, gen_lines, ref_notes, ref_lines, file_path) -> dict[matched, reason]
    Otherwise uses blinded Copilot SDK calls via `client`.
    """
    ref_by_path: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    valid_ref_indices: list[int] = []
    for idx, ref in enumerate(reference_comments):
        if not isinstance(ref, dict):
            continue
        note_clean = strip_thinking_tags(ref.get("note", ""))
        path = normalize_path(ref.get("path", ""))
        if not note_clean or not path:
            continue
        fl, tl = ref.get("from_line"), ref.get("to_line")
        line_str = f"{fl}-{tl}" if fl and tl else (str(fl) if fl else "?")
        ref_by_path[path].append((idx, note_clean, line_str))
        valid_ref_indices.append(idx)

    # Preserve exact generation order while grouping by normalized file path
    gen_items: list[dict[str, Any]] = []
    for gidx, gen in enumerate(generated_comments):
        if not isinstance(gen, dict):
            continue
        note_raw = gen.get("note") or gen.get("comment") or ""
        note_clean = strip_thinking_tags(note_raw)
        path = normalize_path(gen.get("path") or gen.get("file") or "")
        if not note_clean or not path:
            continue
        fl, tl = gen.get("from_line"), gen.get("to_line")
        line_str = f"{fl}-{tl}" if fl and tl else (str(fl) if fl else "?")
        gen_items.append(
            {
                "gen_idx": gidx,
                "path": path,
                "from_line": fl,
                "to_line": tl,
                "line_str": line_str,
                "note": note_raw,
                "note_cleaned": note_clean,
                "category": gen.get("category", ""),
            }
        )

    sem = asyncio.Semaphore(max(1, concurrency))
    judge_calls = 0

    async def _judge_one(item: dict[str, Any]) -> tuple[list[int], str]:
        nonlocal judge_calls
        refs = ref_by_path.get(item["path"])
        if not refs:
            return [], "no_reference_comments_in_file"
        ref_notes = [r[1] for r in refs]
        ref_lines = [r[2] for r in refs]
        async with sem:
            judge_calls += 1
            if judge_fn is not None:
                res = await judge_fn(
                    item["note_cleaned"], item["line_str"], ref_notes, ref_lines, item["path"]
                )
                matched_1based = res.get("matched") or []
                reason = str(res.get("reason") or "")
            else:
                prompt = build_official_v2_judge_prompt(
                    gen_note=item["note_cleaned"],
                    gen_lines=item["line_str"],
                    ref_notes=ref_notes,
                    ref_lines=ref_lines,
                    file_path=item["path"],
                )
                reason = await _sdk_judge_call(
                    client, prompt, model=judge_model, reasoning_effort=judge_effort
                )
                matched_1based = parse_judge_indices(reason, len(ref_notes))
        matched_global = [refs[i - 1][0] for i in matched_1based if 1 <= i <= len(refs)]
        return matched_global, reason

    results = await asyncio.gather(*(_judge_one(it) for it in gen_items))

    covered_gt: set[int] = set()
    matched_generated_notes = 0
    judged_records: list[dict[str, Any]] = []

    for item, (matched_gt_indices, reason) in zip(gen_items, results):
        new_hits = [idx for idx in matched_gt_indices if idx not in covered_gt]
        hit_new_gt = len(new_hits) > 0
        if hit_new_gt:
            matched_generated_notes += 1
            covered_gt.update(matched_gt_indices)
        judged_records.append(
            {
                "path": item["path"],
                "from_line": item["from_line"],
                "to_line": item["to_line"],
                "category": item["category"],
                "note": item["note"],
                "matched_gt_indices": matched_gt_indices,
                "hit_new_gt": hit_new_gt,
                "judge_reason": reason,
            }
        )

    expected_notes = len(valid_ref_indices)
    generated_notes = len(gen_items)
    matched_file_semantic_notes = len(covered_gt)

    precision = matched_generated_notes / generated_notes if generated_notes else 0.0
    recall = matched_file_semantic_notes / expected_notes if expected_notes else 0.0
    balanced = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    # Per-context and per-category recall counts
    ctx_expected: dict[str, int] = defaultdict(int)
    ctx_matched: dict[str, int] = defaultdict(int)
    cat_expected: dict[str, int] = defaultdict(int)
    cat_matched: dict[str, int] = defaultdict(int)
    for idx in valid_ref_indices:
        ref = reference_comments[idx]
        ctx = ref.get("context") or "Unknown"
        cat = ref.get("category") or "Unknown"
        ctx_expected[ctx] += 1
        cat_expected[cat] += 1
        if idx in covered_gt:
            ctx_matched[ctx] += 1
            cat_matched[cat] += 1

    return {
        "expected_notes": expected_notes,
        "generated_notes": generated_notes,
        "matched_file_semantic_notes": matched_file_semantic_notes,
        "matched_generated_notes": matched_generated_notes,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "balanced_score": round(balanced, 4),
        "covered_gt_indices": sorted(covered_gt),
        "context_expected": dict(ctx_expected),
        "context_matched": dict(ctx_matched),
        "category_expected": dict(cat_expected),
        "category_matched": dict(cat_matched),
        "judge_calls": judge_calls,
        "judged_comments": judged_records,
    }


def _f1(p: float, r: float) -> float:
    return (2.0 * p * r / (p + r)) if (p + r) > 0 else 0.0


def paired_bootstrap_ci(
    a_vals: list[float],
    b_vals: list[float],
    *,
    n_boot: int = 5000,
    seed: int = 202604,
) -> dict[str, float]:
    """Paired bootstrap 95% CI and two-sided sign-flip permutation p-value for mean(b - a)."""
    n = len(a_vals)
    if n == 0:
        return {"mean_diff": 0.0, "ci_low": 0.0, "ci_high": 0.0, "p_value": 1.0}
    diffs = [b - a for a, b in zip(a_vals, b_vals)]
    obs = sum(diffs) / n
    rng = random.Random(seed)
    boots: list[float] = []
    for _ in range(n_boot):
        s = sum(diffs[rng.randrange(n)] for _ in range(n)) / n
        boots.append(s)
    boots.sort()
    lo = boots[int(0.025 * n_boot)]
    hi = boots[int(0.975 * n_boot)]

    # Two-sided paired permutation (sign-flip) p-value
    if n <= 16:
        extreme = 0
        total = 1 << n
        for mask in range(total):
            s = sum((d if (mask >> i) & 1 else -d) for i, d in enumerate(diffs)) / n
            if abs(s) >= abs(obs) - 1e-12:
                extreme += 1
        p_val = extreme / total
    else:
        extreme = 0
        for _ in range(n_boot):
            s = sum((d if rng.getrandbits(1) else -d) for d in diffs) / n
            if abs(s) >= abs(obs) - 1e-12:
                extreme += 1
        p_val = (extreme + 1) / (n_boot + 1)

    return {
        "mean_diff": round(obs, 4),
        "ci_low": round(lo, 4),
        "ci_high": round(hi, 4),
        "p_value": round(p_val, 4),
    }


def summarize_paired_results(
    runs: list[dict[str, Any]],
    grades: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute complete paired AACR-Bench v2 scoreboard (official micro + macro + stratified + efficiency)."""
    run_map = {(r["task_id"], r["arm"]): r for r in runs if r.get("status") == "ok"}
    grade_map = {(g["task_id"], g["arm"]): g for g in grades}

    paired_ids = sorted(
        {
            tid
            for (tid, arm) in grade_map
            if (tid, "git") in grade_map
            and (tid, "git_gita") in grade_map
            and (tid, "git") in run_map
            and (tid, "git_gita") in run_map
        }
    )

    if not paired_ids:
        return {"paired_count": 0}

    arm_summary: dict[str, Any] = {}
    for arm in ("git", "git_gita"):
        exp = gen = m_gt = m_gen = 0
        ctx_exp: dict[str, int] = defaultdict(int)
        ctx_mat: dict[str, int] = defaultdict(int)
        cat_exp: dict[str, int] = defaultdict(int)
        cat_mat: dict[str, int] = defaultdict(int)
        macro_p: list[float] = []
        macro_r: list[float] = []
        macro_f1: list[float] = []

        uncached_in: list[float] = []
        total_in: list[float] = []
        cache_read: list[float] = []
        out_toks: list[float] = []
        tool_toks: list[float] = []
        turns: list[float] = []
        tool_calls: list[float] = []
        wall_s: list[float] = []
        cost: list[float] = []
        tool_freq: dict[str, int] = defaultdict(int)
        tool_ms: dict[str, list[float]] = defaultdict(list)

        for tid in paired_ids:
            g = grade_map[(tid, arm)]
            r = run_map[(tid, arm)]
            exp += g["expected_notes"]
            gen += g["generated_notes"]
            m_gt += g["matched_file_semantic_notes"]
            m_gen += g["matched_generated_notes"]
            macro_p.append(g["precision"])
            macro_r.append(g["recall"])
            macro_f1.append(g["balanced_score"])
            for k, v in g.get("context_expected", {}).items():
                ctx_exp[k] += v
            for k, v in g.get("context_matched", {}).items():
                ctx_mat[k] += v
            for k, v in g.get("category_expected", {}).items():
                cat_exp[k] += v
            for k, v in g.get("category_matched", {}).items():
                cat_mat[k] += v

            u = r.get("usage", {})
            inp = float(u.get("input_tokens") or 0)
            cr = float(u.get("cache_read_tokens") or 0)
            uncached_in.append(max(0.0, inp - cr))
            total_in.append(inp)
            cache_read.append(cr)
            out_toks.append(float(u.get("output_tokens") or 0))
            tool_toks.append(float(r.get("tool_output_tokens") or 0))
            turns.append(float(r.get("turns") or 0))
            tool_calls.append(float(r.get("tool_calls_count") or 0))
            wall_s.append(float(r.get("wall_seconds") or 0))
            cost.append(float(u.get("requests_cost") or 0))
            for tc in r.get("tool_calls", []):
                tn = tc["tool"]
                tool_freq[tn] += 1
                tool_ms[tn].append(float(tc.get("elapsed_ms") or 0))

        micro_p = m_gen / gen if gen else 0.0
        micro_r = m_gt / exp if exp else 0.0
        micro_f1 = _f1(micro_p, micro_r)
        mean_unc = sum(uncached_in) / len(paired_ids)

        arm_summary[arm] = {
            "expected_notes": exp,
            "generated_notes": gen,
            "matched_file_semantic_notes": m_gt,
            "matched_generated_notes": m_gen,
            "micro_precision": round(micro_p, 4),
            "micro_recall": round(micro_r, 4),
            "micro_balanced_score": round(micro_f1, 4),
            "macro_precision": round(sum(macro_p) / len(paired_ids), 4),
            "macro_recall": round(sum(macro_r) / len(paired_ids), 4),
            "macro_balanced_score": round(sum(macro_f1) / len(paired_ids), 4),
            "recall_by_context": {
                k: {
                    "matched": ctx_mat[k],
                    "expected": ctx_exp[k],
                    "recall": round(ctx_mat[k] / ctx_exp[k], 4) if ctx_exp[k] else 0.0,
                }
                for k in sorted(ctx_exp.keys())
            },
            "recall_by_category": {
                k: {
                    "matched": cat_mat[k],
                    "expected": cat_exp[k],
                    "recall": round(cat_mat[k] / cat_exp[k], 4) if cat_exp[k] else 0.0,
                }
                for k in sorted(cat_exp.keys())
            },
            "mean_uncached_input_tokens": round(mean_unc, 1),
            "mean_total_input_tokens": round(sum(total_in) / len(paired_ids), 1),
            "mean_cache_read_tokens": round(sum(cache_read) / len(paired_ids), 1),
            "mean_output_tokens": round(sum(out_toks) / len(paired_ids), 1),
            "mean_tool_output_tokens": round(sum(tool_toks) / len(paired_ids), 1),
            "mean_turns": round(sum(turns) / len(paired_ids), 2),
            "mean_tool_calls": round(sum(tool_calls) / len(paired_ids), 2),
            "mean_wall_seconds": round(sum(wall_s) / len(paired_ids), 2),
            "mean_requests_cost": round(sum(cost) / len(paired_ids), 3),
            "f1_per_10k_uncached": round((micro_f1 / (mean_unc / 10_000.0)) if mean_unc > 0 else 0.0, 4),
            "tool_usage": {
                k: {
                    "calls": v,
                    "mean_ms": round(sum(tool_ms[k]) / len(tool_ms[k]), 1),
                }
                for k, v in sorted(tool_freq.items(), key=lambda kv: -kv[1])
            },
        }

    # Paired per-PR comparisons & stats
    f1_git = [grade_map[(t, "git")]["balanced_score"] for t in paired_ids]
    f1_gita = [grade_map[(t, "git_gita")]["balanced_score"] for t in paired_ids]
    rec_git = [grade_map[(t, "git")]["recall"] for t in paired_ids]
    rec_gita = [grade_map[(t, "git_gita")]["recall"] for t in paired_ids]
    prec_git = [grade_map[(t, "git")]["precision"] for t in paired_ids]
    prec_gita = [grade_map[(t, "git_gita")]["precision"] for t in paired_ids]

    unc_git = [
        max(0.0, float(run_map[(t, "git")]["usage"].get("input_tokens") or 0) - float(run_map[(t, "git")]["usage"].get("cache_read_tokens") or 0))
        for t in paired_ids
    ]
    unc_gita = [
        max(0.0, float(run_map[(t, "git_gita")]["usage"].get("input_tokens") or 0) - float(run_map[(t, "git_gita")]["usage"].get("cache_read_tokens") or 0))
        for t in paired_ids
    ]
    wall_git = [float(run_map[(t, "git")].get("wall_seconds") or 0) for t in paired_ids]
    wall_gita = [float(run_map[(t, "git_gita")].get("wall_seconds") or 0) for t in paired_ids]
    turns_git = [float(run_map[(t, "git")].get("turns") or 0) for t in paired_ids]
    turns_gita = [float(run_map[(t, "git_gita")].get("turns") or 0) for t in paired_ids]

    def _wtl(a: list[float], b: list[float], higher_is_better: bool = True) -> dict[str, int]:
        w = t = l = 0
        for x, y in zip(a, b):
            if abs(y - x) < 1e-6:
                t += 1
            elif (y > x) == higher_is_better:
                w += 1
            else:
                l += 1
        return {"gita_wins": w, "ties": t, "git_wins": l}

    def _pct(old: float, new: float) -> float:
        return round(((new - old) / old) * 100.0, 2) if old > 0 else 0.0

    g0 = arm_summary["git"]
    g1 = arm_summary["git_gita"]

    deltas = {
        "micro_balanced_score_pp": round((g1["micro_balanced_score"] - g0["micro_balanced_score"]) * 100.0, 2),
        "micro_precision_pp": round((g1["micro_precision"] - g0["micro_precision"]) * 100.0, 2),
        "micro_recall_pp": round((g1["micro_recall"] - g0["micro_recall"]) * 100.0, 2),
        "repo_level_recall_pp": round(
            (
                g1["recall_by_context"].get("Repo Level", {}).get("recall", 0.0)
                - g0["recall_by_context"].get("Repo Level", {}).get("recall", 0.0)
            )
            * 100.0,
            2,
        ),
        "file_level_recall_pp": round(
            (
                g1["recall_by_context"].get("File Level", {}).get("recall", 0.0)
                - g0["recall_by_context"].get("File Level", {}).get("recall", 0.0)
            )
            * 100.0,
            2,
        ),
        "diff_level_recall_pp": round(
            (
                g1["recall_by_context"].get("Diff Level", {}).get("recall", 0.0)
                - g0["recall_by_context"].get("Diff Level", {}).get("recall", 0.0)
            )
            * 100.0,
            2,
        ),
        "uncached_input_tokens_pct": _pct(g0["mean_uncached_input_tokens"], g1["mean_uncached_input_tokens"]),
        "total_input_tokens_pct": _pct(g0["mean_total_input_tokens"], g1["mean_total_input_tokens"]),
        "tool_output_tokens_pct": _pct(g0["mean_tool_output_tokens"], g1["mean_tool_output_tokens"]),
        "turns_pct": _pct(g0["mean_turns"], g1["mean_turns"]),
        "wall_seconds_pct": _pct(g0["mean_wall_seconds"], g1["mean_wall_seconds"]),
        "wtl_balanced_score": _wtl(f1_git, f1_gita, higher_is_better=True),
        "wtl_recall": _wtl(rec_git, rec_gita, higher_is_better=True),
        "wtl_uncached_tokens": _wtl(unc_git, unc_gita, higher_is_better=False),
        "wtl_wall_seconds": _wtl(wall_git, wall_gita, higher_is_better=False),
        "paired_stats": {
            "macro_balanced_score": paired_bootstrap_ci(f1_git, f1_gita),
            "macro_recall": paired_bootstrap_ci(rec_git, rec_gita),
            "macro_precision": paired_bootstrap_ci(prec_git, prec_gita),
            "uncached_input_tokens": paired_bootstrap_ci(unc_git, unc_gita),
            "wall_seconds": paired_bootstrap_ci(wall_git, wall_gita),
            "turns": paired_bootstrap_ci(turns_git, turns_gita),
        },
    }

    per_task = []
    for tid in paired_ids:
        gg0, gg1 = grade_map[(tid, "git")], grade_map[(tid, "git_gita")]
        rr0, rr1 = run_map[(tid, "git")], run_map[(tid, "git_gita")]
        per_task.append(
            {
                "task_id": tid,
                "language": rr0.get("language", ""),
                "max_context_level": rr0.get("max_context_level", ""),
                "expected": gg0["expected_notes"],
                "git_f1": gg0["balanced_score"],
                "gita_f1": gg1["balanced_score"],
                "git_rec": gg0["recall"],
                "gita_rec": gg1["recall"],
                "git_prec": gg0["precision"],
                "gita_prec": gg1["precision"],
                "git_gen": gg0["generated_notes"],
                "gita_gen": gg1["generated_notes"],
                "git_uncached": int(max(0, (rr0["usage"].get("input_tokens") or 0) - (rr0["usage"].get("cache_read_tokens") or 0))),
                "gita_uncached": int(max(0, (rr1["usage"].get("input_tokens") or 0) - (rr1["usage"].get("cache_read_tokens") or 0))),
                "git_wall_s": round(float(rr0.get("wall_seconds") or 0), 1),
                "gita_wall_s": round(float(rr1.get("wall_seconds") or 0), 1),
                "git_turns": rr0.get("turns"),
                "gita_turns": rr1.get("turns"),
            }
        )

    return {
        "paired_count": len(paired_ids),
        "arms": arm_summary,
        "deltas": deltas,
        "per_task": per_task,
    }
