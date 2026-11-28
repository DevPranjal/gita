# Benchmarks

This page reports two benchmark suites for `gita`:

1. A live AI coding agent benchmark across 35 real software engineering tasks (20 SWE-bench issue localization tasks and 15 ReviewBench pull-request code reviews) comparing the same agent with raw `git` tools against the same agent with `gita`.
2. A deterministic six-repository systems and history benchmark across Python, TypeScript, Rust, Go, and C# measuring index size, query speed, historical related-file prediction, token compression, cross-file move tracking, and integrity checks with no language model involved.

## Live AI agent benchmark (35 tasks)

We ran 35 paired tasks through the GitHub Copilot SDK using `gpt-6.1-sol`. Both arms received the exact same prompt, repository checkout, and base file tools (`read_file`, `search_code`, `list_files`, `git_diff`, `git_log`, `git_show`). The `gita` arm added `gita`'s six compact plain-text MCP tools (`gita_diff`, `gita_show`, `gita_context`, `gita_impact`, `gita_related`, `gita_entity`).

ReviewBench bug findings were graded by a blinded `claude-sonnet-5` judge that saw anonymized review comments without knowing which arm produced them. SWE-bench outputs were scored automatically against each issue's ground-truth patch files, edited symbols, and test files.

![Live AI agent benchmark overview: gita vs raw git tools across 35 tasks](_static/benchmarks/fig_agent_overview.svg)

### Headline numbers across all 35 tasks

| Metric | `git` baseline | `gita` | Change |
| --- | ---: | ---: | ---: |
| ReviewBench real bugs caught (of 195 golden bugs) | 29 | 34 | +17.2% |
| ReviewBench false alarms | 17 | 13 | -23.5% |
| ReviewBench bug precision (micro) | 59.5% | 70.5% | +11.0 pts |
| ReviewBench bug F1 (micro) | 23.8% | 28.0% | +4.2 pts |
| ReviewBench high-severity bugs caught (of 20) | 9 | 9 | 0 |
| SWE-bench source file F1 | 71.0% | 73.3% | +2.3 pts |
| SWE-bench source file recall | 70.4% | 71.7% | +1.3 pts |
| SWE-bench entity recall | 44.0% | 41.5% | -2.5 pts |
| SWE-bench test file recall | 69.6% | 64.6% | -5.0 pts |
| Cache-adjusted token cost (all 35 tasks) | 1,125k | 983k | -12.7% |
| Tool output tokens returned to agent (all 35 tasks) | 648k | 509k | -21.4% |
| New context written into prompt cache (all 35 tasks) | 741k | 571k | -22.9% |
| Total tool calls (all 35 tasks) | 761 | 730 | -4.1% |

Effective (cache-adjusted) token cost weights uncached input at 1.0x, cached prompt reads at 0.1x, and generated output tokens at 4.0x.

### Breakdown by benchmark track

| Metric | SWE-bench (20 tasks): `git` vs `gita` | ReviewBench (15 PRs): `git` vs `gita` |
| --- | ---: | ---: |
| Mean cache-adjusted cost per task | 26.0k vs 20.4k (-21.8%) | 40.3k vs 38.4k (-4.8%) |
| Mean tool output per task | 15.1k vs 10.5k (-30.3%) | 23.1k vs 19.9k (-13.7%) |
| Mean new context (cache writes) | 17.6k vs 12.1k (-31.3%) | 25.9k vs 21.9k (-15.2%) |
| Median raw input tokens | 46.4k vs 44.5k (-4.1%) | 75.4k vs 64.7k (-14.1%) |
| Mean raw input tokens | 58.4k vs 51.3k (-12.2%) | 113.8k vs 126.1k (+10.8%) |
| Mean tool calls per task | 21.3 vs 19.5 (-8.2%) | 22.4 vs 22.7 (+1.2%) |
| `gita` tool calls used | 0 vs 120 (6.0 / task) | 0 vs 166 (11.1 / PR) |

On ReviewBench, the median raw input dropped 14.1% (75.4k to 64.7k) while the mean rose 10.8% because two large pull requests triggered deeper multi-turn investigation through `gita_show` and `gita_context`. That deeper inspection caught five additional real bugs while cutting false alarms from 17 to 13 and still lowering cache-adjusted cost by 4.8%.

On SWE-bench, `gita` cut cache-adjusted cost by 21.8% and lifted source file F1 from 71.0% to 73.3%. Entity recall (44.0% vs 41.5%) and test file recall (69.6% vs 64.6%) were slightly lower than the `git` baseline because the agent stopped earlier once it had the target source file in view.

