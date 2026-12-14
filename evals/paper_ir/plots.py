"""Publication-quality SVG and PNG plots for offline IR evaluation artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

# Okabe-Ito colorblind-safe palette
_PALETTE = [
    "#0072B2",  # blue (gita)
    "#D55E00",  # vermilion
    "#009E73",  # bluish green
    "#CC79A7",  # reddish purple
    "#E69F00",  # orange
    "#56B4E9",  # sky blue
    "#000000",  # black
    "#7F7F7F",  # grey
]
_MARKERS = ["o", "s", "^", "D", "v", "P", "X", "*"]


def _style_ax(ax: plt.Axes) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(True, linestyle="--", alpha=0.35, linewidth=0.7)
    ax.set_axisbelow(True)


_TASK_ORDER = ("defect_triage", "supporting_context", "lofo_impact")


def _ordered_tasks(summary: dict[str, Any]) -> list[str]:
    present = list(summary.get("tasks", {}).keys())
    ordered = [t for t in _TASK_ORDER if t in present]
    ordered.extend(t for t in present if t not in ordered)
    return ordered


def plot_recall_vs_budget(
    summary: dict[str, Any],
    *,
    budgets: Sequence[int],
    out_dir: Path,
    filename_stem: str = "fig_recall_vs_budget",
) -> list[Path]:
    """Generate multi-panel Recall@Budget Pareto plot across tasks (SVG + PNG)."""
    tasks = _ordered_tasks(summary)
    if not tasks:
        return []

    fig, axes = plt.subplots(
        1,
        len(tasks),
        figsize=(5.2 * len(tasks), 4.0),
        dpi=200,
        squeeze=False,
    )
    task_titles = {
        "defect_triage": "Task 1: Defect Entity Triage",
        "supporting_context": "Task 2: Supporting Context Recovery",
        "lofo_impact": "Task 3: Leave-One-File-Out Co-Impact",
    }

    all_retrievers: list[str] = []
    for t in tasks:
        for r in summary["tasks"][t].get("retrievers", {}):
            if r not in all_retrievers:
                all_retrievers.append(r)
    # Put gita first for consistent blue highlight.
    if "gita" in all_retrievers:
        all_retrievers.remove("gita")
        all_retrievers.insert(0, "gita")

    x = np.asarray(list(budgets), dtype=float)
    for col_idx, task in enumerate(tasks):
        ax = axes[0, col_idx]
        _style_ax(ax)
        ret_map = summary["tasks"][task].get("retrievers", {})
        for r_idx, r_name in enumerate(all_retrievers):
            if r_name not in ret_map:
                continue
            agg = ret_map[r_name]["overall"]
            rb = agg.get("recall_at_budget", {})
            ys = [float(rb.get(str(b), {}).get("mean", 0.0)) for b in budgets]
            lo = [float(rb.get(str(b), {}).get("ci_low", y)) for b, y in zip(budgets, ys)]
            hi = [float(rb.get(str(b), {}).get("ci_high", y)) for b, y in zip(budgets, ys)]
            color = _PALETTE[r_idx % len(_PALETTE)]
            marker = _MARKERS[r_idx % len(_MARKERS)]
            lw = 2.4 if r_name == "gita" else 1.7
            ax.plot(x, ys, label=r_name, color=color, marker=marker, linewidth=lw, markersize=6)
            ax.fill_between(x, lo, hi, color=color, alpha=0.12)

        n_q = next(iter(ret_map.values()))["overall"].get("n_queries", 0) if ret_map else 0
        ax.set_title(f"{task_titles.get(task, task)}\n(n={n_q} queries)", fontsize=10.5, fontweight="bold")
        ax.set_xlabel("Token Budget (cl100k_base tokens)", fontsize=9.5)
        if col_idx == 0:
            ax.set_ylabel("Recall@Budget (mean ± 95% CI)", fontsize=9.5)
        ax.set_xticks(x)
        ax.set_xticklabels([f"{int(b // 1000)}k" if b >= 1000 else str(b) for b in budgets])
        ax.set_ylim(-0.02, 1.05)

    handles, labels = axes[0, 0].get_legend_handles_labels()
    if handles:
        fig.legend(
            handles,
            labels,
            loc="lower center",
            ncol=min(len(labels), 4),
            frameon=False,
            fontsize=9.5,
            bbox_to_anchor=(0.5, -0.02),
        )
    fig.tight_layout(rect=(0, 0.08, 1, 1))

    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for ext in ("svg", "png"):
        path = out_dir / f"{filename_stem}.{ext}"
        fig.savefig(path, bbox_inches="tight")
        written.append(path)
    plt.close(fig)
    return written


def plot_evidence_density_and_mrr(
    summary: dict[str, Any],
    *,
    budget: int = 4000,
    out_dir: Path,
    filename_stem: str = "fig_mrr_and_density",
) -> list[Path]:
    """Grouped bar chart comparing MRR and Evidence Density@budget across tasks."""
    tasks = _ordered_tasks(summary)
    if not tasks:
        return []

    all_retrievers: list[str] = []
    for t in tasks:
        for r in summary["tasks"][t].get("retrievers", {}):
            if r not in all_retrievers:
                all_retrievers.append(r)
    if "gita" in all_retrievers:
        all_retrievers.remove("gita")
        all_retrievers.insert(0, "gita")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.0), dpi=200)
    x = np.arange(len(tasks))
    width = 0.72 / max(1, len(all_retrievers))

    for ax, metric_key, title, ylabel in [
        (ax1, "mrr", "Mean Reciprocal Rank (MRR)", "MRR"),
        (ax2, f"density_{budget}", f"Evidence Density @ {budget // 1000}k Tokens", "Relevant Tokens / Emitted Tokens"),
    ]:
        _style_ax(ax)
        for r_idx, r_name in enumerate(all_retrievers):
            vals = []
            for t in tasks:
                agg = summary["tasks"][t].get("retrievers", {}).get(r_name, {}).get("overall", {})
                if metric_key == "mrr":
                    vals.append(float(agg.get("mrr", {}).get("mean", 0.0)))
                else:
                    vals.append(float(agg.get("evidence_density_at_budget", {}).get(str(budget), {}).get("mean", 0.0)))
            offset = (r_idx - (len(all_retrievers) - 1) / 2.0) * width
            bars = ax.bar(
                x + offset,
                vals,
                width=width * 0.92,
                label=r_name,
                color=_PALETTE[r_idx % len(_PALETTE)],
            )
            for bar, v in zip(bars, vals):
                ax.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    v + 0.015,
                    f"{v:.2f}",
                    ha="center",
                    va="bottom",
                    fontsize=8,
                )
        ax.set_title(title, fontsize=10.5, fontweight="bold")
        ax.set_ylabel(ylabel, fontsize=9.5)
        ax.set_xticks(x)
        ax.set_xticklabels([t.replace("_", "\n") for t in tasks], fontsize=9)
        ax.set_ylim(0, 1.12)

    handles, labels = ax1.get_legend_handles_labels()
    if handles:
        fig.legend(
            handles,
            labels,
            loc="lower center",
            ncol=min(len(labels), 4),
            frameon=False,
            fontsize=9.5,
            bbox_to_anchor=(0.5, -0.02),
        )
    fig.tight_layout(rect=(0, 0.08, 1, 1))

    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for ext in ("svg", "png"):
        path = out_dir / f"{filename_stem}.{ext}"
        fig.savefig(path, bbox_inches="tight")
        written.append(path)
    plt.close(fig)
    return written
