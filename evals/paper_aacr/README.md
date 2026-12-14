# AACR-Bench v2 Paper Evaluation Harness (`evals/paper_aacr`)

Reproducible paired code-review evaluation, 4-step causal ablation ladder, full 10-language Schema v4 indexing preflight, and publication figure generator for **gita** on [AACR-Bench v2](https://github.com/alibaba/aacr-bench).

## What is in this directory

| File | Purpose |
| --- | --- |
| `manifest_v2_40.json` | Frozen stratified 40-PR manifest (24 repos, 7 languages, 224 ground-truth review comments; 20 small/medium + 20 large PRs) used for the paired cross-model study. |
| `manifest_v2_151.json` | Complete 151-PR AACR-Bench v2 manifest spanning all 42 repositories and all 10 languages (Python, TypeScript, JavaScript, Go, Rust, C++, C#, Java, C, PHP). |
| `tasks.py` | Manifest builder, zero-leakage per-PR git repository preparation (base+head history pinned without future commits, branches, tags, or remotes), Schema v4 index builder, and strict indexed-only review verifier. |
| `index_preflight.py` | Resumable parallel zero-LLM fetcher, Schema v4 indexer, and preflight verifier (`api.diff` + `api.impact` + zero-leakage + AST coverage audit) for the full 151-PR manifest or any subset. |
| `runner.py` | Paired `git` vs `git_gita` (full indexed 6-tool MCP) runner over Copilot SDK with identical system prompts, wall-clock and native token/cache/tool-output telemetry, and crash-resumable JSONL checkpoints. |
| `run_ablations.py` | 4-step causal ablation ladder on the 20 large PRs (`>134 LOC`): `git` → `git_numbered` → `gita_patch_only` → `git_gita`. |
| `judge.py` | Blinded AACR-Bench v2 LLM judge (official Alibaba AACR-Bench scoring rubric: micro/macro precision, recall, F1, category/severity/scope breakdowns, Wilcoxon signed-rank and bootstrap CIs). |
| `make_paper_figures.py` | Publication figure generator (PDF + PNG) from verified run summaries and ablation JSON artifacts. |

## Prerequisites

1. **Python 3.11+** and **`git`** on `PATH`.
2. **Install `gita`** with dev/MCP dependencies:
   ```bash
   pip install -e ".[dev]"
   ```
3. **Clone AACR-Bench v2** (needed only to rebuild manifests or supply ground-truth comments for `judge.py`):
   ```bash
   git clone https://github.com/alibaba/aacr-bench.git ../aacr-bench
   ```
4. **Copilot SDK / CLI** (needed only for `runner.py`, `run_ablations.py`, and `judge.py`; **not** required for `index_preflight.py` or unit tests):
   - Authenticated GitHub Copilot CLI / `github-copilot-sdk` Python package.
5. **Plotting dependencies** (needed only for `make_paper_figures.py`):
   ```bash
   pip install matplotlib numpy
   ```

## Environment variables

All large artifacts (isolated PR clones, SQLite Schema v4 indexes, and run JSONL/summary outputs) stay outside git tracking by default under `evals/runs/paper_aacr/`. Set these variables to place large caches on a secondary drive or point to your local AACR-Bench checkout:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GITA_AACR_BENCH_DIR` | `evals/runs/paper_aacr` | Root directory for isolated per-PR clones (`repos/`) and run results (`results*/`). |
| `GITA_AACR_DATASET` | `../aacr-bench/dataset/v2/positive_samples.json` | Path to AACR-Bench v2 `positive_samples.json` (can also pass `--dataset`). |
| `GITA_AACR_BASE_RESULTS` | `<GITA_AACR_BENCH_DIR>/results_opus55_medium` | Baseline paired-run directory reused by `run_ablations.py` for arms `0` (`git`) and `3` (`git_gita`). |

## Step-by-step reproduction

### 1. Verify harness tests (zero LLM cost, zero network)

```bash
python -m pytest tests/test_paper_aacr_runner.py -q
```

### 2. Run the zero-LLM Schema v4 indexing & preflight audit (all 10 languages)

Quick canary on the newly added Java, C, and PHP Tree-sitter adapters (12 PRs, 1 per repo):

```bash
python evals/paper_aacr/index_preflight.py --canary-new-langs --concurrency 3 --workers 4
```

Full 151-PR sweep (all 42 repos, all 10 languages; resumable if interrupted):

```bash
python evals/paper_aacr/index_preflight.py \
  --manifest evals/paper_aacr/manifest_v2_151.json \
  --concurrency 3 --workers 4
```

Outputs are written to `<GITA_AACR_BENCH_DIR>/results_full_151/index_preflight.jsonl` and `summary.json`.

### 3. Run the 40-PR paired code-review evaluation (`git` vs `git_gita`)

Primary model (`claude-opus-5.5`, medium reasoning):

```bash
python evals/paper_aacr/runner.py \
  --manifest evals/paper_aacr/manifest_v2_40.json \
  --model claude-opus-5.5 --reasoning-effort medium \
  --out-dir "$GITA_AACR_BENCH_DIR/results_opus55_medium"
```

Cross-family replication (`gpt-6.1-sol`, medium reasoning):

```bash
python evals/paper_aacr/runner.py \
  --manifest evals/paper_aacr/manifest_v2_40.json \
  --model gpt-6.1-sol --reasoning-effort medium \
  --out-dir "$GITA_AACR_BENCH_DIR/results_gpt61_medium"
```

> **Indexed-only guarantee:** Every `git_gita` trial verifies that `api.diff` and `api.impact` execute strictly on the committed Schema v4 index (`engine == "indexed"`, zero future-commit leakage, no derived fallback) before the agent turn starts.

### 4. Grade predictions with the blinded AACR-Bench v2 judge

```bash
python evals/paper_aacr/judge.py \
  --results-dir "$GITA_AACR_BENCH_DIR/results_opus55_medium" \
  --manifest evals/paper_aacr/manifest_v2_40.json
```

### 5. Run the 4-step causal ablation ladder (20 large PRs)

```bash
python evals/paper_aacr/run_ablations.py \
  --base-results "$GITA_AACR_BENCH_DIR/results_opus55_medium" \
  --out-dir "$GITA_AACR_BENCH_DIR/results_opus55_ablations" \
  --model claude-opus-5.5 --reasoning-effort medium
```

### 6. Regenerate publication figures

```bash
python evals/paper_aacr/make_paper_figures.py \
  --results-root "$GITA_AACR_BENCH_DIR" \
  --out-dir "$GITA_AACR_BENCH_DIR/figures"
```

## Verified results summary

### Primary paired study & cross-family replication (40 PRs, 24 repos, 7 languages, 224 reference comments)

| Model (medium reasoning) | Arm | Micro P | Micro R | Micro F1 | Macro F1 | Uncached Input Tokens | Tool Output Tokens | F1 / 10k Uncached | Mean Wall Time |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Claude Opus 5.5** *(primary)* | `git` | 39.17% | 23.21% | 29.15% | 32.04% | 16,655 | 17,999 | 0.1750 | 59.61 s |
| **Claude Opus 5.5** *(primary)* | `git_gita` | **46.79%** (+7.62 pp) | **24.11%** (+0.90 pp) | **31.82%** (+2.67 pp) | **35.34%** (+3.30 pp) | **14,439** (-13.30%, p=0.0034) | **15,519** (-13.78%) | **0.2204** (+25.9%) | **58.06 s** (-2.60%) |
| **GPT-6.1-Sol** *(replication)* | `git` | 25.00% | 11.16% | 15.43% | 17.00% | 26,851 | 19,211 | 0.0575 | 71.57 s |
| **GPT-6.1-Sol** *(replication)* | `git_gita` | **25.84%** (+0.84 pp) | 11.16% (0.00 pp) | **15.59%** (+0.16 pp) | **17.46%** (+0.46 pp) | **23,022** (-14.26%, p=0.0002) | **16,097** (-16.21%) | **0.0677** (+17.7%) | 85.06 s (+18.85%) |

### 4-step causal ablation ladder (Claude Opus 5.5 medium, 20 large PRs >134 LOC, 141 reference comments)

| Step | Arm | Micro P | Micro R | Micro F1 | Macro F1 | Uncached Tokens | Billing Tokens | LLM Time | F1 / 10k Uncached |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | `git` (raw unified diff) | 40.5% | 23.4% | 29.7% | 28.9% | 21,896 | 52,334 | 67.4 s | 0.1355 |
| 1 | `git_numbered` (line-numbered diff) | 42.9% | 23.4% | 30.3% | 30.6% | 21,002 (-4.1%) | 50,494 (-3.5%) | 66.4 s | 0.1442 |
| 2 | `gita_patch_only` (indexed diff + show only) | 44.9% | 23.4% | 30.8% | 31.8% | 19,347 (-11.6%) | 46,354 (-11.4%) | 63.5 s | 0.1591 |
| 3 | `git_gita` (full 6-tool indexed MCP) | **50.7%** (+10.2 pp) | **25.5%** (+2.1 pp) | **34.0%** (+4.3 pp) | **35.6%** (+6.72 pp) | **17,881** (-18.33%, p=0.0020) | **43,019** (-17.80%, p=0.0153) | **59.5 s** (-11.65%, p=0.0049) | **0.1900** (+40.2%) |

### Full 151-PR / 10-language Schema v4 indexing coverage (`index_preflight.py`)

- **142 / 142 live reachable PRs indexed and verified (100%)**, 9 upstream commits 404/GC'd on GitHub, **0 unexpected errors**.
- **42 / 42 repositories** and **10 / 10 languages** covered (including new **Java**, **C**, and **PHP** Tree-sitter adapters), **142 / 142 zero-leakage verified**.
- Comparison modes: **108 `endpoint_diff`** + **34 `committed_overlay`**; **64.2 GB** total SQLite footprint (median **216.9 MB**), median build **132.9 s**, median `api.diff` **1,376.1 ms** (2,126 tokens), median `api.impact` **51.0 ms**.
- Changed-file clean AST parse rate: **81.6% overall** (856/1,049): Java **100.0%** (154/154), PHP **100.0%** (20/20), Python **100.0%** (101/101), C# **100.0%** (13/13), Rust **97.9%**, TypeScript **97.6%**, Go **97.2%**, JavaScript **82.0%**, C **55.7%**, C++ **47.8%** (explicit `parse_error` degradation on unpreprocessed C/C++ macros and `#ifdef __cplusplus` headers; zero silent fallbacks).