### Where the token savings come from

![Where token savings come from across SWE-bench and ReviewBench](_static/benchmarks/fig_agent_context_efficiency.svg)

Every `gita` MCP tool returns compact plain text with 1-based line numbers from the current file. Because the agent already has exact line coordinates and surrounding code from `gita_diff`, `gita_show`, `gita_context`, and `gita_entity`, it reads far fewer whole files:

- Across SWE-bench, `read_file` output fell 54% (from 10.5k to 4.9k tokens per task) and total tool output fell 30.3%.
- Across ReviewBench, `read_file` output also fell 54% (from 12.2k to 5.6k tokens per PR) and raw `git_diff` output dropped 100% (from 8.8k to 0 tokens per PR) because agents switched completely to `gita_diff` and `gita_show`.

## Six-repository systems and history benchmark

To measure storage, speed, historical prediction, token compression, move tracking, and integrity without any language model in the loop, we cloned six public open-source repositories spanning five languages:

| Repository | Language | Tracked files | Commits indexed | Tracked symbols | Recorded changes | Index integrity |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `DevPranjal/gita` | Python | 153 | 74 | 4,140 | 6,057 | PASS (0 errors) |
| `encode/httpx` | Python | 125 | 160 | 3,261 | 5,340 | PASS (0 errors) |
| `colinhacks/zod` | TypeScript | 746 | 160 | 20,849 | 30,989 | PASS (0 errors) |
| `BurntSushi/ripgrep` | Rust | 231 | 160 | 8,902 | 13,862 | PASS (0 errors) |
| `spf13/cobra` | Go | 66 | 160 | 2,431 | 4,730 | PASS (0 errors) |
| `Humanizr/Humanizer` | C# | 2,770 | 120 | 69,541 | 90,694 | PASS (0 errors) |

Across all six repositories, `gita` indexed 834 commits, 109,124 symbols, and 151,672 symbol-level changes. Every generated Schema v4 SQLite index passed a full integrity check verifying every stored symbol against the exact source bytes in Git.

### Summary of six-repository results

| What we measured | Result across 6 public repositories |
| --- | --- |
| Index integrity check | 6 of 6 repositories pass with 0 byte-match errors across 109,124 symbols |
| Total SQLite storage across all 6 repos | 1,102.9 MB (55.6 MB on `gita` up to 470.0 MB on `Humanizer`) |
| Related files found in top 5 suggestions | `gita + grep` beats `git grep` alone on all 6 repositories (29.9% vs 20.1% average; up to +127% on `cobra`) |
| Related files missed completely by `grep` | 94 files found in `gita`'s top 10 where `git grep` returned 0 matches (42 config/doc, 29 production code, 18 tests) |
| Pre-edit context token savings | 97.1% fewer tokens (1,643,601 down to 48,200 across 120 lookups) and 75% fewer calls (4 down to 1) |
| Diff token savings | 88.7% fewer total tokens across 120 commits (1,056,213 down to 119,759) |
| History survival across file moves | `gita` preserves 76 of 76 moved symbols (100%); `git log -L` preserves 1 of 76 (1.3%) |
| Never-guessing safety checks | 180 of 180 ambiguous short names refused (100%); 0 of 150 unrelated code pairs falsely linked |

## Speed and disk usage

![Figure 1. Speed and disk usage across six public repositories](_static/benchmarks/fig1_systems_physics.svg)

