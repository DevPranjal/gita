"""Generate publication-quality figures for the Gita AACR-Bench v2 paper.

Primary backbone:      Claude Opus 5.5 (medium reasoning) — 40 paired PRs
Cross-family backbone: GPT-6.1-Sol (medium reasoning)     — 40 paired PRs
Pooled corpus:         80 paired PR-model observations across 24 repos & 7 languages

Follows the minimalist house style of `ChenLiu-1996/figures4papers`:
- Sans-serif typography (`Arial`, `Helvetica`, `DejaVu Sans`)
- Top and right spines removed, crisp spine weights, frameless legends
- Semantic navy (primary) / teal (secondary) / green / red / neutral palette
- High-contrast black-edged bars, direct value annotations, 300-DPI PNG + vector PDF

Outputs 6 figures progressing from simple conceptual overview to deep cross-model
causal and systems insights:
  1. fig01_architecture_comparison    — Conceptual workflow: Raw Git vs Gita Schema v4
  2. fig02_headline_results           — Primary quality + cross-model cost & F1/10k tok
  3. fig03_per_pr_savings             — Primary (Claude Opus 5.5) per-PR waterfall & scatter
  4. fig04_tool_attribution           — Cross-model retrieval mechanism contrast
  5. fig05_regime_shift_and_languages — Cross-model diff-size regime shift + primary context/langs
  6. fig06_systems_tradeoffs          — Cross-model latency, amortized index build & integrity
"""

from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
from scipy import stats

# ---------------------------------------------------------------------------
# figures4papers semantic palette & rcParams preset
# ---------------------------------------------------------------------------
PALETTE = {
    "blue_main": "#0F4D92",
    "blue_secondary": "#3775BA",
    "blue_light": "#D6E5F5",
    "green_1": "#DDF3DE",
    "green_2": "#AADCA9",
    "green_3": "#4E9A51",
    "green_dark": "#2E6F40",
    "red_1": "#F6CFCB",
    "red_2": "#E9A6A1",
    "red_strong": "#B64342",
    "neutral_light": "#E5E5E5",
    "neutral": "#B8B8B8",
    "neutral_dark": "#5A5A5A",
    "ink": "#222222",
    "teal": "#2B8A8E",
    "teal_light": "#D7EFF0",
    "violet": "#8A4F8B",
    "amber": "#D48806",
    "amber_light": "#FDF2D9",
}


def apply_publication_style(font_size: int = 12, axes_linewidth: float = 1.6) -> None:
    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans", "sans-serif"],
            "font.size": font_size,
            "axes.titlesize": font_size + 1.4,
            "axes.titleweight": "bold",
            "axes.labelsize": font_size,
            "axes.labelweight": "bold",
            "axes.edgecolor": PALETTE["ink"],
            "axes.linewidth": axes_linewidth,
            "axes.spines.right": False,
            "axes.spines.top": False,
            "xtick.labelsize": font_size - 1,
            "ytick.labelsize": font_size - 1,
            "xtick.major.width": axes_linewidth * 0.85,
            "ytick.major.width": axes_linewidth * 0.85,
            "legend.frameon": False,
            "legend.fontsize": font_size - 1,
            "pdf.fonttype": 42,
            "ps.fonttype": 42,
            "svg.fonttype": "none",
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "savefig.facecolor": "white",
        }
    )


def save_figure(fig: plt.Figure, out_dir: Path, stem: str, dpi: int = 300) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for ext in ("png", "pdf"):
        p = out_dir / f"{stem}.{ext}"
        fig.savefig(p, dpi=dpi, bbox_inches="tight", pad_inches=0.14)
        paths.append(p)
    plt.close(fig)
    return paths


def bootstrap_ci_pct(a: np.ndarray, b: np.ndarray, n_boot: int = 10_000, seed: int = 42) -> tuple[float, float]:
    """Bootstrap 95% CI for relative % change (sum(b) - sum(a)) / sum(a) * 100."""
    rng = np.random.default_rng(seed)
    n = len(a)
    idx = rng.integers(0, n, size=(n_boot, n))
    sa = a[idx].sum(axis=1)
    sb = b[idx].sum(axis=1)
    pct = (sb - sa) / np.where(sa == 0, 1.0, sa) * 100.0
    lo, hi = np.percentile(pct, [2.5, 97.5])
    return float(lo), float(hi)


def wilcoxon_p(diff: np.ndarray) -> float:
    nz = diff[np.abs(diff) > 1e-12]
    if len(nz) == 0:
        return 1.0
    return float(stats.wilcoxon(nz).pvalue)


def sig_stars(p: float) -> str:
    if p < 0.001:
        return "***"
    if p < 0.01:
        return "**"
    if p < 0.05:
        return "*"
    return "n.s."


