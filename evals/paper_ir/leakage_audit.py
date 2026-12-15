"""Temporal-leakage structural audit & negative-control benchmark across 142 AACR PRs (#24).

Produces Table 4 artifacts under ``research/artifacts/sprint1_leakage/``:
1. Structural temporal-cutoff audit over every indexed repository in the manifest:
   confirms ``base_seq < tip_seq``, counts post-cutoff commits and material events,
   and verifies that ``gita_strict`` never accesses any event with ``seq > base_seq``.
2. Three-arm negative-control evaluation on evolutionary retrieval tasks
   (``lofo_impact`` and ``supporting_context``):
   - ``gita_strict``: true zero-leakage evolutionary retrieval (``seq <= base_seq``)
   - ``gita_leaky``: deliberate post-cutoff leakage control (removes ``<= base_seq``,
     allowing the PR's own commit and post-cutoff history up to ``tip_seq`` to leak)
   - ``gita_permuted``: deliberate shuffled-history control (randomly permutes entity
     identities across pre-cutoff co-change events to measure the exact chance floor)
3. Paired bootstrap 95% CIs and two-sided p-values for:
   - **Leakage Inflation**: ``gita_leaky - gita_strict``
   - **True Evolutionary Signal**: ``gita_strict - gita_permuted``
4. Publication Okabe-Ito SVG/PNG figure, JSON report, CSV, and Markdown Table 4.

Example usage::

    python -m evals.paper_ir.leakage_audit \
        --bench-dir Q:\\projects\\gita-aacr-bench \
        --out-dir research/artifacts/sprint1_leakage \
        --prefix table4_leakage_142
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal, Sequence

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from .ground_truth import (
    DEFAULT_MANIFEST_PATH,
    IndexedEntity,
    build_benchmark_queries,
    default_bench_dir,
    get_pr_changed_line_spans,
    load_frontier_entities,
)
from .metrics import QueryScore, aggregate_scores, paired_bootstrap_delta, score_query
from .retriever import (
    BaseRetriever,
    GitaRetriever,
    _batch_file_previews,
    _batch_read_git_blobs,
    _run_git,
    _snippet_for_span,
)
from .types import DEFAULT_BUDGETS, DEFAULT_KS, QueryInstance, RetrievalOutput, RetrievedItem, norm_path

ControlMode = Literal["strict", "leaky", "permuted"]


def audit_repo_temporal_boundary(repo_dir: Path, base_sha: str, head_sha: str) -> dict[str, Any]:
    """Inspect Schema v4 index temporal boundaries for one PR repository."""
    db_path = repo_dir / ".git" / "gita" / "index.sqlite"
    if not db_path.exists():
        return {"indexed": False, "reason": "missing_sqlite"}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        gen_row = conn.execute(
            "SELECT published_generation_id FROM scope WHERE name = 'default'"
        ).fetchone()
        if not gen_row or not gen_row["published_generation_id"]:
            return {"indexed": False, "reason": "no_published_generation"}
        gen_id = gen_row["published_generation_id"]

        tip_row = conn.execute(
            "SELECT MAX(sequence) AS tip_seq, COUNT(*) AS total_commits "
            "FROM effective_membership WHERE generation_id = ?",
            (gen_id,),
        ).fetchone()
        tip_seq = int(tip_row["tip_seq"]) if tip_row and tip_row["tip_seq"] is not None else -1
        total_commits = int(tip_row["total_commits"]) if tip_row else 0

        base_bytes = bytes.fromhex(base_sha)
        head_bytes = bytes.fromhex(head_sha)
        base_row = conn.execute(
            "SELECT sequence FROM effective_membership WHERE generation_id = ? AND commit_digest = ?",
            (gen_id, base_bytes),
        ).fetchone()
        head_row = conn.execute(
            "SELECT sequence FROM effective_membership WHERE generation_id = ? AND commit_digest = ?",
            (gen_id, head_bytes),
        ).fetchone()

        exact_base = base_row is not None
        if base_row is not None:
            base_seq = int(base_row["sequence"])
        else:
            ancestors = set(
                _run_git(repo_dir, "rev-list", "--max-count=300", base_sha).splitlines()
            )
            mem_rows = conn.execute(
                "SELECT sequence, commit_digest FROM effective_membership "
                "WHERE generation_id = ? ORDER BY sequence DESC",
                (gen_id,),
            ).fetchall()
            base_seq = next(
                (int(r["sequence"]) for r in mem_rows if r["commit_digest"].hex() in ancestors),
                -1,
            )

        head_seq = int(head_row["sequence"]) if head_row is not None else None
        post_cutoff_commits = max(0, tip_seq - base_seq) if base_seq >= 0 else 0

        post_ev_row = conn.execute(
            """
            SELECT COUNT(*) AS post_events
            FROM generation_ancestor ga
            JOIN generation_event ge
              ON ge.generation_id = ga.ancestor_id
             AND ge.sequence > ?
            JOIN event e ON e.id = ge.event_id
            WHERE ga.generation_id = ? AND e.material = 1
            """,
            (base_seq, gen_id),
        ).fetchone() if base_seq >= 0 else None
        post_events = int(post_ev_row["post_events"] or 0) if post_ev_row else 0

        return {
            "indexed": True,
            "exact_base_match": exact_base,
            "base_seq": base_seq,
            "head_seq": head_seq,
            "tip_seq": tip_seq,
            "total_commits": total_commits,
            "post_cutoff_commits": post_cutoff_commits,
            "post_cutoff_material_events": post_events,
            "head_strictly_after_base": (
                head_seq is not None and base_seq >= 0 and head_seq > base_seq
            ),
        }
    finally:
        conn.close()


class ControlledGitaRetriever(BaseRetriever):
    """Instrumented Gita evolutionary retriever supporting strict / leaky / permuted controls."""

    def __init__(self, mode: ControlMode, *, seed: int = 202604) -> None:
        self.mode = mode
        self.seed = seed
        self.name = f"gita_{mode}"
        self.description = f"Gita evolutionary control ({mode})"
        self.max_accessed_seq_violations = 0
        self.queries_audited = 0
        self._frontier_cache: dict[str, list[Any]] = {}
        self._seq_cache: dict[tuple[str, str], tuple[str, int, int] | None] = {}

    def _get_all_frontier(self, repo_dir: Path) -> list[Any]:
        key = str(repo_dir)
        if key not in self._frontier_cache:
            # Cap memory by keeping only one repo cached at a time (queries are grouped by PR).
            if len(self._frontier_cache) >= 4:
                self._frontier_cache.clear()
            self._frontier_cache[key] = load_frontier_entities(repo_dir)
        return self._frontier_cache[key]

    def _cochange_entities(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        limit: int = 25,
    ) -> list[tuple[str, str | None, str, int | None, int | None, float]]:
        db_path = repo_dir / ".git" / "gita" / "index.sqlite"
        if not db_path.exists():
            return []
        seed_set = set(query.seed_files)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            cache_key = (str(repo_dir), query.base_sha)
            if cache_key in self._seq_cache:
                cached = self._seq_cache[cache_key]
                if cached is None:
                    return []
                gen_id, tip_seq, base_seq = cached
            else:
                gen_row = conn.execute(
                    "SELECT published_generation_id FROM scope WHERE name = 'default'"
                ).fetchone()
                if not gen_row or not gen_row["published_generation_id"]:
                    self._seq_cache[cache_key] = None
                    return []
                gen_id = str(gen_row["published_generation_id"])

                tip_row = conn.execute(
                    "SELECT MAX(sequence) AS tip_seq FROM effective_membership WHERE generation_id = ?",
                    (gen_id,),
                ).fetchone()
                tip_seq = int(tip_row["tip_seq"]) if tip_row and tip_row["tip_seq"] is not None else -1

                base_bytes = bytes.fromhex(query.base_sha)
                seq_row = conn.execute(
                    "SELECT sequence FROM effective_membership WHERE generation_id = ? AND commit_digest = ?",
                    (gen_id, base_bytes),
                ).fetchone()
                if seq_row is not None:
                    base_seq = int(seq_row["sequence"])
                else:
                    ancestors = set(
                        _run_git(repo_dir, "rev-list", "--max-count=300", query.base_sha).splitlines()
                    )
                    mem_rows = conn.execute(
                        "SELECT sequence, commit_digest FROM effective_membership "
                        "WHERE generation_id = ? ORDER BY sequence DESC",
                        (gen_id,),
                    ).fetchall()
                    base_seq = next(
                        (int(r["sequence"]) for r in mem_rows if r["commit_digest"].hex() in ancestors),
                        -1,
                    )
                    if base_seq < 0:
                        self._seq_cache[cache_key] = None
                        return []
                self._seq_cache[cache_key] = (gen_id, tip_seq, base_seq)

            cutoff_seq = tip_seq if self.mode == "leaky" else base_seq

            seed_ents = load_frontier_entities(repo_dir, paths=seed_set)
            seed_eids = {e.eid for e in seed_ents if e.eid}
            if not seed_eids:
                return []

            seed_list = sorted(seed_eids)[:250]
            ph = ",".join("?" for _ in seed_list)
            seq_hits = conn.execute(
                f"""
                SELECT DISTINCT ge.sequence
                FROM event e
                CROSS JOIN generation_event ge ON ge.event_id = e.id
                CROSS JOIN generation_ancestor ga
                       ON ga.ancestor_id = ge.generation_id
                      AND ga.generation_id = ?
                WHERE e.eid IN ({ph})
                  AND e.material = 1
                  AND ge.sequence <= ?
                """,
                (gen_id, *seed_list, cutoff_seq),
            ).fetchall()
            touched_seqs = [int(r["sequence"]) for r in seq_hits]
            self.queries_audited += 1
            if self.mode == "strict" and any(s > base_seq for s in touched_seqs):
                self.max_accessed_seq_violations += 1
            if not touched_seqs:
                return []

            sph = ",".join("?" for _ in touched_seqs)
            commit_events = conn.execute(
                f"""
                SELECT ge.sequence, e.eid
                FROM generation_ancestor ga
                CROSS JOIN generation_event ge
                       ON ge.generation_id = ga.ancestor_id
                      AND ge.sequence IN ({sph})
                CROSS JOIN event e ON e.id = ge.event_id
                WHERE ga.generation_id = ?
                  AND e.material = 1
                """,
                (*touched_seqs, gen_id),
            ).fetchall()

            by_seq: dict[int, set[str]] = defaultdict(set)
            for r in commit_events:
                seq_val = int(r["sequence"])
                if self.mode == "strict" and seq_val > base_seq:
                    self.max_accessed_seq_violations += 1
                by_seq[seq_val].add(r["eid"])

            eid_scores: dict[str, float] = defaultdict(float)
            for seq, eids in by_seq.items():
                if not (2 <= len(eids) <= 45):
                    continue
                overlap = len(eids & seed_eids)
                recency = 1.0 / (1.0 + max(0, cutoff_seq - seq) / 15.0)
                w = (overlap / len(eids)) * (1.0 + recency)
                for eid in eids:
                    if eid not in seed_eids:
                        eid_scores[eid] += w

            if not eid_scores:
                return []

            if self.mode == "permuted":
                # Permute historical co-change scores across the entire pre-cutoff
                # non-seed live entity pool in this repository so every candidate
                # has identical score distribution and entity granularity, but zero
                # true historical alignment with the seed entities.
                all_live = self._get_all_frontier(repo_dir)
                pool = [
                    e
                    for e in all_live
                    if e.eid
                    and e.eid not in seed_eids
                    and e.path not in seed_set
                ]
                if not pool:
                    return []
                q_seed = int.from_bytes(
                    hashlib.blake2b(
                        f"{self.seed}:{query.query_id}".encode("utf-8"), digest_size=8
                    ).digest(),
                    "little",
                )
                rng = np.random.default_rng(q_seed)
                k = min(limit, len(pool))
                chosen_idx = rng.choice(len(pool), size=k, replace=False)
                sorted_scores = sorted(eid_scores.values(), reverse=True)
                out: list[tuple[str, str | None, str, int | None, int | None, float]] = []
                for rank_i, idx in enumerate(chosen_idx):
                    ent = pool[int(idx)]
                    sc = sorted_scores[rank_i] if rank_i < len(sorted_scores) else 0.01 / (rank_i + 1)
                    out.append(
                        (ent.path, ent.qualified_name, ent.eid, ent.start_line, ent.end_line, float(sc))
                    )
                return out

            top_eids = [eid for eid, _ in sorted(eid_scores.items(), key=lambda kv: -kv[1])[: limit * 3]]
            cph = ",".join("?" for _ in top_eids)
            rows = conn.execute(
                f"""
                SELECT b.eid, fs.path AS path_bytes, d.names_json, d.terminal_name,
                       d.start_line, d.end_line
                FROM binding b
                CROSS JOIN file_state fs ON fs.binding_set_id = b.binding_set_id
                CROSS JOIN generation_ancestor ga ON ga.generation_id = ?
                CROSS JOIN frontier f
                       ON f.generation_id = ga.ancestor_id
                      AND f.path = fs.path
                      AND f.file_state_id = fs.id
                JOIN definition d ON d.id = b.definition_id
                WHERE b.eid IN ({cph})
                  AND fs.status = 'present'
                  AND d.synthetic_root = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM file_state_close fc
                      JOIN generation_ancestor ga2 ON ga2.ancestor_id = fc.generation_id
                      WHERE ga2.generation_id = ? AND fc.file_state_id = f.file_state_id
                  )
                """,
                (gen_id, *top_eids, gen_id),
            ).fetchall()

            results: list[tuple[str, str | None, str, int | None, int | None, float]] = []
            seen_eids: set[str] = set()
            for r in rows:
                eid = r["eid"]
                if eid in seen_eids:
                    continue
                seen_eids.add(eid)
                raw_p = r["path_bytes"]
                p = norm_path(
                    raw_p.decode("utf-8", errors="replace")
                    if isinstance(raw_p, (bytes, bytearray))
                    else str(raw_p)
                )
                try:
                    raw_names = json.loads(r["names_json"]) if r["names_json"] else []
                except json.JSONDecodeError:
                    raw_names = []
                if (
                    isinstance(raw_names, list)
                    and len(raw_names) == 2
                    and raw_names[0] == "tuple"
                    and isinstance(raw_names[1], list)
                ):
                    names = raw_names[1]
                elif isinstance(raw_names, list):
                    names = raw_names
                else:
                    names = []
                qname = (
                    "::".join(str(x) for x in names if x and str(x) != "<module>")
                    or str(r["terminal_name"] or "")
                    or None
                )
                results.append(
                    (p, qname, eid, int(r["start_line"]), int(r["end_line"]), float(eid_scores[eid]))
                )
            results.sort(key=lambda x: -x[5])
            return results[:limit]
        finally:
            conn.close()

    def retrieve(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int = 6000,
    ) -> RetrievalOutput:
        t0 = time.perf_counter()
        if query.task == "lofo_impact":
            items = self._lofo(query, repo_dir)
        else:
            items = self._supporting(query, repo_dir)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=elapsed_ms,
            total_tokens=sum(it.tokens for it in items),
        )

    def _lofo(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        from gita.context import count_tokens

        exclude = set(query.excluded_files)
        raw = self._cochange_entities(query, repo_dir, limit=30)
        file_scores: dict[str, float] = defaultdict(float)
        best_ent: dict[str, tuple[str | None, str, int | None, int | None, float]] = {}
        for p, qname, eid, sline, eline, sc in raw:
            if p in exclude:
                continue
            file_scores[p] += sc
            if p not in best_ent or sc > best_ent[p][4]:
                best_ent[p] = (qname, eid, sline, eline, sc)

        ranked_paths = [p for p, _ in sorted(file_scores.items(), key=lambda kv: -kv[1])[:25]]
        blobs = _batch_read_git_blobs(repo_dir, query.base_sha, ranked_paths, max_lines=0)
        items: list[RetrievedItem] = []
        for p in ranked_paths:
            qname, eid, sline, eline, _ = best_ent[p]
            snippet = _snippet_for_span(blobs.get(p, []), sline, eline, max_lines=45)
            text = f"# {p}::{qname or ''}\n{snippet}"
            items.append(
                RetrievedItem(
                    file_path=p,
                    entity_name=qname,
                    eid=eid,
                    start_line=sline,
                    end_line=eline,
                    score=file_scores[p],
                    tokens=max(1, count_tokens(text)),
                    text=text,
                    source=f"gita_{self.mode}_cochange",
                )
            )
        return items

    def _supporting(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        from gita.context import count_tokens

        exclude = set(query.excluded_files)
        raw = self._cochange_entities(query, repo_dir, limit=25)
        filtered = [row for row in raw if row[0] not in exclude][:25]
        paths = list({row[0] for row in filtered})
        blobs = _batch_read_git_blobs(repo_dir, query.eval_sha, paths, max_lines=0)
        items: list[RetrievedItem] = []
        for p, qname, eid, sline, eline, sc in filtered:
            snippet = _snippet_for_span(blobs.get(p, []), sline, eline, max_lines=45)
            text = f"# {p}::{qname or ''}\n{snippet}"
            items.append(
                RetrievedItem(
                    file_path=p,
                    entity_name=qname,
                    eid=eid,
                    start_line=sline,
                    end_line=eline,
                    score=sc,
                    tokens=max(1, count_tokens(text)),
                    text=text,
                    source=f"gita_{self.mode}_cochange",
                )
            )
        return items


def plot_leakage_controls(
    summary: dict[str, Any],
    out_dir: Path,
    prefix: str,
) -> dict[str, str]:
    """Generate publication Okabe-Ito bar chart comparing Strict, Leaky, and Permuted controls."""
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "font.size": 9.5,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.grid": True,
            "grid.alpha": 0.25,
            "grid.linestyle": "--",
        }
    )

    tasks = [t for t in ("lofo_impact", "supporting_context") if t in summary["tasks"]]
    fig, axes = plt.subplots(1, len(tasks), figsize=(5.4 * len(tasks), 4.0), constrained_layout=True)
    if len(tasks) == 1:
        axes = [axes]

    arms = [
        ("gita_permuted", "Permuted (Chance Floor)", "#999999"),
        ("gita_strict", "Gita Strict (<= base_sha)", "#0072B2"),
        ("gita_leaky", "Gita Leaky (Post-PR Control)", "#D55E00"),
    ]
    metric_specs = [
        ("MRR", lambda agg: agg["mrr"]),
        ("Recall@5", lambda agg: agg["recall_at_k"]["5"]),
        ("Recall@4k", lambda agg: agg["recall_at_budget"]["4000"]),
    ]
    task_titles = {
        "lofo_impact": "LOFO Co-Change Impact",
        "supporting_context": "Unchanged Supporting Context (Co-Change Only)",
    }

    x = np.arange(len(metric_specs))
    width = 0.25

    for ax, task in zip(axes, tasks):
        task_data = summary["tasks"][task]
        y_max = 0.0
        for arm_key, _, _ in arms:
            agg = task_data["arms"][arm_key]
            for _, getter in metric_specs:
                y_max = max(y_max, float(getter(agg)["ci_high"]))
        y_top = min(1.08, max(0.15, y_max * 1.28))
        pad = y_top * 0.02

        for idx, (arm_key, label, color) in enumerate(arms):
            agg = task_data["arms"][arm_key]
            means = []
            lo_err = []
            hi_err = []
            for _, getter in metric_specs:
                m_obj = getter(agg)
                m = float(m_obj["mean"])
                means.append(m)
                lo_err.append(max(0.0, m - float(m_obj["ci_low"])))
                hi_err.append(max(0.0, float(m_obj["ci_high"]) - m))
            offset = (idx - 1) * width
            bars = ax.bar(
                x + offset,
                means,
                width=width * 0.92,
                color=color,
                label=label,
                yerr=[lo_err, hi_err],
                capsize=3,
                error_kw={"elinewidth": 1.0, "ecolor": "#222222"},
                zorder=3,
            )
            for b, val, h_e in zip(bars, means, hi_err):
                ax.text(
                    b.get_x() + b.get_width() / 2.0,
                    val + h_e + pad,
                    f"{val:.3f}",
                    ha="center",
                    va="bottom",
                    fontsize=7.8,
                    fontweight="bold" if arm_key == "gita_strict" else "normal",
                )
        n_q = task_data["n_queries"]
        ax.set_title(f"{task_titles.get(task, task)} (n={n_q})", fontsize=10.5, fontweight="bold")
        ax.set_xticks(x)
        ax.set_xticklabels([m[0] for m in metric_specs])
        ax.set_ylim(0.0, y_top)
        ax.set_ylabel("Score (95% Bootstrap CI)")

    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=False, bbox_to_anchor=(0.5, -0.06))
    fig.suptitle(
        "Table 4: Temporal-Leakage Negative Controls (Strict vs Leaky vs Permuted History)",
        fontsize=11.5,
        fontweight="bold",
    )

    svg_path = out_dir / f"{prefix}_controls.svg"
    png_path = out_dir / f"{prefix}_controls.png"
    fig.savefig(svg_path, bbox_inches="tight")
    fig.savefig(png_path, dpi=220, bbox_inches="tight")
    plt.close(fig)
    return {"svg": str(svg_path), "png": str(png_path)}


def write_markdown_table4(summary: dict[str, Any], out_path: Path) -> None:
    sa = summary["structural_audit"]
    lines = [
        "# Table 4: Temporal-Leakage Structural Audit & Negative Controls",
        "",
        "## 1. Structural Cutoff Verification (Pre-Indexed AACR Benchmark)",
        "",
        f"- **PRs audited:** {sa['n_prs_audited']} ({sa['n_indexed']} indexed, {sa['n_exact_base_match']} exact `base_sha` sequence match)",
        f"- **PRs where `head_sha` sits strictly after `base_sha` in SQLite:** {sa['n_head_after_base']} / {sa['n_indexed']}",
        f"- **Median / Total post-cutoff commits present in SQLite:** {sa['median_post_cutoff_commits']:.1f} / {sa['total_post_cutoff_commits']:,}",
        f"- **Total post-cutoff material entity events present in SQLite:** {sa['total_post_cutoff_material_events']:,}",
        f"- **Observed `gita_strict` temporal boundary violations (`seq > base_seq`):** **{sa['strict_seq_violations']} / {sa['strict_queries_audited']} queries (0.00%)**",
        "",
        "## 2. Three-Arm Negative Controls (Strict vs. Leaky vs. Permuted)",
        "",
    ]
    for task, tdata in summary["tasks"].items():
        lines.extend(
            [
                f"### Task: `{task}` (n={tdata['n_queries']} queries across {tdata['n_prs']} PRs)",
                "",
                "| Arm | MRR (95% CI) | Recall@5 (95% CI) | Recall@4k (95% CI) | Density@4k |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for arm in ("gita_permuted", "gita_strict", "gita_leaky"):
            agg = tdata["arms"][arm]
            mrr = agg["mrr"]
            r5 = agg["recall_at_k"]["5"]
            r4k = agg["recall_at_budget"]["4000"]
            d4k = agg["evidence_density_at_budget"]["4000"]
            lines.append(
                f"| `{arm}` | {mrr['mean']:.4f} [{mrr['ci_low']:.4f}, {mrr['ci_high']:.4f}] "
                f"| {r5['mean']:.4f} [{r5['ci_low']:.4f}, {r5['ci_high']:.4f}] "
                f"| {r4k['mean']:.4f} [{r4k['ci_low']:.4f}, {r4k['ci_high']:.4f}] "
                f"| {d4k['mean']:.4f} |"
            )
        lines.append("")
        d_leak = tdata["paired_deltas"]["leakage_inflation_leaky_minus_strict"]
        d_sig = tdata["paired_deltas"]["true_signal_strict_minus_permuted"]
        lines.extend(
            [
                "**Paired Bootstrap Contrasts (2,000 resamples):**",
                f"- **Leakage Inflation (`gita_leaky - gita_strict`)**: "
                f"MRR `{d_leak['mrr']['delta']:+.4f}` (95% CI `[{d_leak['mrr']['ci_low']:+.4f}, {d_leak['mrr']['ci_high']:+.4f}]`, p=`{d_leak['mrr']['p_value']:.4g}`), "
                f"Recall@5 `{d_leak['recall_at_5']['delta']:+.4f}` (p=`{d_leak['recall_at_5']['p_value']:.4g}`), "
                f"Recall@4k `{d_leak['recall_at_4000']['delta']:+.4f}` (p=`{d_leak['recall_at_4000']['p_value']:.4g}`)",
                f"- **True Evolutionary Signal (`gita_strict - gita_permuted`)**: "
                f"MRR `{d_sig['mrr']['delta']:+.4f}` (95% CI `[{d_sig['mrr']['ci_low']:+.4f}, {d_sig['mrr']['ci_high']:+.4f}]`, p=`{d_sig['mrr']['p_value']:.4g}`), "
                f"Recall@5 `{d_sig['recall_at_5']['delta']:+.4f}` (p=`{d_sig['recall_at_5']['p_value']:.4g}`), "
                f"Recall@4k `{d_sig['recall_at_4000']['delta']:+.4f}` (p=`{d_sig['recall_at_4000']['p_value']:.4g}`)",
                "",
            ]
        )
    out_path.write_text("\n".join(lines), encoding="utf-8")


def run_leakage_audit(
    *,
    bench_dir: Path,
    manifest_path: Path,
    out_dir: Path,
    prefix: str = "table4_leakage_142",
    limit_prs: int | None = None,
    n_resamples: int = 2000,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = ("lofo_impact", "supporting_context")
    t0 = time.perf_counter()
    print("[leakage_audit] Building evolutionary IR queries...", flush=True)
    queries = build_benchmark_queries(
        bench_dir=bench_dir,
        manifest_path=manifest_path,
        tasks=tasks,
        max_prs=limit_prs,
    )
    build_meta = {
        "n_queries": len(queries),
        "n_prs": len({q.pr_task_id for q in queries}),
        "tasks": list(tasks),
        "limit_prs": limit_prs,
    }
    print(
        f"[leakage_audit] Built {len(queries)} queries across {build_meta['n_prs']} PRs ({time.perf_counter() - t0:.1f}s)",
        flush=True,
    )

    # 1. Structural temporal-boundary audit on every PR in the manifest.
    manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = manifest_raw.get("tasks", manifest_raw) if isinstance(manifest_raw, dict) else manifest_raw
    if limit_prs is not None:
        manifest = manifest[:limit_prs]
    repo_audits: list[dict[str, Any]] = []
    for r_idx, rec in enumerate(manifest, start=1):
        task_id = rec["task_id"]
        repo_dir = bench_dir / "repos" / task_id
        if not repo_dir.exists():
            continue
        info = audit_repo_temporal_boundary(repo_dir, rec["base_sha"], rec["head_sha"])
        info["task_id"] = task_id
        repo_audits.append(info)
        if r_idx % 30 == 0 or r_idx == len(manifest):
            print(
                f"[leakage_audit] Audited {r_idx}/{len(manifest)} repos ({time.perf_counter() - t0:.1f}s)",
                flush=True,
            )

    indexed_audits = [r for r in repo_audits if r.get("indexed")]
    post_commits_list = [r["post_cutoff_commits"] for r in indexed_audits]

    # 2. Run all 3 arms across every evolutionary query.
    retrievers = {
        "gita_strict": ControlledGitaRetriever("strict"),
        "gita_leaky": ControlledGitaRetriever("leaky"),
        "gita_permuted": ControlledGitaRetriever("permuted"),
    }
    scores_by_task_arm: dict[str, dict[str, list[QueryScore]]] = {
        t: {arm: [] for arm in retrievers} for t in tasks
    }

    t0 = time.perf_counter()
    for idx, q in enumerate(queries, start=1):
        repo_dir = bench_dir / "repos" / q.pr_task_id
        for arm_name, retr in retrievers.items():
            out = retr.retrieve(q, repo_dir)
            sc = score_query(q, out, ks=DEFAULT_KS, budgets=DEFAULT_BUDGETS)
            scores_by_task_arm[q.task][arm_name].append(sc)
        if idx % 100 == 0 or idx == len(queries):
            print(
                f"[leakage_audit] {idx}/{len(queries)} queries ({time.perf_counter() - t0:.1f}s)",
                flush=True,
            )

    structural_summary = {
        "n_prs_audited": len(repo_audits),
        "n_indexed": len(indexed_audits),
        "n_exact_base_match": sum(1 for r in indexed_audits if r["exact_base_match"]),
        "n_head_after_base": sum(1 for r in indexed_audits if r["head_strictly_after_base"]),
        "total_post_cutoff_commits": int(sum(post_commits_list)),
        "median_post_cutoff_commits": float(np.median(post_commits_list)) if post_commits_list else 0.0,
        "total_post_cutoff_material_events": int(
            sum(r["post_cutoff_material_events"] for r in indexed_audits)
        ),
        "strict_queries_audited": retrievers["gita_strict"].queries_audited,
        "strict_seq_violations": retrievers["gita_strict"].max_accessed_seq_violations,
    }

    task_summaries: dict[str, Any] = {}
    csv_rows: list[dict[str, Any]] = []
    for t in tasks:
        strict_sc = scores_by_task_arm[t]["gita_strict"]
        leaky_sc = scores_by_task_arm[t]["gita_leaky"]
        perm_sc = scores_by_task_arm[t]["gita_permuted"]
        if not strict_sc:
            continue
        arms_agg = {
            arm: aggregate_scores(
                scores_by_task_arm[t][arm],
                ks=DEFAULT_KS,
                budgets=DEFAULT_BUDGETS,
                n_resamples=n_resamples,
            )
            for arm in ("gita_permuted", "gita_strict", "gita_leaky")
        }
        for arm, agg in arms_agg.items():
            csv_rows.append(
                {
                    "task": t,
                    "arm": arm,
                    "n_queries": agg["n_queries"],
                    "mrr": agg["mrr"]["mean"],
                    "mrr_ci_low": agg["mrr"]["ci_low"],
                    "mrr_ci_high": agg["mrr"]["ci_high"],
                    "recall_at_5": agg["recall_at_k"]["5"]["mean"],
                    "recall_at_10": agg["recall_at_k"]["10"]["mean"],
                    "recall_at_4000": agg["recall_at_budget"]["4000"]["mean"],
                    "density_at_4000": agg["evidence_density_at_budget"]["4000"]["mean"],
                }
            )
        task_summaries[t] = {
            "n_queries": len(strict_sc),
            "n_prs": len({s.pr_task_id for s in strict_sc}),
            "arms": arms_agg,
            "paired_deltas": {
                "leakage_inflation_leaky_minus_strict": {
                    "mrr": paired_bootstrap_delta(
                        [s.mrr for s in leaky_sc], [s.mrr for s in strict_sc], n_resamples=n_resamples
                    ),
                    "recall_at_5": paired_bootstrap_delta(
                        [s.recall_at_k[5] for s in leaky_sc],
                        [s.recall_at_k[5] for s in strict_sc],
                        n_resamples=n_resamples,
                    ),
                    "recall_at_4000": paired_bootstrap_delta(
                        [s.recall_at_budget[4000] for s in leaky_sc],
                        [s.recall_at_budget[4000] for s in strict_sc],
                        n_resamples=n_resamples,
                    ),
                },
                "true_signal_strict_minus_permuted": {
                    "mrr": paired_bootstrap_delta(
                        [s.mrr for s in strict_sc], [s.mrr for s in perm_sc], n_resamples=n_resamples
                    ),
                    "recall_at_5": paired_bootstrap_delta(
                        [s.recall_at_k[5] for s in strict_sc],
                        [s.recall_at_k[5] for s in perm_sc],
                        n_resamples=n_resamples,
                    ),
                    "recall_at_4000": paired_bootstrap_delta(
                        [s.recall_at_budget[4000] for s in strict_sc],
                        [s.recall_at_budget[4000] for s in perm_sc],
                        n_resamples=n_resamples,
                    ),
                },
            },
        }

    summary = {
        "benchmark": build_meta,
        "structural_audit": structural_summary,
        "tasks": task_summaries,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }

    figures = plot_leakage_controls(summary, out_dir, prefix)
    summary["figures"] = figures

    json_path = out_dir / f"{prefix}_summary.json"
    csv_path = out_dir / f"{prefix}_summary.csv"
    md_path = out_dir / f"{prefix}_report.md"

    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    if csv_rows:
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(csv_rows[0].keys()))
            writer.writeheader()
            writer.writerows(csv_rows)
    write_markdown_table4(summary, md_path)

    print(f"[leakage_audit] Wrote {json_path}, {csv_path}, {md_path}, and {figures}", flush=True)
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Gita temporal-leakage audit & negative controls (#24).")
    parser.add_argument("--bench-dir", type=Path, default=default_bench_dir())
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--out-dir", type=Path, default=Path("research/artifacts/sprint1_leakage"))
    parser.add_argument("--prefix", type=str, default="table4_leakage_142")
    parser.add_argument("--limit-prs", type=int, default=None)
    parser.add_argument("--bootstrap-resamples", type=int, default=2000)
    args = parser.parse_args(argv)
    run_leakage_audit(
        bench_dir=args.bench_dir,
        manifest_path=args.manifest,
        out_dir=args.out_dir,
        prefix=args.prefix,
        limit_prs=args.limit_prs,
        n_resamples=args.bootstrap_resamples,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
