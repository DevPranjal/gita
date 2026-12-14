# SWE-bench Verified Docker Pass@1 Harness (`evals/paper_swebench`)

Paired end-to-end bug-fixing evaluation (`git` vs `git_gita`) over 50 stratified [SWE-bench Verified](https://www.swebench.com/) tasks with official Docker container pass@1 grading (`swebench 5.0.2`), isolated per-trial git worktrees, and zero-leakage `base_commit`-pinned Schema v4 indexes.

## What is in this directory

| File | Purpose |
| --- | --- |
| `manifest.json` | Deterministic frozen 50-task manifest (`seed=20260417`): 25 multi-file + 25 single-file tasks across all 12 SWE-bench Verified repositories and difficulty tiers. |
| `tasks.py` | Manifest builder, repository cache manager, and zero-leakage `base_commit`-pinned `gita` indexer (`gita index --scope paper_<id>`). |
| `docker_env.py` | Per-trial detached-HEAD git worktree sandbox with anti-leakage verification (no remotes, tags, or future commits) and Docker container test execution + image pruning. |
| `prepare_and_verify.py` | Zero-LLM smoke test (`--smoke-verify`: container anti-leakage, all 10 base tools + 6 `gita` MCP tools, empty-patch fails & gold-patch passes official grading) and full 50-task pre-indexer (`--preindex`). |
| `runner.py` | Crash-resumable paired `git` vs `git_gita` runner with immediate per-task Docker grading and automatic image pruning (<5 GB peak disk). |
| `grader.py` | Official `swebench 5.0.2` Docker grader (explicit UTF-8/LF handling for Windows + Linux hosts) and statistical analyzer (pass@1, exact McNemar p-values, paired bootstrap 95% CIs, localization-to-resolution funnel). |

## Prerequisites

1. **Python 3.11+**, **`git`**, and a running **Docker daemon**.
2. **Install `gita`** plus SWE-bench / dataset dependencies:
   ```bash
   pip install -e ".[dev]"
   pip install swebench==5.0.2 datasets docker
   ```
3. **Copilot SDK / CLI** (only required for `runner.py`; not needed for `prepare_and_verify.py`).

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `GITA_PAPER_BENCH_DIR` | `evals/runs/paper_swebench` | Root directory for HuggingFace cache, cloned repos, worktrees, logs, and run JSONL artifacts. |

## Step-by-step usage

### 1. Deterministic zero-LLM smoke verification

```bash
python evals/paper_swebench/prepare_and_verify.py --smoke-verify
```

### 2. Pre-clone and zero-leakage index all 50 tasks

```bash
python evals/paper_swebench/prepare_and_verify.py --preindex --workers 3 --repo-parallel 4
```

### 3. Run the paired pass@1 evaluation

```bash
python evals/paper_swebench/runner.py --model claude-opus-5.5 --reasoning-effort medium
```

### 4. Re-grade or analyze predictions

```bash
python evals/paper_swebench/grader.py analyze
```
