# gita

`gita` reads Git repositories as named code entities instead of raw text lines. It parses source files with tree-sitter, tracks functions, classes, methods, and config sections across commits, and answers questions about changes, history, churn, and co-change within a fixed token budget.

## What gita does

Git stores snapshots of bytes and renders differences as line hunks. When a commit reformats a file, moves a function to another module, or touches 200 lines of generated JSON, `git diff` sends all of those lines to the reader or to a coding agent.

`gita` sits beside Git as a read-only analysis layer with two engines. The structural diff engine parses two revisions on demand, separates formatting edits from code edits, rolls up large containers and test files, and fits the result inside a strict token cap (default 2,000 tokens). The committed entity index walks repository history once, assigns each entity a content-addressed identifier (`eid1_...`), and stores events in a local SQLite database under `.git/gita/`. Queries over that database answer lineage, historical co-change, change impact, churn hotspots, and one-shot pre-edit briefings without reading Git history again.

```mermaid
flowchart LR
    Git[(Git object store)] --> Diff[Structural diff engine<br/>stateless, on demand]
    Git --> Indexer[Entity indexer<br/>tree-sitter + strict matcher]
    Indexer --> DB[(Local SQLite index<br/>.git/gita/index.sqlite)]
    Diff --> Interfaces[CLI, MCP server, Python API, Web UI]
    DB --> Interfaces
```

## Measured results on real repositories

We benchmarked `gita` against raw `git` tools in two suites: 35 live AI coding tasks (20 SWE-bench localization tasks and 15 ReviewBench pull-request reviews on Copilot SDK / `gpt-6.1-sol`) and six public open-source repositories across Python, TypeScript, Rust, Go, and C# (834 commits, 109,124 symbols, and 151,672 changes). Full tables, figures, and real commit examples live on the [Benchmarks](benchmarks.md) page.

| What we measured | Measured result (`gita` vs raw `git`) |
| --- | --- |
| ReviewBench PR bug detection (15 PRs, blinded judge) | 34 vs 29 real bugs caught (+17.2%), false alarms cut 17 to 13 (-23.5%), precision 70.5% vs 59.5% |
| Live agent cache-adjusted token cost (all 35 tasks) | -12.7% overall (-21.8% on SWE-bench, -4.8% on ReviewBench), with -21.4% tool output tokens |
| Index byte-match integrity check | 6 of 6 public repositories pass with 0 errors across 109,124 symbols |
| Related files found in top 5 suggestions | `gita + grep` beats `git grep` on all 6 repositories (29.9% vs 20.1% average; 94 grep-blind catches in top 10) |
| One-shot pre-edit context (`gita context` vs 4 calls) | 97.1% fewer tokens (median 235 to 516 tokens), 75% fewer calls |
| Structural diff compression (`gita diff` vs `git diff`) | 88.7% fewer total tokens across 120 commits |
| Cross-file move survival (`gita` vs `git log -L`) | 76 of 76 moves preserved (100%) vs 1 of 76 (1.3%) |
| Never-guessing safety checks | 180 of 180 ambiguous short names refused; 0 of 150 unrelated pairs falsely linked |

## How this documentation is organized

- [Getting started](getting-started/installation.md) covers installation, a five-minute walkthrough on your own repository, and connecting the 6 MCP tools to VS Code, Claude Code, or Codex.
- [Guides](guides/structural-diffs.md) walk through everyday tasks: reading structural diffs, tracing entity history across renames, checking historical co-change and impact, building one-shot context packs for agents, and browsing a repository in the local web interface.
- [Engineering internals](engineering/why-gita.md) explain the design and source code of `gita`, including the indexing loop, the strict matching cascade, Schema v4 delta storage, cryptographic verification, and the co-change and token-trimming algorithms.
- [Benchmarks](benchmarks.md) report the live 35-task AI agent benchmark and the six-repository deterministic benchmark, including speed, related-file replay, token compression, move survival, and remaining bottlenecks.
- [Reference](reference/cli.md) lists every CLI command and flag, all 6 MCP tools, the Python API, and the response and error contracts.

```{toctree}
:maxdepth: 2
:caption: Getting started

getting-started/installation
getting-started/quickstart
getting-started/mcp-setup
```

```{toctree}
:maxdepth: 2
:caption: Guides

guides/structural-diffs
guides/indexed-history
guides/co-change-and-impact
guides/agent-context-packs
guides/web-explorer
```

```{toctree}
:maxdepth: 2
:caption: Engineering internals

engineering/why-gita
engineering/architecture
engineering/indexing-and-matching
engineering/storage-and-verification
engineering/co-change-and-context-engine
```

```{toctree}
:maxdepth: 2
:caption: Evaluation

benchmarks
```

```{toctree}
:maxdepth: 2
:caption: Reference

reference/cli
reference/mcp-tools
reference/python-api
reference/contracts-and-errors
```