def load_dataset(results_dir: Path, manifest_path: Path, preps_fallback_dir: Path | None = None) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    summary = json.loads((results_dir / "analysis_summary.json").read_text(encoding="utf-8"))
    runs = [json.loads(l) for l in (results_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    grades = [json.loads(l) for l in (results_dir / "grades.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]

    preps_path = results_dir / "preparations.jsonl"
    if not preps_path.exists() and preps_fallback_dir is not None:
        preps_path = preps_fallback_dir / "preparations.jsonl"
    preps_raw = [json.loads(l) for l in preps_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    preps_by_id = {p["task_id"]: p for p in preps_raw}

    runs_by_id: dict[str, dict[str, Any]] = defaultdict(dict)
    for r in runs:
        if r.get("status") == "ok":
            runs_by_id[r["task_id"]][r["arm"]] = r

    grades_by_id: dict[str, dict[str, Any]] = defaultdict(dict)
    for g in grades:
        grades_by_id[g["task_id"]][g["arm"]] = g

    tasks = manifest["tasks"]
    rows: list[dict[str, Any]] = []
    for idx, t in enumerate(tasks):
        tid = t["task_id"]
        rg = runs_by_id[tid]["git"]
        ri = runs_by_id[tid]["git_gita"]
        gg = grades_by_id[tid]["git"]
        gi = grades_by_id[tid]["git_gita"]
        prep = preps_by_id[tid]

        unc_g = rg["usage"]["input_tokens"] - rg["usage"].get("cache_read_tokens", 0)
        unc_i = ri["usage"]["input_tokens"] - ri["usage"].get("cache_read_tokens", 0)

        def bill_weighted(r: dict[str, Any]) -> float:
            u = r["usage"]
            cr = u.get("cache_read_tokens", 0)
            return (u["input_tokens"] - cr) + 0.1 * cr + 4.0 * u["output_tokens"]

        def tool_tok(r: dict[str, Any], name: str) -> int:
            return sum(c.get("output_tokens", int(c.get("output_chars", 0) / 4)) for c in r["tool_calls"] if c["tool"] == name)

        def all_tool_tok(r: dict[str, Any]) -> int:
            return sum(c.get("output_tokens", int(c.get("output_chars", 0) / 4)) for c in r["tool_calls"])

        def tool_ms(r: dict[str, Any]) -> float:
            return sum(c.get("elapsed_ms", 0.0) for c in r["tool_calls"])

        ts_g = rg.get("tool_time_ms", tool_ms(rg)) / 1000.0
        ts_i = ri.get("tool_time_ms", tool_ms(ri)) / 1000.0
        w_g = float(rg["wall_seconds"])
        w_i = float(ri["wall_seconds"])

        rows.append(
            {
                "idx": idx,
                "task_id": tid,
                "repo": f"{t['owner']}/{t['repo']}",
                "short_label": f"{t['repo']} #{t['pr_number']}",
                "language": t["language"],
                "loc": t["change_line_count"],
                "diff_files": len(prep["diff_files"]),
                "index_s": prep["index_s"],
                "index_mb": prep["index_mb"],
                "commit_count": prep["commit_count"],
                "comparison_mode": prep["indexed_review"]["comparison_mode"],
                "order": "git_first" if idx % 2 == 0 else "gita_first",
                "unc_g": unc_g,
                "unc_i": unc_i,
                "unc_pct": (unc_i - unc_g) / unc_g * 100.0,
                "tot_g": rg["usage"]["input_tokens"],
                "tot_i": ri["usage"]["input_tokens"],
                "out_g": rg["usage"]["output_tokens"],
                "out_i": ri["usage"]["output_tokens"],
                "bill_g": bill_weighted(rg),
                "bill_i": bill_weighted(ri),
                "tt_g": all_tool_tok(rg),
                "tt_i": all_tool_tok(ri),
                "rf_g": tool_tok(rg, "read_file"),
                "rf_i": tool_tok(ri, "read_file"),
                "turns_g": rg["turns"],
                "turns_i": ri["turns"],
                "calls_g": len(rg["tool_calls"]),
                "calls_i": len(ri["tool_calls"]),
                "wall_g": w_g,
                "wall_i": w_i,
                "tool_s_g": ts_g,
                "tool_s_i": ts_i,
                "llm_s_g": max(0.0, w_g - ts_g),
                "llm_s_i": max(0.0, w_i - ts_i),
                "f1_g": gg["balanced_score"] * 100.0,
                "f1_i": gi["balanced_score"] * 100.0,
                "p_g": gg["precision"] * 100.0,
                "p_i": gi["precision"] * 100.0,
                "r_g": gg["recall"] * 100.0,
                "r_i": gi["recall"] * 100.0,
                "rg": rg,
                "ri": ri,
                "gg": gg,
                "gi": gi,
            }
        )

    return {"manifest": manifest, "summary": summary, "rows": rows, "preps": list(preps_by_id.values())}


# ---------------------------------------------------------------------------
# Figure 1: Conceptual Architecture & Agent Workflow Comparison
# ---------------------------------------------------------------------------
def make_fig01_architecture(out_dir: Path) -> list[Path]:
    apply_publication_style(font_size=10.5, axes_linewidth=1.5)
    fig, ax = plt.subplots(figsize=(13.8, 6.6))
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 60)
    ax.axis("off")

    def box(
        x: float,
        y: float,
        w: float,
        h: float,
        title: str,
        body: str = "",
        fc: str = "white",
        ec: str = PALETTE["ink"],
        lw: float = 1.5,
        title_color: str = PALETTE["ink"],
        body_color: str = "#3A3A3A",
        title_fs: float = 10.1,
        body_fs: float = 8.4,
        title_y_frac: float = 0.73,
        body_y_frac: float = 0.31,
        zorder: int = 3,
    ) -> None:
        patch = FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0.35,rounding_size=1.1",
            facecolor=fc,
            edgecolor=ec,
            linewidth=lw,
            zorder=zorder,
        )
        ax.add_patch(patch)
        if body:
            ax.text(x + w / 2, y + h * title_y_frac, title, ha="center", va="center", fontsize=title_fs, fontweight="bold", color=title_color, zorder=zorder + 1)
            ax.text(x + w / 2, y + h * body_y_frac, body, ha="center", va="center", fontsize=body_fs, color=body_color, linespacing=1.30, zorder=zorder + 1)
        else:
            ax.text(x + w / 2, y + h / 2, title, ha="center", va="center", fontsize=title_fs, fontweight="bold", color=title_color, linespacing=1.25, zorder=zorder + 1)

    def arrow(x1: float, y1: float, x2: float, y2: float, color: str = "#444444", lw: float = 1.7, rad: float = 0.0) -> None:
        ax.add_patch(
            FancyArrowPatch(
                (x1, y1),
                (x2, y2),
                arrowstyle="-|>,head_length=6.5,head_width=3.8",
                color=color,
                linewidth=lw,
                connectionstyle=f"arc3,rad={rad}",
                zorder=4,
            )
        )

    ax.text(
        50,
        58.0,
        "Gita: Version-Aware Entity-Lineage Retrieval vs. Raw File-Scanning Code Review",
        ha="center",
        va="center",
        fontsize=12.8,
        fontweight="bold",
        color=PALETTE["ink"],
    )

    ax.add_patch(
        FancyBboxPatch(
            (1.2, 34.5), 97.6, 20.6,
            boxstyle="round,pad=0.3,rounding_size=1.4",
            facecolor="#FAF8F8", edgecolor=PALETTE["red_2"], linewidth=1.5, linestyle="--", zorder=1,
        )
    )
    ax.text(2.8, 53.2, "A. Baseline Agent  (Raw Git + File Scanning, 9 tools)", ha="left", va="center", fontsize=10.8, fontweight="bold", color=PALETTE["red_strong"], zorder=2)

    ax.add_patch(
        FancyBboxPatch(
            (1.2, 1.5), 97.6, 30.6,
            boxstyle="round,pad=0.3,rounding_size=1.4",
            facecolor="#F3F7FC", edgecolor=PALETTE["blue_secondary"], linewidth=1.7, zorder=1,
        )
    )
    ax.text(2.8, 30.2, "B. Gita Agent  (Persistent Schema v4 Entity-Lineage Index + Semantic MCP Tools, 10 tools)", ha="left", va="center", fontsize=10.8, fontweight="bold", color=PALETTE["blue_main"], zorder=2)

    box(3.0, 38.0, 15.5, 12.2, "Pull Request", "base..head commit range\n40 OSS PRs, 24 repos\n7 languages, zero-leakage", fc="white", ec=PALETTE["neutral_dark"])
    box(22.5, 38.0, 21.0, 12.2, "Raw Line Diff & History", "git_diff / git_diff_stat\ngit_log / git_show_commit / blame\nFormatting & import noise", fc="#FFF3F2", ec=PALETTE["red_strong"], title_color=PALETTE["red_strong"])
    box(47.8, 38.0, 24.0, 12.2, "Unstructured File Scanning", "Repeated read_file & search_code\n49%–71% of tool tokens = file dumps\nContext saturation on large PRs", fc=PALETTE["red_1"], ec=PALETTE["red_strong"], title_color=PALETTE["red_strong"])
    box(76.2, 38.0, 20.8, 12.2, "Primary Baseline (Opus 5.5)", "16,655 uncached tok | 59.6 s\n29.2% Micro F1 | 39.2% Prec.\n0.1750 F1 / 10k tokens", fc="white", ec=PALETTE["neutral_dark"])

    arrow(18.9, 44.1, 22.1, 44.1, color=PALETTE["neutral_dark"])
    arrow(43.9, 44.1, 47.4, 44.1, color=PALETTE["red_strong"])
    arrow(72.2, 44.1, 75.8, 44.1, color=PALETTE["red_strong"])

    box(3.0, 15.6, 15.5, 12.2, "Pull Request", "Same base..head range\nSame LLM & clip (18.5k)\nOrder-counterbalanced", fc="white", ec=PALETTE["blue_main"])
    box(22.5, 15.6, 21.0, 12.2, "Semantic Diff & Impact", "gita_diff: noise-filtered AST diff\n+ unmodified external callers\ngita_impact: co-changed siblings", fc="white", ec=PALETTE["blue_main"], lw=1.7, title_color=PALETTE["blue_main"])
    box(47.8, 15.6, 24.0, 12.2, "Targeted Entity Retrieval", "gita_show / gita_entity / gita_context\nExact 1-based bodies & churn risk\n100% indexed (0 raw fallback)", fc=PALETTE["green_1"], ec=PALETTE["green_dark"], lw=1.7, title_color=PALETTE["green_dark"])
    box(76.2, 15.6, 20.8, 12.2, "Primary Gita (Opus 5.5)", "14,439 tok (-13.3%**) | 58.1 s (-2.6%)\n31.8% F1 (+2.7pp) | 46.8% P (+7.6pp)\n0.2204 F1 / 10k tok (+25.9%)", fc="white", ec=PALETTE["blue_main"], lw=1.9, title_color=PALETTE["blue_main"])

    box(
        3.0, 3.0, 42.0, 9.2,
        "Schema v4 Persistent SQLite Index  (Amortized Offline)",
        "AST entities (functions, classes, methods) • Stable cross-commit lineages\nStatic caller graph • Historical co-change coupling • 40/40 zero-leakage",
        fc=PALETTE["blue_light"], ec=PALETTE["blue_main"], lw=1.7,
        title_color=PALETTE["blue_main"], title_fs=9.4, body_fs=8.0, title_y_frac=0.76, body_y_frac=0.31,
    )
    box(
        48.5, 3.0, 48.5, 9.2,
        "Cross-Model Validation  (Claude Opus 5.5 + GPT-6.1-Sol, n = 80 Paired)",
        "Pooled uncached tokens: -13.9% (p = 1.0e-6)  •  Billing tokens: -9.5% (p = 0.002)\nLarge PRs (>134 LOC, n=40): +4.65 pp Macro F1 (p = 0.018) & -12.5% tokens",
        fc=PALETTE["amber_light"], ec=PALETTE["amber"], lw=1.4,
        title_color="#8A5700", body_color="#4A3500", title_fs=9.4, body_fs=8.1, title_y_frac=0.76, body_y_frac=0.31,
    )

    arrow(18.9, 21.7, 22.1, 21.7, color=PALETTE["blue_main"])
    arrow(43.9, 21.7, 47.4, 21.7, color=PALETTE["blue_main"])
    arrow(72.2, 21.7, 75.8, 21.7, color=PALETTE["green_dark"])
    arrow(32.5, 12.6, 32.5, 15.2, color=PALETTE["blue_main"], lw=1.7)
    arrow(41.5, 12.6, 54.0, 15.2, color=PALETTE["blue_main"], lw=1.6, rad=-0.10)

    return save_figure(fig, out_dir, "fig01_architecture_comparison")


# ---------------------------------------------------------------------------
# Figure 2: Headline Results (Primary Quality + Cross-Model Cost & Efficiency)
# ---------------------------------------------------------------------------
def make_fig02_headline(opus: dict[str, Any], gpt: dict[str, Any], out_dir: Path) -> list[Path]:
    apply_publication_style(font_size=10.8, axes_linewidth=1.6)
    so = opus["summary"]
    sg = gpt["summary"]

    fig = plt.figure(figsize=(17.2, 5.4))
    gs = fig.add_gridspec(1, 3, width_ratios=[1.18, 1.52, 0.96], wspace=0.56)
    ax1 = fig.add_subplot(gs[0])
    ax2 = fig.add_subplot(gs[1])
    ax3 = fig.add_subplot(gs[2])

    # ---- Panel (a): Primary Model (Claude Opus 5.5) Review Quality ----
    metrics = ["Micro\nF1", "Macro\nF1", "Micro\nPrec.", "Macro\nPrec.", "Micro\nRec."]
    git_vals = [
        so["arms"]["git"]["micro_balanced_score"] * 100,
        so["arms"]["git"]["macro_balanced_score"] * 100,
        so["arms"]["git"]["micro_precision"] * 100,
        so["arms"]["git"]["macro_precision"] * 100,
        so["arms"]["git"]["micro_recall"] * 100,
    ]
    gita_vals = [
        so["arms"]["git_gita"]["micro_balanced_score"] * 100,
        so["arms"]["git_gita"]["macro_balanced_score"] * 100,
        so["arms"]["git_gita"]["micro_precision"] * 100,
        so["arms"]["git_gita"]["macro_precision"] * 100,
        so["arms"]["git_gita"]["micro_recall"] * 100,
    ]

    x = np.arange(len(metrics))
    w = 0.36
    b1 = ax1.bar(x - w / 2, git_vals, w, label="Raw Git", color=PALETTE["neutral"], edgecolor=PALETTE["ink"], linewidth=1.25)
    b2 = ax1.bar(x + w / 2, gita_vals, w, label="Gita (Indexed)", color=PALETTE["blue_main"], edgecolor=PALETTE["ink"], linewidth=1.25)

    for bar in b1:
        v = bar.get_height()
        ax1.text(bar.get_x() + bar.get_width() / 2 - 0.03, v + 0.8, f"{v:.1f}", ha="center", va="bottom", fontsize=7.9, color=PALETTE["neutral_dark"])
    for bar, gv, iv in zip(b2, git_vals, gita_vals):
        v = bar.get_height()
        diff = iv - gv
        ax1.text(bar.get_x() + bar.get_width() / 2 + 0.03, v + 0.8, f"{v:.1f}", ha="center", va="bottom", fontsize=8.1, fontweight="bold", color=PALETTE["blue_main"])
        ax1.text(bar.get_x() + bar.get_width() / 2 - w / 2, max(gv, iv) + 4.4, f"{diff:+.1f}pp", ha="center", va="bottom", fontsize=8.1, fontweight="bold", color=PALETTE["green_dark"])

    ax1.set_xticks(x)
    ax1.set_xticklabels(metrics)
    ax1.set_ylabel("Score (%)")
    ax1.set_ylim(0, 66.0)
    ax1.set_title("(a) Review Quality — Claude Opus 5.5 (Primary)", pad=10)
    ax1.legend(loc="upper right", fontsize=8.6)
    ax1.text(
        0.03, 0.96, "All 5 metrics improve\nPR F1 W/T/L: 13W / 18T / 9L",
        transform=ax1.transAxes, ha="left", va="top", fontsize=8.2, color=PALETTE["blue_main"],
        bbox=dict(boxstyle="round,pad=0.28", facecolor=PALETTE["blue_light"], edgecolor=PALETTE["blue_main"], lw=0.9),
    )
    ax1.grid(axis="y", linestyle=":", alpha=0.35, zorder=0)
    ax1.set_axisbelow(True)

    # ---- Panel (b): Cross-Model Relative Cost & Latency Changes ----
    cost_specs = [
        ("Uncached Input Tok", "unc_g", "unc_i"),
        ("Tool Output Tok", "tt_g", "tt_i"),
        ("Billing-Weighted Tok", "bill_g", "bill_i"),
        ("Output Tokens", "out_g", "out_i"),
        ("Agent Turns / PR", "turns_g", "turns_i"),
        ("LLM Inference Time", "llm_s_g", "llm_s_i"),
    ]
    y_pos = np.arange(len(cost_specs))[::-1]
    bh = 0.34

    ax2.axvline(0, color=PALETTE["ink"], linewidth=1.2, zorder=2)

    for dset, lbl, col, y_off in [
        (opus, "Claude Opus 5.5 (Primary)", PALETTE["blue_main"], bh / 2),
        (gpt, "GPT-6.1-Sol (Replication)", PALETTE["teal"], -bh / 2),
    ]:
        pcts, lo_e, hi_e, pvals = [], [], [], []
        for _, kg, ki in cost_specs:
            a = np.array([r[kg] for r in dset["rows"]], float)
            b = np.array([r[ki] for r in dset["rows"]], float)
            pct = (b.sum() - a.sum()) / a.sum() * 100.0
            lo, hi = bootstrap_ci_pct(a, b)
            pv = wilcoxon_p(b - a)
            pcts.append(pct)
            lo_e.append(pct - lo)
            hi_e.append(hi - pct)
            pvals.append(pv)

        ys = y_pos + y_off
        ax2.barh(ys, pcts, height=bh, color=col, edgecolor=PALETTE["ink"], linewidth=1.05, label=lbl, zorder=3)
        ax2.errorbar(pcts, ys, xerr=[lo_e, hi_e], fmt="none", ecolor=PALETTE["ink"], elinewidth=1.1, capsize=2.4, zorder=4)
        for yp, pct, le, he, pv in zip(ys, pcts, lo_e, hi_e, pvals):
            st = sig_stars(pv)
            tag = f"{pct:+.1f}%{st}" if st != "n.s." else f"{pct:+.1f}%"
            if pct <= 0:
                ax2.text(pct - le - 0.9, yp, tag, ha="right", va="center", fontsize=7.9, fontweight="bold" if pv < 0.05 else "normal", color=col if pv < 0.05 else PALETTE["ink"])
            else:
                ax2.text(pct + he + 0.9, yp, tag, ha="left", va="center", fontsize=7.9, color=PALETTE["neutral_dark"])

    ax2.set_yticks(y_pos)
    ax2.set_yticklabels([c[0] for c in cost_specs])
    ax2.set_xlabel("Relative Change: Gita vs. Raw Git (%)")
    ax2.set_xlim(-40, 19.5)
    ax2.set_title("(b) Cross-Model Cost & Latency Reduction", pad=10)
    ax2.legend(loc="lower left", fontsize=8.3, frameon=True, facecolor="white", edgecolor=PALETTE["neutral"], framealpha=0.92)
    ax2.text(
        0.5, -0.17,
        "Lower is better  •  95% bootstrap CI  •  Wilcoxon: *** p<0.001, ** p<0.01, * p<0.05",
        transform=ax2.transAxes, fontsize=8.0, color=PALETTE["neutral_dark"], ha="center", va="top",
    )
    ax2.grid(axis="x", linestyle=":", alpha=0.35, zorder=0)
    ax2.set_axisbelow(True)

    # ---- Panel (c): Quality per 10k Uncached Tokens (Both Models) ----
    eff_o_g = so["arms"]["git"]["micro_balanced_score"] / (so["arms"]["git"]["mean_uncached_input_tokens"] / 10_000.0)
    eff_o_i = so["arms"]["git_gita"]["micro_balanced_score"] / (so["arms"]["git_gita"]["mean_uncached_input_tokens"] / 10_000.0)
    eff_g_g = sg["arms"]["git"]["micro_balanced_score"] / (sg["arms"]["git"]["mean_uncached_input_tokens"] / 10_000.0)
    eff_g_i = sg["arms"]["git_gita"]["micro_balanced_score"] / (sg["arms"]["git_gita"]["mean_uncached_input_tokens"] / 10_000.0)

    xm = np.arange(2)
    wm = 0.34
    ax3.bar(xm - wm / 2, [eff_o_g, eff_g_g], wm, color=PALETTE["neutral"], edgecolor=PALETTE["ink"], linewidth=1.25, zorder=3)
    ax3.bar(xm + wm / 2, [eff_o_i, eff_g_i], wm, color=[PALETTE["blue_main"], PALETTE["teal"]], edgecolor=PALETTE["ink"], linewidth=1.25, zorder=3)

    for idx_m, (vg, vi, col) in enumerate([(eff_o_g, eff_o_i, PALETTE["blue_main"]), (eff_g_g, eff_g_i, PALETTE["teal"])]):
        gain = (vi - vg) / vg * 100.0
        ax3.text(idx_m - wm / 2, vg + 0.005, f"{vg:.3f}", ha="center", va="bottom", fontsize=8.2, color=PALETTE["neutral_dark"])
        ax3.text(idx_m + wm / 2, vi + 0.005, f"{vi:.3f}", ha="center", va="bottom", fontsize=8.4, fontweight="bold", color=col)
        ax3.text(
            idx_m, max(vg, vi) + 0.032, f"+{gain:.1f}%",
            ha="center", va="center", fontsize=10.0, fontweight="bold", color=PALETTE["green_dark"],
            bbox=dict(boxstyle="round,pad=0.24", facecolor=PALETTE["green_1"], edgecolor=PALETTE["green_dark"], lw=1.1),
        )

    ax3.set_xticks(xm)
    ax3.set_xticklabels(["Claude Opus 5.5\n(Primary)", "GPT-6.1-Sol\n(Replication)"], fontweight="bold")
    ax3.set_ylabel("Micro F1 per 10k Uncached Tokens")
    ax3.set_ylim(0, 0.295)
    ax3.set_title("(c) Quality-per-Token Efficiency", pad=10)
    ax3.legend(
        handles=[
            mpatches.Patch(facecolor=PALETTE["neutral"], edgecolor=PALETTE["ink"], lw=1.0, label="Raw Git"),
            mpatches.Patch(facecolor=PALETTE["blue_main"], edgecolor=PALETTE["ink"], lw=1.0, label="Gita (Opus 5.5)"),
            mpatches.Patch(facecolor=PALETTE["teal"], edgecolor=PALETTE["ink"], lw=1.0, label="Gita (GPT-6.1-Sol)"),
        ],
        loc="upper right", fontsize=8.0,
    )
    ax3.grid(axis="y", linestyle=":", alpha=0.35, zorder=0)
    ax3.set_axisbelow(True)

    return save_figure(fig, out_dir, "fig02_headline_results")


# ---------------------------------------------------------------------------
# Figure 3: Primary Model (Claude Opus 5.5) Per-PR Distribution & Outcomes
# ---------------------------------------------------------------------------
def make_fig03_per_pr_savings(opus: dict[str, Any], out_dir: Path) -> list[Path]:
    apply_publication_style(font_size=11.3, axes_linewidth=1.6)
    rows = opus["rows"]
    sorted_rows = sorted(rows, key=lambda r: r["unc_pct"])

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14.6, 5.3), gridspec_kw={"width_ratios": [1.35, 1.0], "wspace": 0.25})

    # ---- Panel (a): Ranked Waterfall on Claude Opus 5.5 ----
    xs = np.arange(len(sorted_rows))
    vals = np.array([r["unc_pct"] for r in sorted_rows])
    bar_colors = [PALETTE["blue_main"] if v < 0 else PALETTE["red_strong"] for v in vals]

    ax1.bar(xs, vals, width=0.76, color=bar_colors, edgecolor=PALETTE["ink"], linewidth=0.75, zorder=3)
    ax1.axhline(0, color=PALETTE["ink"], linewidth=1.2, zorder=4)

    mean_pct = (sum(r["unc_i"] for r in rows) - sum(r["unc_g"] for r in rows)) / sum(r["unc_g"] for r in rows) * 100.0
    med_pct = float(np.median(vals))
    ax1.axhline(mean_pct, color=PALETTE["green_dark"], linestyle="--", linewidth=1.6, zorder=4, label=f"Mean ({mean_pct:.1f}%)")
    ax1.axhline(med_pct, color=PALETTE["amber"], linestyle=":", linewidth=1.8, zorder=4, label=f"Median ({med_pct:.1f}%)")

    n_win = sum(1 for r in rows if r["f1_i"] > r["f1_g"] + 1e-6)
    n_loss = sum(1 for r in rows if r["f1_i"] < r["f1_g"] - 1e-6)
    n_tie = len(rows) - n_win - n_loss
    n_saved = sum(1 for r in rows if r["unc_i"] < r["unc_g"])

    win_plotted, loss_plotted = False, False
    for idx_s, r in enumerate(sorted_rows):
        if r["f1_i"] > r["f1_g"] + 1e-6:
            ax1.scatter(
                idx_s,
                r["unc_pct"] - 4.0 if r["unc_pct"] < 0 else r["unc_pct"] + 4.0,
                marker="*", s=110, color="#F2B705", edgecolor=PALETTE["ink"], linewidth=0.65, zorder=5,
                label=f"Gita F1 Win (n={n_win})" if not win_plotted else None,
            )
            win_plotted = True
        elif r["f1_i"] < r["f1_g"] - 1e-6:
            ax1.scatter(
                idx_s,
                r["unc_pct"] - 4.0 if r["unc_pct"] < 0 else r["unc_pct"] + 4.0,
                marker="X", s=58, color=PALETTE["red_strong"], edgecolor="white", linewidth=0.6, zorder=5,
                label=f"Git F1 Win (n={n_loss})" if not loss_plotted else None,
            )
            loss_plotted = True

    ax1.text(
        0.8, 79.0,
        f"Claude Opus 5.5 (Primary, n = 40 PRs)\n"
        f"{n_saved}/40 save uncached tokens (-13.3%, p = 0.0058)\n"
        f"PR F1: {n_win}W / {n_tie}T / {n_loss}L  (+3.30 pp Macro F1)",
        fontsize=8.9, ha="left", va="top",
        bbox=dict(boxstyle="round,pad=0.42", facecolor=PALETTE["blue_light"], edgecolor=PALETTE["blue_main"], lw=1.2),
    )

    ax1.set_xlabel("PRs Ranked by Uncached Token Savings (1 = Best Savings, 40 = Highest Overhead)")
    ax1.set_ylabel("Uncached Input Token Change (%)")
    ax1.set_xlim(-1, 40)
    ax1.set_ylim(-60, 86)
    ax1.set_xticks([0, 9, 19, 29, 39])
    ax1.set_xticklabels(["1", "10", "20", "30", "40"])
    ax1.set_title("(a) Per-PR Uncached Token Change — Claude Opus 5.5", pad=10)
    ax1.legend(loc="lower right", fontsize=8.4, ncol=2)
    ax1.grid(axis="y", linestyle=":", alpha=0.35, zorder=0)
    ax1.set_axisbelow(True)

    # ---- Panel (b): Paired Scatter on Claude Opus 5.5 ----
    xg = np.array([r["unc_g"] / 1000.0 for r in rows])
    yi = np.array([r["unc_i"] / 1000.0 for r in rows])
    lim = max(xg.max(), yi.max()) * 1.08

    ax2.fill_between([0, lim], [0, 0], [0, lim], color=PALETTE["green_1"], alpha=0.45, zorder=1)
    ax2.plot([0, lim], [0, lim], linestyle="--", color=PALETTE["ink"], linewidth=1.4, zorder=2, label="Parity (y = x)")

    for cat, mask_fn, mk, sz, col in [
        (f"F1 Tie ({n_tie} PRs)", lambda r: abs(r["f1_i"] - r["f1_g"]) <= 1e-6, "o", 54, PALETTE["blue_secondary"]),
        (f"Gita F1 Win ({n_win} PRs)", lambda r: r["f1_i"] > r["f1_g"] + 1e-6, "*", 175, "#F2B705"),
        (f"Git F1 Win ({n_loss} PRs)", lambda r: r["f1_i"] < r["f1_g"] - 1e-6, "^", 80, PALETTE["red_strong"]),
    ]:
        sub = [r for r in rows if mask_fn(r)]
        ax2.scatter(
            [r["unc_g"] / 1000.0 for r in sub],
            [r["unc_i"] / 1000.0 for r in sub],
            marker=mk, s=sz, color=col, edgecolor=PALETTE["ink"], linewidth=0.85, alpha=0.92,
            zorder=4 if mk != "*" else 5, label=cat,
        )

    by_id = {r["task_id"]: r for r in rows}
    callouts = [
        (by_id["ClickHouse__ClickHouse__75218"], "ClickHouse #75218\n(-42% tok, +50pp F1)", (22, -16)),
        (by_id["gofr-dev__gofr__1395"], "gofr #1395\n(-52% tok)", (-70, 22)),
        (by_id["microsoft__typescript-go__698"], "typescript-go #698\n(-26% tok, +7pp F1)", (22, -26)),
        (by_id["FreeCAD__FreeCAD__19426"], "FreeCAD #19426\n(-26% tok, +2pp F1)", (-108, 34)),
    ]
    for r, lbl, offset in callouts:
        ax2.annotate(
            lbl,
            xy=(r["unc_g"] / 1000.0, r["unc_i"] / 1000.0),
            xytext=offset, textcoords="offset points", fontsize=8.0, color=PALETTE["ink"],
            arrowprops=dict(arrowstyle="->", color=PALETTE["neutral_dark"], lw=1.0),
            bbox=dict(boxstyle="round,pad=0.22", facecolor="white", edgecolor=PALETTE["neutral"], alpha=0.95),
            zorder=6,
        )

    ax2.text(lim * 0.72, lim * 0.10, f"Gita cheaper\n({n_saved} / 40 PRs)", ha="center", va="center", fontsize=9.6, fontweight="bold", color=PALETTE["green_dark"])
    ax2.text(lim * 0.22, lim * 0.74, f"Raw Git cheaper\n({40 - n_saved} / 40 PRs)", ha="center", va="center", fontsize=8.8, fontweight="bold", color=PALETTE["red_strong"])
    ax2.set_xlim(0, lim)
    ax2.set_ylim(0, lim)
    ax2.set_xlabel("Raw Git Uncached Input Tokens (k)")
    ax2.set_ylabel("Gita Uncached Input Tokens (k)")
    ax2.set_title("(b) Paired Cost & F1 Outcome — Claude Opus 5.5", pad=10)
    ax2.legend(loc="upper left", fontsize=8.4)
    ax2.grid(linestyle=":", alpha=0.35, zorder=0)
    ax2.set_axisbelow(True)

    return save_figure(fig, out_dir, "fig03_per_pr_savings")


# ---------------------------------------------------------------------------
# Figure 4: Cross-Model Retrieval Mechanism Contrast
# ---------------------------------------------------------------------------
def make_fig04_tool_attribution(opus: dict[str, Any], gpt: dict[str, Any], out_dir: Path) -> list[Path]:
    apply_publication_style(font_size=11.0, axes_linewidth=1.6)

    def bucket_tokens(dset: dict[str, Any], arm_key: str) -> dict[str, float]:
        toks: dict[str, int] = defaultdict(int)
        for r in dset["rows"]:
            for c in r[arm_key]["tool_calls"]:
                toks[c["tool"]] += c.get("output_tokens", int(c.get("output_chars", 0) / 4))
        return {
            "read_file": toks["read_file"] / 1000.0,
            "search": (toks["search_code"] + toks["list_files"]) / 1000.0,
            "diff": (toks["git_diff"] + toks["git_diff_stat"] + toks["gita_diff"]) / 1000.0,
            "history": (toks["git_log"] + toks["git_show_commit"] + toks["git_blame"]) / 1000.0,
            "gita_sem": (toks["gita_entity"] + toks["gita_context"] + toks["gita_show"] + toks["gita_impact"] + toks["gita_related"]) / 1000.0,
        }

    def tool_counts(dset: dict[str, Any], arm_key: str) -> dict[str, int]:
        cnts: dict[str, int] = defaultdict(int)
        for r in dset["rows"]:
            for c in r[arm_key]["tool_calls"]:
                cnts[c["tool"]] += 1
        return cnts

    o_git, o_gita = bucket_tokens(opus, "rg"), bucket_tokens(opus, "ri")
    g_git, g_gita = bucket_tokens(gpt, "rg"), bucket_tokens(gpt, "ri")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.4, 5.5), gridspec_kw={"width_ratios": [1.30, 1.0], "wspace": 0.34})

    # ---- Panel (a): Dual-Model Stacked Tool-Output Bars ----
    bars_spec = [
        ("Opus 5.5\nRaw Git", o_git, 3.0),
        ("Opus 5.5\nGita", o_gita, 2.2),
        ("GPT-6.1-Sol\nRaw Git", g_git, 0.9),
        ("GPT-6.1-Sol\nGita", g_gita, 0.1),
    ]
    seg_meta = [
        ("read_file", "read_file (full/range reads)", PALETTE["red_strong"]),
        ("search", "search_code & list_files", PALETTE["neutral"]),
        ("diff", "Diff (git_diff vs gita_diff)", PALETTE["amber"]),
        ("history", "Raw git history (log/show/blame)", PALETTE["violet"]),
        ("gita_sem", "Gita semantic tools (entity/ctx/show/impact)", PALETTE["blue_main"]),
    ]

    ax1.axhline(1.55, color=PALETTE["neutral"], linestyle="--", linewidth=1.1, zorder=1)
    bar_h = 0.52
    plotted_lbls: set[str] = set()
    for _, bdict, yp in bars_spec:
        left = 0.0
        tot = sum(bdict.values())
        for key, lbl, col in seg_meta:
            v = bdict[key]
            if v <= 0.01:
                continue
            ax1.barh(yp, v, left=left, height=bar_h, color=col, edgecolor=PALETTE["ink"], linewidth=1.0, label=lbl if key not in plotted_lbls else None, zorder=3)
            plotted_lbls.add(key)
            if v >= 85:
                tc = "white" if col in (PALETTE["red_strong"], PALETTE["blue_main"], PALETTE["violet"]) else PALETTE["ink"]
                ax1.text(left + v / 2, yp, f"{v:.0f}k", ha="center", va="center", fontsize=8.4, fontweight="bold", color=tc, zorder=4)
            left += v
        if yp == 3.0:
            ax1.text(left + 15, yp, f"{tot:.0f}k tok", ha="left", va="center", fontsize=9.1, fontweight="bold", color=PALETTE["ink"])
        elif yp == 2.2:
            pct = (tot - sum(o_git.values())) / sum(o_git.values()) * 100.0
            ax1.text(left + 15, yp, f"{tot:.0f}k ({pct:+.1f}%*)", ha="left", va="center", fontsize=9.1, fontweight="bold", color=PALETTE["green_dark"])
        elif yp == 0.9:
            ax1.text(left + 15, yp, f"{tot:.0f}k tok", ha="left", va="center", fontsize=9.1, fontweight="bold", color=PALETTE["ink"])
        else:
            pct = (tot - sum(g_git.values())) / sum(g_git.values()) * 100.0
            ax1.text(left + 15, yp, f"{tot:.0f}k ({pct:+.1f}%***)", ha="left", va="center", fontsize=9.1, fontweight="bold", color=PALETTE["green_dark"])

    ax1.text(
        525, 2.60,
        "Minimalist Agent (Opus 5.5: 8.5→8.0 calls/PR)\nDiff tokens -23.7%  •  search_code -29.4%",
        ha="left", va="center", fontsize=8.4, fontweight="bold", color=PALETTE["blue_main"],
        bbox=dict(boxstyle="round,pad=0.32", facecolor=PALETTE["blue_light"], edgecolor=PALETTE["blue_main"], lw=1.0),
    )
    ax1.text(
        525, 1.38,
        "Exploratory Agent (GPT-6.1-Sol: 28.4→27.2 calls/PR)\nread_file -31.8% (-220k, p=2e-7)  •  git history 127→0",
        ha="left", va="center", fontsize=8.2, fontweight="bold", color=PALETTE["teal"],
        bbox=dict(boxstyle="round,pad=0.30", facecolor=PALETTE["teal_light"], edgecolor=PALETTE["teal"], lw=1.0),
    )

    ax1.set_yticks([0.1, 0.9, 2.2, 3.0])
    ax1.set_yticklabels(["GPT-6.1-Sol\nGita", "GPT-6.1-Sol\nRaw Git", "Opus 5.5\nGita", "Opus 5.5\nRaw Git"], fontweight="bold")
    ax1.set_xlabel("Cumulative Tool Output Across 40 PRs (k tokens)")
    ax1.set_xlim(0, 1210)
    ax1.set_ylim(-0.45, 4.15)
    ax1.set_title("(a) Tool Output Attribution Across Two Agent Styles", pad=10)
    ax1.legend(loc="upper center", bbox_to_anchor=(0.48, 1.01), ncol=2, fontsize=8.0)
    ax1.grid(axis="x", linestyle=":", alpha=0.35, zorder=0)
    ax1.set_axisbelow(True)

    # ---- Panel (b): Per-Category Relative Token Shift (Opus vs GPT) ----
    o_c_gita = tool_counts(opus, "ri")
    g_c_gita = tool_counts(gpt, "ri")

    cats = [
        ("Diff Tool Output\n(git_diff → gita_diff)", (o_gita["diff"] - o_git["diff"]) / o_git["diff"] * 100.0, (g_gita["diff"] - g_git["diff"]) / g_git["diff"] * 100.0),
        ("search_code +\nlist_files Output", (o_gita["search"] - o_git["search"]) / o_git["search"] * 100.0, (g_gita["search"] - g_git["search"]) / g_git["search"] * 100.0),
        ("read_file\nOutput Tokens", (o_gita["read_file"] - o_git["read_file"]) / o_git["read_file"] * 100.0, (g_gita["read_file"] - g_git["read_file"]) / g_git["read_file"] * 100.0),
        ("Total Tool\nOutput Tokens", (sum(o_gita.values()) - sum(o_git.values())) / sum(o_git.values()) * 100.0, (sum(g_gita.values()) - sum(g_git.values())) / sum(g_git.values()) * 100.0),
    ]
    y2 = np.arange(len(cats))[::-1]
    bh2 = 0.34
    ax2.axvline(0, color=PALETTE["ink"], linewidth=1.2, zorder=2)

    o_vals = [c[1] for c in cats]
    g_vals = [c[2] for c in cats]
    ax2.barh(y2 + bh2 / 2, o_vals, height=bh2, color=PALETTE["blue_main"], edgecolor=PALETTE["ink"], linewidth=1.05, label="Claude Opus 5.5 (Primary)", zorder=3)
    ax2.barh(y2 - bh2 / 2, g_vals, height=bh2, color=PALETTE["teal"], edgecolor=PALETTE["ink"], linewidth=1.05, label="GPT-6.1-Sol (Replication)", zorder=3)

    for yp, ov, gv in zip(y2, o_vals, g_vals):
        ax2.text(ov - 0.9 if ov < 0 else ov + 0.9, yp + bh2 / 2, f"{ov:+.1f}%", ha="right" if ov < 0 else "left", va="center", fontsize=8.4, fontweight="bold", color=PALETTE["blue_main"])
        ax2.text(gv - 0.9 if gv < 0 else gv + 0.9, yp - bh2 / 2, f"{gv:+.1f}%", ha="right" if gv < 0 else "left", va="center", fontsize=8.4, fontweight="bold", color=PALETTE["teal"])

    ax2.text(
        -42.0, -0.58,
        f"Indexed Gita Calls (100% indexed, 0 fallbacks):\n"
        f"Opus 5.5: gita_diff={o_c_gita['gita_diff']}, show={o_c_gita['gita_show']}, impact={o_c_gita['gita_impact']}, ctx={o_c_gita['gita_context']}\n"
        f"GPT-6.1:  diff={g_c_gita['gita_diff']}, ctx={g_c_gita['gita_context']}, entity={g_c_gita['gita_entity']}, impact={g_c_gita['gita_impact']}, show={g_c_gita['gita_show']}",
        fontsize=7.9, ha="left", va="top", color=PALETTE["ink"],
        bbox=dict(boxstyle="round,pad=0.32", facecolor="#F8F9FB", edgecolor=PALETTE["neutral"], lw=1.0),
    )

    ax2.set_yticks(y2)
    ax2.set_yticklabels([c[0] for c in cats])
    ax2.set_xlabel("Relative Output Token Change (%)")
    ax2.set_xlim(-44, 15)
    ax2.set_ylim(-1.42, 4.18)
    ax2.set_title("(b) Where Each Model Extracts Savings", pad=10)
    ax2.legend(loc="upper center", bbox_to_anchor=(0.48, 1.01), ncol=2, fontsize=8.2)
    ax2.grid(axis="x", linestyle=":", alpha=0.35, zorder=0)
    ax2.set_axisbelow(True)

    return save_figure(fig, out_dir, "fig04_tool_attribution")