| Repository | Language | Initial index (s) | Per-commit median (ms) | Index size (MB) | `related` median (ms) | `context` median (ms) | `history` median (ms) | `git log -L` median (ms) | History speedup |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gita` | Python | 19.6 | 1,507.1 | 55.6 | 12.1 | 194.2 | 35.1 | 126.4 | 3.6x |
| `httpx` | Python | 82.6 | 1,923.8 | 102.2 | 13.7 | 195.8 | 29.8 | 128.4 | 4.3x |
| `zod` | TypeScript | 1,358.6* | 12,184.4 | 229.9 | 12.1 | 184.1 | 97.9 | 127.6 | 1.3x |
| `ripgrep` | Rust | 143.2 | 2,218.5 | 151.9 | 3.8 | 177.2 | 47.0 | 131.6 | 2.8x |
| `cobra` | Go | 82.1 | 1,945.2 | 93.3 | 2.6 | 161.3 | 24.1 | 132.8 | 5.5x |
| `Humanizer` | C# | 1,165.0 | 7,521.4 | 470.0 | 30.8 | 179.9 | 248.2 | 124.1 | 0.5x |

*Note: `zod`'s initial index ran while other local builds competed for CPU; on an unloaded machine it finishes in roughly 5 to 6 minutes.*

Queries stay fast across all six codebases. `gita related` finishes in 2.6 to 30.8 ms, and `gita context` runs in 161.3 to 195.8 ms even on `Humanizer` (2,770 files and 69,541 symbols). `gita history` beats `git log -L` on five of six repositories (1.3x to 5.5x faster).

Three bottlenecks remain clear from these numbers:

1. Large markdown changelogs and YAML translation files inflate index size and build time. `httpx` includes a `CHANGELOG.md` that splits into 9,976 markdown sections, and `Humanizer` includes large YAML translation files (`et.yml` at 631 KB, `ml.yml` at 485 KB, `kn.yml` at 378 KB) that expand into tens of thousands of keys. Applying tighter caps to large non-code data files will cut disk usage and build time further.
2. Per-commit update time sits around 1.5 to 2.2 seconds on medium repositories and reaches 7.5 to 12.2 seconds on `Humanizer` and `zod` because publishing a new commit reloads the active symbol frontier.
3. On `Humanizer`, `gita history` takes 248.2 ms versus 124.1 ms for `git log -L` because reading history scans 90,694 change records through SQL views.

## Predicting related files before a commit exists

![Figure 2. Predicting related files right before each commit happened](_static/benchmarks/fig2_impact_replay.svg)

Across 280 real multi-file commits (895 other changed files to predict), `gita` and `git grep` find mostly different files. Combining both (`gita + grep`) beats `git grep` alone on all six repositories:

| Repository | Commits tested | Other changed files | `grep` Top 5 | `gita impact` Top 5 | `gita + grep` Top 5 | File co-change Top 5 | `grep` Top 10 | `gita + grep` Top 10 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gita` | 35 | 128 | 24.7% | 23.2% | 36.0% | 38.0% | 30.4% | 49.0% |
| `httpx` | 50 | 149 | 19.5% | 15.8% | 26.2% | 33.0% | 23.8% | 33.3% |
| `zod` | 50 | 152 | 23.4% | 15.8% | 38.6% | 46.8% | 24.0% | 40.0% |
| `ripgrep` | 50 | 162 | 29.0% | 4.4% | 32.9% | 33.1% | 33.5% | 33.9% |
| `cobra` | 45 | 96 | 13.6% | 17.8% | 30.9% | 43.6% | 17.0% | 35.0% |
| `Humanizer` | 50 | 208 | 11.1% | 8.2% | 16.4% | 11.9% | 15.9% | 18.0% |

The simpler file-level co-change baseline finds more files overall (34.1% in top 5 and 39.2% in top 10 on average) because matching entire files casts a broader net than matching individual functions. The trade-off is precision: `gita` points to exact functions and config sections (`file::Symbol`) backed by commit hashes, and pairing `gita` with `git grep` reaches 29.9% in top 5 and 34.1% in top 10 while beating file-level co-change on `Humanizer` (16.4% vs 11.9%).

### Related files missed by grep and confidence accuracy

![Figure 3. Related files missed by text search and confidence score accuracy](_static/benchmarks/fig3_grep_blind_calibration.svg)

Looking at the top 10 suggestions across all 895 changed files, `gita impact` caught 94 files that `git grep` missed completely, `git grep` caught 101 files that `gita` missed, and only 43 files appeared in both lists. Change history helps most where files do not share a symbol name:

- Config and documentation (235 changed files): `gita` found 59 files versus 39 for `grep`, and 42 of those 59 catches (71%) were completely invisible to `grep`.
- Production code (401 changed files): `gita` found 29 related code files that `grep` missed.
- Test suites (259 changed files): `gita` found 18 related test files that `grep` missed.

Panel (b) shows a gap in how `gita` currently scores confidence: predictions in the 90% to 100% bucket only matched 19.9% of the time (across 266 predictions). Most items in that bucket are symbol pairs that changed together just twice in history (`2 / 2 = 100%`). Requiring more shared commits before reporting high confidence will make the percentage score match real-world hit rates much more closely.

### Real commits where grep found nothing

Every example below was predicted right before the commit happened, while `git grep` returned zero matches for the edited symbol name in the target file:

