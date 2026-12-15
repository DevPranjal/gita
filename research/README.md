# Gita Research Programme — Canonical Artifacts & Specifications

This directory is the single canonical home for reproducible research artifacts,
tables, publication figures, and formal technical specifications produced across
the Gita research programme on `DevPranjal/gita`.

Every artifact here is generated deterministically from committed code under
`evals/` and indexed benchmark checkouts (AACR-Bench v2, 142 live pre-indexed PRs
across 9 programming languages).

## Directory Layout

| Path | Contents | Linked Issues |
| --- | --- | --- |
| `research/artifacts/sprint1_ir/` | Offline Information Retrieval evaluation harness results (`ir_baseline_142_*`), full 8-arm offline IR leaderboard (`table1_all8_142_*`, Table 1), Recall-vs-Budget & Evidence Density figures (Fig 1) | `DevPranjal/gita#17`, `DevPranjal/gita#16` |
| `research/artifacts/sprint1_leakage/` | Automated temporal-leakage verification audit + Leaky (`> t`) & Permuted-History negative controls (Table 4) | `DevPranjal/gita#24` |
| `research/artifacts/sprint1_scaling/` | Cold index build, incremental update, p50/p95/p99 query latency, RAM/SQLite footprint, and query payback amortization (Fig 5) | `DevPranjal/gita#23` |
| `research/specs/` | Formal paradigm definition ([evolutionary_retrieval.md](./specs/evolutionary_retrieval.md)) and mathematical formulation of $G_t$ and $R(G_t, q, B)$ ([evolutionary_graph_gt.md](./specs/evolutionary_graph_gt.md)) aligned directly to Schema v4 and Sprint 1 empirical tables | `DevPranjal/gita#13`, `DevPranjal/gita#14` |

## Reproducibility Commands

All commands assume pre-indexed AACR-Bench v2 checkouts live at `$GITA_AACR_BENCH_DIR`
(or pass `--bench-dir <path>` explicitly).

```bash
# Sprint 1 Step 1 (#17): Core offline IR harness (git_raw vs gita across all 142 PRs)
python -m evals.paper_ir.runner \
  --bench-dir "$GITA_AACR_BENCH_DIR" \
  --retrievers git_raw gita \
  --out-dir research/artifacts/sprint1_ir \
  --prefix ir_baseline_142

# Sprint 1 Step 2 (#16): Full 8-arm offline IR baseline suite (Table 1)
python -m evals.paper_ir.runner \
  --bench-dir "$GITA_AACR_BENCH_DIR" \
  --retrievers git_raw bm25 dense ast_static dep_graph history_file hybrid gita \
  --out-dir research/artifacts/sprint1_ir \
  --prefix table1_all8_142

# Sprint 1 Step 3 (#24): 9-case Git topology temporal-leakage tests + 142-PR Table 4 audit
python -m pytest tests/test_temporal_leakage.py -v
python -m evals.paper_ir.leakage_audit \
  --bench-dir "$GITA_AACR_BENCH_DIR" \
  --out-dir research/artifacts/sprint1_leakage \
  --prefix table4_leakage_142

# Sprint 1 Step 4 (#23): Systems scaling benchmark + Figure 5
python -m evals.systems_bench \
  --bench-dir "$GITA_AACR_BENCH_DIR" \
  --out-dir research/artifacts/sprint1_scaling \
  --prefix fig5_systems_scaling \
  --sample-repos 12
```

## Artifact Format Conventions

- **Machine-readable summaries (`*_summary.json`)**: Full aggregate metrics, 95%
  bootstrap confidence intervals, paired bootstrap deltas vs `git_raw`, and
  stratified breakdowns (by context level, programming language, and PR size).
- **Flat leaderboards (`*_leaderboard.csv`)**: Direct ingestion into LaTeX tables
  or plotting notebooks.
- **Readable reports (`*_report.md`)**: Human-auditable Markdown tables with exact
  effect sizes and p-values.
- **Publication figures (`*.svg` and `*.png`)**: Vector SVG (for LaTeX/Illustrator)
  plus 300-DPI PNG rendered with Okabe-Ito colorblind-safe palettes.