# ---------------------------------------------------------------------------
# Figure 5: Cross-Model Diff-Size Regime Shift & Primary Language/Context Gains
# ---------------------------------------------------------------------------
def make_fig05_regime_and_languages(opus: dict[str, Any], gpt: dict[str, Any], out_dir: Path) -> list[Path]:
    apply_publication_style(font_size=11.0, axes_linewidth=1.6)

    def split_stats(rows_list: list[dict[str, Any]]) -> dict[str, Any]:
        f1d = np.array([r["f1_i"] - r["f1_g"] for r in rows_list])
        pd = np.array([r["p_i"] - r["p_g"] for r in rows_list])
        ug = np.array([r["unc_g"] for r in rows_list], float)
        ui = np.array([r["unc_i"] for r in rows_list], float)
        return {
            "f1": float(f1d.mean()),
            "f1_p": wilcoxon_p(f1d),
            "p": float(pd.mean()),
            "p_p": wilcoxon_p(pd),
            "tok": float((ui.sum() - ug.sum()) / ug.sum() * 100.0),
            "tok_p": wilcoxon_p(ui - ug),
            "saved": int((ui < ug).sum()),
            "n": len(rows_list),
        }

    o_sm = split_stats([r for r in opus["rows"] if r["loc"] <= 134])
    o_lg = split_stats([r for r in opus["rows"] if r["loc"] > 134])
    g_sm = split_stats([r for r in gpt["rows"] if r["loc"] <= 134])
    g_lg = split_stats([r for r in gpt["rows"] if r["loc"] > 134])
    p_sm = split_stats([r for r in opus["rows"] + gpt["rows"] if r["loc"] <= 134])
    p_lg = split_stats([r for r in opus["rows"] + gpt["rows"] if r["loc"] > 134])

    fig = plt.figure(figsize=(15.6, 6.0))
    outer = fig.add_gridspec(1, 2, width_ratios=[1.18, 1.02], wspace=0.28)
    left_gs = outer[0].subgridspec(2, 1, hspace=0.16)
    ax_top = fig.add_subplot(left_gs[0])
    ax_bot = fig.add_subplot(left_gs[1], sharex=ax_top)
    ax_lang = fig.add_subplot(outer[1])

    # ---- Left: Cross-Model Regime Transition (Small/Med vs Large) ----
    groups = [
        ("Opus 5.5\nSmall\n(n=20)", o_sm),
        ("GPT-6.1\nSmall\n(n=20)", g_sm),
        ("Pooled\nSmall\n(n=40)", p_sm),
        ("Opus 5.5\nLarge\n(n=20)", o_lg),
        ("GPT-6.1\nLarge\n(n=20)", g_lg),
        ("Pooled\nLarge\n(n=40)", p_lg),
    ]
    xg = np.arange(len(groups))

    for ax_q in (ax_top, ax_bot):
        ax_q.axvspan(-0.5, 2.5, color=PALETTE["blue_light"], alpha=0.25, zorder=0)
        ax_q.axvspan(2.5, 5.5, color=PALETTE["green_1"], alpha=0.38, zorder=0)
        ax_q.axvline(2.5, color=PALETTE["ink"], linestyle="--", linewidth=1.35, zorder=2)
        ax_q.axhline(0, color=PALETTE["ink"], linewidth=1.1, zorder=2)

    w = 0.36
    f1s = [g[1]["f1"] for g in groups]
    ps = [g[1]["p"] for g in groups]
    f1_cols = [PALETTE["red_2"] if v < 0 else (PALETTE["blue_main"] if i in (0, 3) else (PALETTE["teal"] if i in (1, 4) else PALETTE["green_dark"])) for i, v in enumerate(f1s)]
    p_cols = [PALETTE["neutral"] if abs(v) < 0.05 else PALETTE["green_2"] for v in ps]

    bf = ax_top.bar(xg - w / 2, f1s, w, color=f1_cols, edgecolor=PALETTE["ink"], linewidth=1.1, zorder=3)
    bp = ax_top.bar(xg + w / 2, ps, w, color=p_cols, edgecolor=PALETTE["ink"], linewidth=1.1, zorder=3)

    for i, (bar, v) in enumerate(zip(bf, f1s)):
        st = "*" if (i == 5 and p_lg["f1_p"] < 0.05) else ""
        yo = 0.45 if v >= 0 else -0.55
        va = "bottom" if v >= 0 else "top"
        ax_top.text(bar.get_x() + bar.get_width() / 2, v + yo, f"{v:+.1f}{st}", ha="center", va=va, fontsize=8.2, fontweight="bold", color=PALETTE["green_dark"] if i == 5 else (PALETTE["blue_main"] if v >= 0 else PALETTE["red_strong"]))
    for bar, v in zip(bp, ps):
        yo = 0.45 if v >= 0 else -0.55
        va = "bottom" if v >= 0 else "top"
        ax_top.text(bar.get_x() + bar.get_width() / 2, v + yo, f"{v:+.1f}", ha="center", va=va, fontsize=7.9, color=PALETTE["green_dark"] if v > 0 else PALETTE["neutral_dark"])

    ax_top.text(1.0, 14.3, "Small / Med PRs (<=134 LOC)\nEfficiency Regime (-15.9%*** tok)", ha="center", va="top", fontsize=8.3, fontweight="bold", color=PALETTE["blue_main"])
    ax_top.text(4.0, 14.3, "Large PRs (>134 LOC)\nPooled: +4.65 pp F1 (p=0.018*) & -12.5%*** tok", ha="center", va="top", fontsize=8.2, fontweight="bold", color=PALETTE["green_dark"])

    ax_top.set_ylabel("Quality Δ (pp)")
    ax_top.set_ylim(-4.8, 17.8)
    ax_top.set_title("(a) Cross-Model Diff-Size Regime Shift", pad=10)
    ax_top.legend(
        handles=[
            mpatches.Patch(facecolor=PALETTE["blue_main"], edgecolor=PALETTE["ink"], lw=0.9, label="Macro F1 Δ (pp)"),
            mpatches.Patch(facecolor=PALETTE["green_2"], edgecolor=PALETTE["ink"], lw=0.9, label="Macro Precision Δ (pp)"),
        ],
        loc="upper center", bbox_to_anchor=(0.50, 1.02), ncol=2, fontsize=8.2, frameon=False,
    )
    plt.setp(ax_top.get_xticklabels(), visible=False)
    ax_top.grid(axis="y", linestyle=":", alpha=0.3, zorder=0)

    # Bottom: Uncached Token Change (%)
    toks = [g[1]["tok"] for g in groups]
    tok_ps = [g[1]["tok_p"] for g in groups]
    tok_cols = [PALETTE["blue_main"], PALETTE["teal"], PALETTE["green_dark"], PALETTE["blue_main"], PALETTE["teal"], PALETTE["green_dark"]]
    bt = ax_bot.bar(xg, toks, width=0.52, color=tok_cols, edgecolor=PALETTE["ink"], linewidth=1.1, zorder=3)
    for bar, v, pv, (_, st_d) in zip(bt, toks, tok_ps, groups):
        st = sig_stars(pv)
        tag = f"{v:+.1f}%{st if st != 'n.s.' else ''}\n({st_d['saved']}/{st_d['n']})"
        ax_bot.text(bar.get_x() + bar.get_width() / 2, v - 1.1, tag, ha="center", va="top", fontsize=7.9, fontweight="bold", color=PALETTE["ink"])

    ax_bot.set_xticks(xg)
    ax_bot.set_xticklabels([g[0] for g in groups], fontsize=8.5)
    ax_bot.set_ylabel("Uncached Tok Δ (%)")
    ax_bot.set_ylim(-32.5, 4.0)
    ax_bot.grid(axis="y", linestyle=":", alpha=0.3, zorder=0)

    # ---- Right: Primary Model (Claude Opus 5.5) Language Generalization ----
    by_lang: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in opus["rows"]:
        by_lang[r["language"]].append(r)

    lang_rows = []
    for lang, items in by_lang.items():
        tok_pct = (sum(r["unc_i"] for r in items) - sum(r["unc_g"] for r in items)) / sum(r["unc_g"] for r in items) * 100.0
        f1_d = float(np.mean([r["f1_i"] - r["f1_g"] for r in items]))
        saved = sum(1 for r in items if r["unc_i"] < r["unc_g"])
        lang_rows.append((lang, tok_pct, f1_d, saved, len(items)))
    lang_rows.sort(key=lambda t: t[1])

    yl = np.arange(len(lang_rows))[::-1]
    l_pcts = [t[1] for t in lang_rows]
    l_cols = [PALETTE["blue_main"] if p <= -15 else (PALETTE["blue_secondary"] if p <= -5 else (PALETTE["teal"] if p < 0 else PALETTE["red_2"])) for p in l_pcts]

    ax_lang.axvline(0, color=PALETTE["ink"], linewidth=1.2, zorder=2)
    ax_lang.barh(yl, l_pcts, height=0.58, color=l_cols, edgecolor=PALETTE["ink"], linewidth=1.15, zorder=3)

    for yp, (lang, tok_pct, f1_d, saved, n) in zip(yl, lang_rows):
        if tok_pct < 0:
            ax_lang.text(tok_pct - 0.9, yp, f"{tok_pct:+.1f}% ({saved}/{n})", ha="right", va="center", fontsize=8.8, fontweight="bold", color=PALETTE["ink"])
        else:
            ax_lang.text(tok_pct + 0.9, yp, f"{tok_pct:+.1f}%", ha="left", va="center", fontsize=8.6, fontweight="bold", color=PALETTE["red_strong"])
        pill_bg = PALETTE["green_1"] if f1_d > 0.1 else (PALETTE["red_1"] if f1_d < -0.5 else PALETTE["neutral_light"])
        pill_ec = PALETTE["green_dark"] if f1_d > 0.1 else (PALETTE["red_strong"] if f1_d < -0.5 else PALETTE["neutral_dark"])
        pill_fg = PALETTE["green_dark"] if f1_d > 0.1 else (PALETTE["red_strong"] if f1_d < -0.5 else PALETTE["ink"])
        ax_lang.text(
            32.5, yp, f"F1 {f1_d:+.1f} pp",
            ha="left", va="center", fontsize=8.5, fontweight="bold" if abs(f1_d) > 0.5 else "normal", color=pill_fg,
            bbox=dict(boxstyle="round,pad=0.24", facecolor=pill_bg, edgecolor=pill_ec, lw=0.95),
        )

    ax_lang.set_yticks(yl)
    ax_lang.set_yticklabels([f"{t[0]} (n={t[4]})" for t in lang_rows], fontweight="bold")
    ax_lang.set_xlabel("Uncached Input Token Change (%)")
    ax_lang.set_xlim(-47, 51.5)
    ax_lang.set_title("(b) Per-Language Breakdown — Claude Opus 5.5", pad=10)
    ax_lang.text(
        0.5, -0.15,
        "Opus 5.5: File-Level Recall +6.7 pp (22.7%→29.3%)  •  Performance Recall +10.0 pp (15%→25%)",
        transform=ax_lang.transAxes, fontsize=8.2, fontweight="bold", color=PALETTE["blue_main"], ha="center", va="top",
    )
    ax_lang.grid(axis="x", linestyle=":", alpha=0.35, zorder=0)
    ax_lang.set_axisbelow(True)

    return save_figure(fig, out_dir, "fig05_regime_shift_and_languages")


