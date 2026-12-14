"""CLI and library runner for the decoupled offline IR evaluation harness.

Example usage::

    python -m evals.paper_ir.runner \
        --bench-dir Q:\\projects\\gita-aacr-bench \
        --retrievers git_raw gita \
        --out-dir research/artifacts/sprint1_ir
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Sequence

from .ground_truth import DEFAULT_MANIFEST_PATH, build_benchmark_queries, default_bench_dir
from .metrics import QueryScore, aggregate_scores, paired_bootstrap_delta, score_query, stratify_scores
from .plots import plot_evidence_density_and_mrr, plot_recall_vs_budget
from .retriever import RETRIEVER_REGISTRY, get_retriever
from .types import DEFAULT_BUDGETS, DEFAULT_KS, QueryInstance, TaskName


def evaluate_queries(
    queries: Sequence[QueryInstance],
    *,
    bench_dir: Path,
    retriever_names: Sequence[str],
    ks: Sequence[int] = DEFAULT_KS,
    budgets: Sequence[int] = DEFAULT_BUDGETS,
    n_resamples: int = 1000,
    verbose: bool = True,
) -> dict[str, Any]:
    """Run all selected retrievers across ``queries`` and return structured results."""
    repos_root = bench_dir / "repos"
    max_budget = max(budgets) if budgets else 6000
    retrievers = [get_retriever(name) for name in retriever_names]

    by_task: dict[str, list[QueryInstance]] = defaultdict(list)
    for q in queries:
        by_task[q.task].append(q)

    summary: dict[str, Any] = {
        "schema_version": 1,
        "ks": list(ks),
        "budgets": list(budgets),
        "retrievers": list(retriever_names),
        "n_total_queries": len(queries),
        "n_unique_prs": len({q.pr_task_id for q in queries}),
        "tasks": {},
    }

    for task_name, task_queries in sorted(by_task.items()):
        if verbose:
            print(f"[paper_ir] Task {task_name!r}: {len(task_queries)} queries across {len({q.pr_task_id for q in task_queries})} PRs", flush=True)
        task_block: dict[str, Any] = {
            "n_queries": len(task_queries),
            "n_prs": len({q.pr_task_id for q in task_queries}),
            "retrievers": {},
            "paired_deltas_vs_git_raw": {},
        }
        per_ret_scores: dict[str, list[QueryScore]] = {}

        for ret in retrievers:
            t0 = time.perf_counter()
            scores: list[QueryScore] = []
            for idx, q in enumerate(task_queries, start=1):
                rdir = repos_root / q.pr_task_id
                out = ret.retrieve(q, rdir, max_budget=max_budget)
                scores.append(score_query(q, out, ks=ks, budgets=budgets))
                if verbose and (idx % 25 == 0 or idx == len(task_queries)):
                    print(
                        f"  [{task_name} | {ret.name}] {idx}/{len(task_queries)} "
                        f"({time.perf_counter() - t0:.1f}s)",
                        flush=True,
                    )

            per_ret_scores[ret.name] = scores
            overall = aggregate_scores(scores, ks=ks, budgets=budgets, n_resamples=n_resamples)
            strata = stratify_scores(scores, ks=ks, budgets=budgets, n_resamples=min(500, n_resamples))
            task_block["retrievers"][ret.name] = {
                "description": ret.description,
                "overall": overall,
                "stratified": strata,
            }

        # Paired bootstrap significance tests against git_raw when present.
        if "git_raw" in per_ret_scores:
            base_scores = per_ret_scores["git_raw"]
            for r_name, r_scores in per_ret_scores.items():
                if r_name == "git_raw":
                    continue
                deltas: dict[str, Any] = {
                    "mrr": paired_bootstrap_delta(
                        [s.mrr for s in r_scores],
                        [s.mrr for s in base_scores],
                        n_resamples=n_resamples,
                    ),
                    "recall_at_5": paired_bootstrap_delta(
                        [s.recall_at_k.get(5, 0.0) for s in r_scores],
                        [s.recall_at_k.get(5, 0.0) for s in base_scores],
                        n_resamples=n_resamples,
                    ),
                }
                for b in budgets:
                    deltas[f"recall_at_budget_{b}"] = paired_bootstrap_delta(
                        [s.recall_at_budget.get(b, 0.0) for s in r_scores],
                        [s.recall_at_budget.get(b, 0.0) for s in base_scores],
                        n_resamples=n_resamples,
                    )
                    deltas[f"evidence_density_{b}"] = paired_bootstrap_delta(
                        [s.evidence_density_at_budget.get(b, 0.0) for s in r_scores],
                        [s.evidence_density_at_budget.get(b, 0.0) for s in base_scores],
                        n_resamples=n_resamples,
                    )
                task_block["paired_deltas_vs_git_raw"][r_name] = deltas

        summary["tasks"][task_name] = task_block

    return summary


def write_artifacts(
    summary: dict[str, Any],
    *,
    out_dir: Path,
    prefix: str = "ir_eval",
    generate_plots: bool = True,
) -> dict[str, Path]:
    """Write consolidated JSON, CSV, Markdown tables, and SVG/PNG plots."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    json_path = out_dir / f"{prefix}_summary.json"
    json_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    written["summary_json"] = json_path

    # Flat CSV leaderboard across tasks x retrievers
    csv_path = out_dir / f"{prefix}_leaderboard.csv"
    budgets = summary.get("budgets", list(DEFAULT_BUDGETS))
    fieldnames = [
        "task",
        "retriever",
        "n_queries",
        "n_prs",
        "mrr",
        "file_mrr",
        "recall_at_1",
        "recall_at_3",
        "recall_at_5",
        "recall_at_10",
        "ndcg_at_5",
        "ndcg_at_10",
        *[f"recall_at_{b}tok" for b in budgets],
        *[f"precision_at_{b}tok" for b in budgets],
        *[f"density_at_{b}tok" for b in budgets],
        "latency_p50_ms",
        "latency_p95_ms",
    ]
    rows: list[dict[str, Any]] = []
    for task_name, tdata in summary.get("tasks", {}).items():
        for r_name, rdata in tdata.get("retrievers", {}).items():
            ov = rdata["overall"]
            row: dict[str, Any] = {
                "task": task_name,
                "retriever": r_name,
                "n_queries": ov.get("n_queries", 0),
                "n_prs": ov.get("n_prs", 0),
                "mrr": ov.get("mrr", {}).get("mean", 0.0),
                "file_mrr": ov.get("file_mrr", {}).get("mean", 0.0),
                "recall_at_1": ov.get("recall_at_k", {}).get("1", {}).get("mean", 0.0),
                "recall_at_3": ov.get("recall_at_k", {}).get("3", {}).get("mean", 0.0),
                "recall_at_5": ov.get("recall_at_k", {}).get("5", {}).get("mean", 0.0),
                "recall_at_10": ov.get("recall_at_k", {}).get("10", {}).get("mean", 0.0),
                "ndcg_at_5": ov.get("ndcg_at_k", {}).get("5", {}).get("mean", 0.0),
                "ndcg_at_10": ov.get("ndcg_at_k", {}).get("10", {}).get("mean", 0.0),
                "latency_p50_ms": ov.get("latency_ms", {}).get("p50", 0.0),
                "latency_p95_ms": ov.get("latency_ms", {}).get("p95", 0.0),
            }
            for b in budgets:
                row[f"recall_at_{b}tok"] = ov.get("recall_at_budget", {}).get(str(b), {}).get("mean", 0.0)
                row[f"precision_at_{b}tok"] = ov.get("precision_at_budget", {}).get(str(b), {}).get("mean", 0.0)
                row[f"density_at_{b}tok"] = ov.get("evidence_density_at_budget", {}).get(str(b), {}).get("mean", 0.0)
            rows.append(row)

    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    written["leaderboard_csv"] = csv_path

    # Paper-ready Markdown summary table
    md_lines = [
        "# Offline Retrieval Evaluation Summary (AACR-Bench v2)",
        "",
        f"- **Unique indexed PRs evaluated:** {summary.get('n_unique_prs', 0)}",
        f"- **Total IR queries:** {summary.get('n_total_queries', 0)}",
        f"- **Token budgets:** {', '.join(str(b) for b in budgets)} (`cl100k_base`)",
        "",
    ]
    for task_name, tdata in summary.get("tasks", {}).items():
        md_lines.append(f"## Task: `{task_name}` (n={tdata['n_queries']} queries, {tdata['n_prs']} PRs)")
        md_lines.append("")
        md_lines.append(
            "| Retriever | MRR | R@1 | R@5 | R@10 | nDCG@5 | R@1k | R@2k | R@4k | R@6k | Prec@4k | Density@4k | p50 ms |"
        )
        md_lines.append(
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        )
        for r_name, rdata in tdata.get("retrievers", {}).items():
            ov = rdata["overall"]
            md_lines.append(
                f"| `{r_name}` "
                f"| {ov['mrr']['mean']:.3f} "
                f"| {ov['recall_at_k'].get('1', {}).get('mean', 0.0):.3f} "
                f"| {ov['recall_at_k'].get('5', {}).get('mean', 0.0):.3f} "
                f"| {ov['recall_at_k'].get('10', {}).get('mean', 0.0):.3f} "
                f"| {ov['ndcg_at_k'].get('5', {}).get('mean', 0.0):.3f} "
                f"| {ov['recall_at_budget'].get('1000', {}).get('mean', 0.0):.3f} "
                f"| {ov['recall_at_budget'].get('2000', {}).get('mean', 0.0):.3f} "
                f"| {ov['recall_at_budget'].get('4000', {}).get('mean', 0.0):.3f} "
                f"| {ov['recall_at_budget'].get('6000', {}).get('mean', 0.0):.3f} "
                f"| {ov['precision_at_budget'].get('4000', {}).get('mean', 0.0):.3f} "
                f"| {ov['evidence_density_at_budget'].get('4000', {}).get('mean', 0.0):.3f} "
                f"| {ov['latency_ms']['p50']:.1f} |"
            )
        md_lines.append("")

        deltas = tdata.get("paired_deltas_vs_git_raw") or {}
        if deltas:
            md_lines.append("### Paired Bootstrap Deltas vs `git_raw`")
            md_lines.append("")
            md_lines.append("| Retriever | Δ MRR (95% CI, p) | Δ R@2k (95% CI, p) | Δ R@4k (95% CI, p) | Δ Density@4k (95% CI, p) |")
            md_lines.append("| --- | --- | --- | --- | --- |")
            for r_name, d in deltas.items():
                def _fmt(entry: dict[str, float]) -> str:
                    return f"{entry['delta']:+.3f} [{entry['ci_low']:+.3f}, {entry['ci_high']:+.3f}] (p={entry['p_value']:.4f})"
                md_lines.append(
                    f"| `{r_name}` | {_fmt(d['mrr'])} | {_fmt(d.get('recall_at_budget_2000', {'delta':0,'ci_low':0,'ci_high':0,'p_value':1}))} "
                    f"| {_fmt(d.get('recall_at_budget_4000', {'delta':0,'ci_low':0,'ci_high':0,'p_value':1}))} "
                    f"| {_fmt(d.get('evidence_density_4000', {'delta':0,'ci_low':0,'ci_high':0,'p_value':1}))} |"
                )
            md_lines.append("")

    md_path = out_dir / f"{prefix}_report.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    written["report_md"] = md_path

    if generate_plots:
        for p in plot_recall_vs_budget(summary, budgets=budgets, out_dir=out_dir, filename_stem=f"{prefix}_recall_vs_budget"):
            written[p.name] = p
        for p in plot_evidence_density_and_mrr(summary, budget=4000, out_dir=out_dir, filename_stem=f"{prefix}_mrr_and_density"):
            written[p.name] = p

    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run decoupled offline IR evaluation on AACR-Bench v2.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH, help="Path to AACR-Bench v2 manifest JSON.")
    parser.add_argument("--bench-dir", type=Path, default=default_bench_dir(), help="Benchmark root containing repos/<task_id>.")
    parser.add_argument(
        "--tasks",
        nargs="+",
        default=["defect_triage", "supporting_context", "lofo_impact"],
        choices=["defect_triage", "supporting_context", "lofo_impact"],
    )
    parser.add_argument(
        "--retrievers",
        nargs="+",
        default=list(RETRIEVER_REGISTRY.keys()),
        help=f"Retrievers to evaluate (available: {', '.join(sorted(RETRIEVER_REGISTRY))}).",
    )
    parser.add_argument("--budgets", nargs="+", type=int, default=list(DEFAULT_BUDGETS))
    parser.add_argument("--max-prs", type=int, default=None, help="Optional cap on number of indexed PRs.")
    parser.add_argument("--max-lofo-folds", type=int, default=5, help="Max Leave-One-File-Out folds per multi-file PR.")
    parser.add_argument("--out-dir", type=Path, default=Path("research/artifacts/sprint1_ir"))
    parser.add_argument("--prefix", type=str, default="ir_eval")
    parser.add_argument("--no-plots", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    queries = build_benchmark_queries(
        manifest_path=args.manifest,
        bench_dir=args.bench_dir,
        tasks=args.tasks,
        max_prs=args.max_prs,
        max_lofo_folds=args.max_lofo_folds,
    )
    if not queries:
        print(f"[paper_ir] No queries built from {args.bench_dir}. Check --bench-dir or GITA_AACR_BENCH_DIR.", file=sys.stderr)
        return 1
    if not args.quiet:
        print(f"[paper_ir] Built {len(queries)} queries in {time.perf_counter() - t0:.1f}s")

    summary = evaluate_queries(
        queries,
        bench_dir=args.bench_dir,
        retriever_names=args.retrievers,
        budgets=args.budgets,
        verbose=not args.quiet,
    )
    written = write_artifacts(
        summary,
        out_dir=args.out_dir,
        prefix=args.prefix,
        generate_plots=not args.no_plots,
    )
    if not args.quiet:
        print("[paper_ir] Artifacts written:")
        for k, p in written.items():
            print(f"  - {k}: {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