| Repository | Commit | Changed symbol | Suggested by `gita` | Rank | Confidence | Shared commits |
| --- | --- | --- | --- | ---: | ---: | ---: |
| `DevPranjal/gita` | `d3034a5204` | `src/gita/revisions.py::diff_revisions` | `src/gita/vcs/git.py::Repo::raw_diff` | #2 | 67% | 2 |
| `DevPranjal/gita` | `379aa79a0f` | `src/gita/cli/__init__.py::_parser` | `tests/test_cli.py::TestJson::test_emits_valid_json` | #2 | 50% | 2 |
| `encode/httpx` | `c34809e815` | `pyproject.toml::classifiers` | `.github/workflows/test-suite.yml::jobs::tests::strategy` | #1 | 100% | 2 |
| `encode/httpx` | `1805ee0d22` | `httpx/_client.py::__init__` | `httpx/_api.py::delete` | #1 | 50% | 2 |
| `colinhacks/zod` | `b500a2ee95` | `packages/zod/jsr.json::version` | `packages/zod/package.json::version` | #1 | 100% | 9 |
| `spf13/cobra` | `8cb30f9ca5` | `completions.go::getCompletions` | `completions_test.go::TestCompleteWithDisableFlagParsing` | #2 | 50% | 2 |

## Token and tool-call savings

![Figure 4. Token and tool-call savings across six public repositories](_static/benchmarks/fig4_context_compression.svg)

| Repository | Raw diff median | `gita diff` median | Total diff savings | 4-call read median | `gita context` median | Context savings | Median compression |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gita` | 2,989 | 1,929 | 95.8% | 18,406 | 288 | 98.1% | 57.0x |
| `httpx` | 221 | 189 | 18.0% | 11,122 | 235 | 97.6% | 47.7x |
| `zod` | 1,169 | 1,197 | 8.2% | 6,313 | 516 | 91.9% | 12.4x |
| `ripgrep` | 487 | 434 | 33.7% | 19,716 | 396 | 97.6% | 47.1x |
| `cobra` | 286 | 217 | 23.2% | 17,010 | 410 | 97.3% | 41.9x |
| `Humanizer` | 885 | 797 | 43.2% | 7,532 | 395 | 95.7% | 20.1x |

One compact `gita context` call saves 91.9% to 98.1% of tokens across the six repositories (97.1% overall, from 1,643,601 tokens down to 48,200 across 120 lookups) while replacing four separate tool calls with one. Median pre-edit briefings stay between 235 and 516 tokens. Across 120 commits, `gita diff` cuts total diff tokens by 88.7% (1,056,213 down to 119,759), with the largest savings on multi-file commits where raw `git diff` exceeds 30,000 tokens.

## History survival across file moves and safety checks

![Figure 5. History survival across file moves and never-guessing safety checks](_static/benchmarks/fig5_lineage_honesty.svg)

| Repository | Real file moves tested | `gita` history preserved | `git log -L` preserved | Average commits found (`gita` / `git -L`) | Ambiguous short names refused | False links on unrelated code |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| `gita` | 1 | 100.0% | 100.0% | 3.00 / 2.00 | 30 / 30 (100%) | 0 / 25 (0%) |
| `httpx` | 25 | 100.0% | 0.0% | 2.52 / 1.24 | 30 / 30 (100%) | 0 / 25 (0%) |
| `zod` | 0 | n/a | n/a | 0.00 / 0.00 | 30 / 30 (100%) | 0 / 25 (0%) |
| `ripgrep` | 0 | n/a | n/a | 0.00 / 0.00 | 30 / 30 (100%) | 0 / 25 (0%) |
| `cobra` | 25 | 100.0% | 0.0% | 5.36 / 3.36 | 30 / 30 (100%) | 0 / 25 (0%) |
| `Humanizer` | 25 | 100.0% | 0.0% | 3.40 / 2.28 | 30 / 30 (100%) | 0 / 25 (0%) |

Across 76 real cross-file moves found in the indexed commit windows, `gita` preserved pre-move history on all 76 symbols (100%), while `git log -L` lost pre-move history on 75 of 76 (1.3% survival) because line tracking stops when code moves between files. Across all six repositories, `gita` refused every ambiguous short name (180 of 180) instead of picking one at random, and created zero false links across 150 pairs of unrelated deleted and added symbols.

## Running the suite yourself

Clone the six public repositories into a folder, point `GITA_BENCH_REPOS` to that folder, and run the scripts:

```bash
export GITA_BENCH_REPOS=/path/to/gita-bench-repos
python evals/phase_a/run_benchmark.py
python evals/phase_a/make_figures.py
python evals/phase_a/build_dashboard.py
```

The standalone interactive report is written to `evals/phase_a/dashboard.html`, and all five charts are saved as SVGs and 300 DPI PNGs under `evals/phase_a/figures/`.