# ---------------------------------------------------------------------------
# Figure 6: Systems Trade-Offs (Cross-Model Latency, Index Cost, Holdout)
# ---------------------------------------------------------------------------
def make_fig06_systems_tradeoffs(opus: dict[str, Any], gpt: dict[str, Any], out_dir: Path) -> list[Path]:
    apply_publication_style(font_size=10.6, axes_linewidth=1.6)
    preps = opus["preps"]

    fig = plt.figure(figsize=(17.2, 5.2))
    gs = fig.add_gridspec(1, 3, width_ratios=[1.04, 0.98, 1.32], wspace=0.52)
    ax1 = fig.add_subplot(gs[0])
    ax2 = fig.add_subplot(gs[1])
    ax3 = fig.add_subplot(gs[2])

    # ---- Panel (a): Cross-Model Wall-Time Decomposition ----
    def time_parts(dset: dict[str, Any]) -> tuple[float, float, float, float]:
        r = dset["rows"]
        return (
            float(np.mean([x["llm_s_g"] for x in r])),
            float(np.mean([x["tool_s_g"] for x in r])),
            float(np.mean([x["llm_s_i"] for x in r])),
            float(np.mean([x["tool_s_i"] for x in r])),
        )

    ol_g, ot_g, ol_i, ot_i = time_parts(opus)
    gl_g, gt_g, gl_i, gt_i = time_parts(gpt)

    xs = [0.0, 0.72, 1.85, 2.57]
    llms = [ol_g, ol_i, gl_g, gl_i]
    tools = [ot_g, ot_i, gt_g, gt_i]
    llm_cols = [PALETTE["neutral"], PALETTE["blue_light"], PALETTE["neutral"], PALETTE["teal_light"]]

    ax1.bar(xs, llms, width=0.56, color=llm_cols, edgecolor=PALETTE["ink"], linewidth=1.2, zorder=3)
    ax1.bar(xs, tools, bottom=llms, width=0.56, color=PALETTE["amber"], edgecolor=PALETTE["ink"], linewidth=1.2, label="Local Tool Latency", zorder=3)

    for xv, lv, tv in zip(xs, llms, tools):
        ax1.text(xv, lv / 2, f"{lv:.1f}s\nLLM", ha="center", va="center", fontsize=8.0, fontweight="bold", color=PALETTE["ink"])
        ax1.text(xv, lv + tv + 1.8, f"{lv + tv:.1f}s", ha="center", va="bottom", fontsize=8.4, fontweight="bold", color=PALETTE["ink"])

    ax1.text(0.36, 72, "Opus 5.5:\n-2.6% wall\n(-8.1%* LLM)", ha="center", va="bottom", fontsize=8.0, fontweight="bold", color=PALETTE["green_dark"],
             bbox=dict(boxstyle="round,pad=0.24", facecolor=PALETTE["green_1"], edgecolor=PALETTE["green_dark"], lw=0.9))
    ax1.text(2.21, 96, "GPT-6.1:\n+13.5s wall\n(88% local SQL)", ha="center", va="bottom", fontsize=7.9, fontweight="bold", color="#6E4400",
             bbox=dict(boxstyle="round,pad=0.24", facecolor=PALETTE["amber_light"], edgecolor=PALETTE["amber"], lw=0.9))

    ax1.set_xticks(xs)
    ax1.set_xticklabels(["Git", "Gita", "Git", "Gita"], fontsize=9.0, fontweight="bold")
    ax1.text(0.36, -15.0, "Opus 5.5\n(Primary)", ha="center", va="top", fontsize=8.6, fontweight="bold", color=PALETTE["blue_main"])
    ax1.text(2.21, -15.0, "GPT-6.1-Sol\n(Replication)", ha="center", va="top", fontsize=8.6, fontweight="bold", color=PALETTE["teal"])
    ax1.set_ylabel("Mean Wall Time per PR (s)")
    ax1.set_xlim(-0.48, 3.05)
    ax1.set_ylim(0, 126)
    ax1.set_title("(a) Wall-Time Decomposition", pad=10)
    ax1.legend(
        handles=[
            mpatches.Patch(facecolor=PALETTE["neutral"], edgecolor=PALETTE["ink"], lw=0.9, label="LLM Inference (Git)"),
            mpatches.Patch(facecolor=PALETTE["blue_light"], edgecolor=PALETTE["ink"], lw=0.9, label="LLM Inference (Gita)"),
            mpatches.Patch(facecolor=PALETTE["amber"], edgecolor=PALETTE["ink"], lw=0.9, label="Local Tool Latency"),
        ],
        loc="upper left", fontsize=7.5, frameon=True, facecolor="white", framealpha=0.90, edgecolor=PALETTE["neutral"],
    )
    ax1.grid(axis="y", linestyle=":", alpha=0.35, zorder=0)
    ax1.set_axisbelow(True)

    # ---- Panel (b): Cold Schema v4 Index Build Cost (Shared, Amortized Once) ----
    mb = np.array([p["index_mb"] for p in preps])
    sec = np.array([p["index_s"] for p in preps])
    modes = [p["indexed_review"]["comparison_mode"] for p in preps]

    for mode, label, col, mk in [
        ("endpoint_diff", "endpoint_diff (n=32)", PALETTE["blue_main"], "o"),
        ("committed_overlay", "committed_overlay (n=8)", PALETTE["teal"], "s"),
    ]:
        m_mb = [m for m, md in zip(mb, modes) if md == mode]
        m_s = [s_v for s_v, md in zip(sec, modes) if md == mode]
        ax2.scatter(m_mb, m_s, s=54, color=col, marker=mk, edgecolor=PALETTE["ink"], linewidth=0.8, alpha=0.88, label=label, zorder=4)

    med_mb = float(np.median(mb))
    med_s = float(np.median(sec))
    ax2.axvline(med_mb, color=PALETTE["neutral_dark"], linestyle=":", linewidth=1.2, zorder=2)
    ax2.axhline(med_s, color=PALETTE["neutral_dark"], linestyle=":", linewidth=1.2, zorder=2)
    ax2.text(
        med_mb * 1.15, med_s * 0.40,
        f"Median one-time build:\n{med_s:.0f} s  •  {med_mb:.0f} MB\nReused by both models\n(40/40 zero-leakage)",
        fontsize=8.1, ha="left", va="center",
        bbox=dict(boxstyle="round,pad=0.30", facecolor=PALETTE["blue_light"], edgecolor=PALETTE["blue_main"], lw=1.0),
    )
    ax2.set_xscale("log")
    ax2.set_yscale("log")
    ax2.set_xlabel("Schema v4 SQLite Index Size (MB, log)")
    ax2.set_ylabel("Cold Index Build Time (s, log)")
    ax2.set_title("(b) Amortized One-Time Index Build", pad=10)
    ax2.legend(loc="upper left", fontsize=8.1)
    ax2.grid(which="major", linestyle=":", alpha=0.35, zorder=0)
    ax2.set_axisbelow(True)

    # ---- Panel (c): Cross-Model Holdout & Order-Counterbalance Integrity ----
    subset_defs = [
        ("Full Corpus (n=40)", lambda r: True),
        ("Unseen Holdout 9–40 (n=32)", lambda r: r["idx"] >= 8),
        ("Dev-Exposed 1–8 (n=8)", lambda r: r["idx"] < 8),
        ("Order: Git First (n=20)", lambda r: r["order"] == "git_first"),
        ("Order: Gita First (n=20)", lambda r: r["order"] == "gita_first"),
    ]
    y3 = np.arange(len(subset_defs))[::-1]
    bh3 = 0.34
    ax3.axvline(0, color=PALETTE["ink"], linewidth=1.2, zorder=2)

    for dset, lbl, col, y_off in [
        (opus, "Claude Opus 5.5 (Primary)", PALETTE["blue_main"], bh3 / 2),
        (gpt, "GPT-6.1-Sol (Replication)", PALETTE["teal"], -bh3 / 2),
    ]:
        pcts, lo_e, hi_e, pvals = [], [], [], []
        for _, fn in subset_defs:
            sub = [r for r in dset["rows"] if fn(r)]
            a = np.array([r["unc_g"] for r in sub], float)
            b = np.array([r["unc_i"] for r in sub], float)
            pct = (b.sum() - a.sum()) / a.sum() * 100.0
            lo, hi = bootstrap_ci_pct(a, b)
            pv = wilcoxon_p(b - a)
            pcts.append(pct)
            lo_e.append(pct - lo)
            hi_e.append(hi - pct)
            pvals.append(pv)
        ys = y3 + y_off
        ax3.barh(ys, pcts, height=bh3, color=col, edgecolor=PALETTE["ink"], linewidth=1.0, label=lbl, zorder=3)
        ax3.errorbar(pcts, ys, xerr=[lo_e, hi_e], fmt="none", ecolor=PALETTE["ink"], elinewidth=1.05, capsize=2.3, zorder=4)
        for yp, pct, le, pv in zip(ys, pcts, lo_e, pvals):
            st = sig_stars(pv)
            txt = f"{pct:+.1f}%{st}" if st != "n.s." else f"{pct:+.1f}%"
            ax3.text(pct - le - 0.8, yp, txt, ha="right", va="center", fontsize=7.9, fontweight="bold" if pv < 0.05 else "normal", color=col if pv < 0.05 else PALETTE["ink"])

    ax3.set_yticks(y3)
    ax3.set_yticklabels([s[0] for s in subset_defs], fontsize=8.8)
    ax3.set_xlabel("Uncached Input Token Change (%)")
    ax3.set_xlim(-43, 12)
    ax3.set_ylim(-1.25, 4.55)
    ax3.set_title("(c) Cross-Model Holdout & Order Integrity", pad=10)
    ax3.legend(loc="lower left", bbox_to_anchor=(0.01, 0.01), fontsize=8.0, frameon=True, facecolor="white", framealpha=0.95, edgecolor=PALETTE["neutral"])
    ax3.grid(axis="x", linestyle=":", alpha=0.35, zorder=0)
    ax3.set_axisbelow(True)

    return save_figure(fig, out_dir, "fig06_systems_tradeoffs")


# ---------------------------------------------------------------------------
# Figure 7: Causal 4-Step Ablation Ladder on Primary Backbone (Large PRs)
# ---------------------------------------------------------------------------
def make_fig07_ablation_study(ablation_dir: Path, out_dir: Path) -> list[Path]:
    summary_path = ablation_dir / "ablation_summary.json"
    if not summary_path.exists():
        return []
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    arms_data = summary.get("arms") or {}
    order = ["git", "git_numbered", "gita_patch_only", "git_gita"]
    if not all(k in arms_data for k in order):
        return []

    apply_publication_style(font_size=11.0, axes_linewidth=1.6)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.4, 5.8), gridspec_kw={"width_ratios": [1.14, 1.0], "wspace": 0.28})

    labels = [
        "0. Raw Git\n(Baseline)",
        "1. + Line\nNumbers",
        "2. + AST Diff\n& Noise Filter",
        "3. Full Indexed\nGita (MCP)",
    ]
    x = np.arange(len(order))
    mic_f1 = [arms_data[k]["micro_f1"] * 100.0 for k in order]
    mic_p = [arms_data[k]["micro_precision"] * 100.0 for k in order]
    mac_f1 = [arms_data[k]["macro_f1"] * 100.0 for k in order]
    mic_r = [arms_data[k]["micro_recall"] * 100.0 for k in order]
    unc_k = [arms_data[k]["mean_uncached_input_tokens"] / 1000.0 for k in order]
    f1_10k = [arms_data[k]["f1_per_10k_uncached"] for k in order]
    llm_s = [arms_data[k]["mean_llm_seconds"] for k in order]

    # ---- Panel (a): Progressive Quality Lift (Monotonic Ladder) ----
    w = 0.255
    b1 = ax1.bar(x - w, mic_f1, width=w, color=PALETTE["blue_main"], edgecolor=PALETTE["ink"], linewidth=1.1, label="Micro F1 (%)", zorder=3)
    b2 = ax1.bar(x, mac_f1, width=w, color=PALETTE["teal"], edgecolor=PALETTE["ink"], linewidth=1.1, label="Macro F1 (%)", zorder=3)
    b3 = ax1.bar(x + w, mic_p, width=w, color=PALETTE["amber"], edgecolor=PALETTE["ink"], linewidth=1.1, label="Micro Precision (%)", zorder=3)

    for bars, col in [(b1, PALETTE["blue_main"]), (b2, PALETTE["teal"]), (b3, "#7A4B00")]:
        for idx, bar in enumerate(bars):
            val = bar.get_height()
            ax1.text(
                bar.get_x() + bar.get_width() / 2,
                val + 0.75,
                f"{val:.1f}",
                ha="center",
                va="bottom",
                fontsize=8.2,
                fontweight="bold" if idx == 3 else "normal",
                color=col if idx == 3 else PALETTE["ink"],
            )

    # Recall strip annotation box in open upper-left space
    ax1.text(
        0.02, 0.80,
        f"Micro Recall across ladder (n=20 Large PRs, >134 LOC):\n"
        f"Steps 0–2 flat at {mic_r[0]:.1f}% (33/141)  →  Step 3 jumps to {mic_r[3]:.1f}% (+{mic_r[3]-mic_r[0]:.1f} pp, 36/141)\n"
        f"Total lift (0 → 3): Micro F1 +{mic_f1[3]-mic_f1[0]:.1f} pp  •  Macro F1 +{mac_f1[3]-mac_f1[0]:.1f} pp  •  Micro P +{mic_p[3]-mic_p[0]:.1f} pp",
        transform=ax1.transAxes,
        ha="left",
        va="top",
        fontsize=8.1,
        color=PALETTE["ink"],
        bbox=dict(boxstyle="round,pad=0.35", facecolor=PALETTE["blue_light"], edgecolor=PALETTE["blue_main"], lw=1.0),
    )

    ax1.set_xticks(x)
    ax1.set_xticklabels(labels, fontsize=9.1, fontweight="bold")
    ax1.set_ylabel("Official AACR-Bench v2 Score (%)")
    ax1.set_ylim(0, 68.5)
    ax1.set_title("(a) Monotonic Quality Lift Across Ablation Steps (Opus 5.5)", pad=10)
    ax1.legend(loc="upper center", bbox_to_anchor=(0.50, 0.99), ncol=3, fontsize=8.5)
    ax1.grid(axis="y", linestyle=":", alpha=0.35, zorder=0)
    ax1.set_axisbelow(True)

    # ---- Panel (b): Pareto Efficiency Trajectory with Iso-Efficiency Contours ----
    # Iso-efficiency curves: Micro F1 (%) = eff * Uncached_k * 10.0
    xs_grid = np.linspace(16.6, 23.0, 200)
    for eff in (0.14, 0.16, 0.18, 0.20):
        ys_grid = eff * xs_grid * 10.0
        ax2.plot(xs_grid, ys_grid, linestyle="--", linewidth=0.9, color=PALETTE["neutral"], alpha=0.65, zorder=1)
        # Place contour label cleanly near whichever border (right or top) the line exits
        y_right = eff * 22.65 * 10.0
        if 28.4 <= y_right <= 35.3:
            ax2.text(22.68, y_right + 0.12, f"{eff:.2f} F1/10k", ha="right", va="bottom", fontsize=7.6, color=PALETTE["neutral_dark"], style="italic")
        else:
            x_top = 35.35 / (eff * 10.0)
            if 16.9 <= x_top <= 22.6:
                ax2.text(x_top + 0.08, 35.42, f"{eff:.2f}", ha="left", va="top", fontsize=7.6, color=PALETTE["neutral_dark"], style="italic")

    step_colors = [PALETTE["neutral_dark"], PALETTE["amber"], PALETTE["teal"], PALETTE["blue_main"]]
    step_markers = ["o", "s", "D", "*"]
    step_sizes = [110, 110, 120, 260]

    # Arrows connecting consecutive steps
    for i in range(3):
        ax2.annotate(
            "",
            xy=(unc_k[i + 1], mic_f1[i + 1]),
            xytext=(unc_k[i], mic_f1[i]),
            arrowprops=dict(arrowstyle="-|>,head_length=0.55,head_width=0.32", color=PALETTE["ink"], lw=1.6, shrinkA=9, shrinkB=11),
            zorder=3,
        )

    for i in range(4):
        ax2.scatter(
            unc_k[i], mic_f1[i],
            s=step_sizes[i],
            color=step_colors[i],
            marker=step_markers[i],
            edgecolor=PALETTE["ink"],
            linewidth=1.2,
            zorder=5,
        )

    # Carefully placed non-overlapping point annotations
    annot_specs = [
        (0, (0.00, -0.52), "center", "top", f"0. Raw Git\n{unc_k[0]:.1f}k tok • {mic_f1[0]:.1f}% F1\n(0.136 F1/10k)"),
        (1, (0.28, 0.58), "center", "bottom", f"1. + Line Numbers\n{unc_k[1]:.1f}k (-4.1%, n.s.)\n{mic_f1[1]:.1f}% F1 (+0.6 pp)"),
        (2, (-0.20, -0.60), "right", "top", f"2. + AST Diff & Noise Filter\n{unc_k[2]:.1f}k (-11.6%)\nDiff -31.5% • Search -35.5%"),
        (3, (0.36, 0.10), "left", "center", f"3. Full Indexed Gita\n{unc_k[3]:.1f}k (-18.3%**, p=0.002)\n{mic_f1[3]:.1f}% F1 (+4.3 pp) • +40.2% F1/10k\nLLM -11.7%** • Wall -5.8%"),
    ]
    for idx, (dx, dy), ha, va, txt in annot_specs:
        is_final = idx == 3
        box_fc = PALETTE["green_1"] if is_final else "white"
        box_ec = PALETTE["green_dark"] if is_final else step_colors[idx]
        ax2.annotate(
            txt,
            xy=(unc_k[idx], mic_f1[idx]),
            xytext=(unc_k[idx] + dx, mic_f1[idx] + dy),
            ha=ha,
            va=va,
            fontsize=7.9 if not is_final else 8.1,
            fontweight="bold" if is_final else "normal",
            color=PALETTE["green_dark"] if is_final else PALETTE["ink"],
            bbox=dict(boxstyle="round,pad=0.28", facecolor=box_fc, edgecolor=box_ec, lw=1.1 if is_final else 0.9, alpha=0.95),
            arrowprops=dict(arrowstyle="-", color=box_ec, lw=0.9, shrinkA=2, shrinkB=6),
            zorder=6,
        )

    ax2.text(
        0.03, 0.04,
        "← Fewer tokens (cheaper)   |   Higher F1 ↑ (Pareto dominant)",
        transform=ax2.transAxes,
        ha="left",
        va="bottom",
        fontsize=8.0,
        fontweight="bold",
        color=PALETTE["green_dark"],
    )

    ax2.set_xlabel("Mean Uncached Input Tokens per Large PR (k tokens)")
    ax2.set_ylabel("Official Micro F1 (%)")
    ax2.set_xlim(16.7, 22.8)
    ax2.set_ylim(28.2, 35.6)
    ax2.set_title("(b) Pareto Efficiency Trajectory & Iso-Efficiency Contours", pad=10)
    ax2.grid(True, linestyle=":", alpha=0.35, zorder=0)
    ax2.set_axisbelow(True)

    return save_figure(fig, out_dir, "fig07_ablation_study")


def main() -> None:
    here = Path(__file__).resolve().parent
    default_bench = Path(
        os.environ.get("GITA_AACR_BENCH_DIR", str(here.parents[1] / "evals" / "runs" / "paper_aacr"))
    )
    parser = argparse.ArgumentParser(
        description="Generate cross-model publication figures for Gita AACR-Bench v2 (Primary: Claude Opus 5.5; Replication: GPT-6.1-Sol)."
    )
    parser.add_argument("--primary-dir", type=Path, default=default_bench / "results_opus55_medium")
    parser.add_argument("--secondary-dir", type=Path, default=default_bench / "results")
    parser.add_argument("--ablation-dir", type=Path, default=default_bench / "results_opus55_ablations")
    parser.add_argument("--manifest", type=Path, default=here / "manifest_v2_40.json")
    parser.add_argument("--out-dir", type=Path, default=default_bench / "figures")
    args = parser.parse_args()

    opus = load_dataset(args.primary_dir, args.manifest, preps_fallback_dir=args.secondary_dir)
    gpt = load_dataset(args.secondary_dir, args.manifest)

    generated: list[Path] = []
    generated += make_fig01_architecture(args.out_dir)
    generated += make_fig02_headline(opus, gpt, args.out_dir)
    generated += make_fig03_per_pr_savings(opus, args.out_dir)
    generated += make_fig04_tool_attribution(opus, gpt, args.out_dir)
    generated += make_fig05_regime_and_languages(opus, gpt, args.out_dir)
    generated += make_fig06_systems_tradeoffs(opus, gpt, args.out_dir)
    generated += make_fig07_ablation_study(args.ablation_dir, args.out_dir)

    print(f"Generated {len(generated)} figure files in {args.out_dir}:")
    for p in generated:
        print(f"  - {p.name} ({p.stat().st_size / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
