# gita

`gita` reads Git repositories as named code entities instead of raw text lines. It parses source files with tree-sitter, tracks functions, classes, methods, and config sections across commits, and answers questions about changes, lineage, churn, and co-change within a fixed token budget. Git remains the source of truth; `gita` never mutates branches, commits, or working-tree files.

## What gita does

`gita` uses a local committed entity index from one CLI, 6 compact plain-text MCP tools, a Python SDK, and a local loopback web viewer:

- Indexed diffs (`gita diff`, `gita show`, `gita expand`) compare persistent entity states at two revisions or overlay your working tree on an indexed baseline, filter out formatting noise, and cap output with exact `tiktoken` counts.
- The index (`gita index`, stored in `.git/gita/index.sqlite` under Schema v4) tracks entities under content-addressed identities (`eid1_...`) across renames and file moves. It also powers rename-aware history (`gita history`), cross-language co-change (`gita related`), missed-edit detection (`gita impact`), churn leaderboards (`gita hotspots`), and pre-edit briefings (`gita context`).

Build the index before querying. Missing or out-of-scope index evidence is an explicit error, never a silent switch to heuristic matching. The old derived engine is retained only as an explicit CLI `--derived` or low-level SDK diagnostic option; the MCP server and AACR benchmark require indexed results.

## Install and quickstart

Requires Python 3.11+ and `git` on `PATH`. No LLM, cloud service, or API key is required.

```bash
# Install from PyPI (distribution name: gita-engine; installs the `gita` CLI and MCP server)
pip install gita-engine

# Or run directly without installing via uvx
uvx gita-engine diff
```

Configure your coding agent and automatic Git hooks in one command inside any repository:

```bash
# 1. Register MCP server (VS Code / Claude Code / Codex) + install post-commit/merge/checkout hooks
gita setup --index

# 2. Inspect uncommitted work or a PR branch as named entities
gita diff
gita diff main...HEAD --interface-only
gita show MyFunction

# 3. Orientation, risk, and co-change queries
gita hotspots --limit 10
gita context MyFunction
gita related MyFunction
gita impact
gita history MyFunction
```

## Questions and tools

| Question | CLI | MCP tool |
| --- | --- | --- |
| What changed between two revisions or in the working tree? | `gita diff [A] [B]` | `gita_diff` |
| What exact code hunks changed in one entity or file? | `gita show <name> A B` | `gita_show` |
| Give me a complete pre-edit briefing in one call | `gita context <name>` | `gita_context` |
| Did my uncommitted edits or PR miss a historically coupled entity? | `gita impact [A] [B]` | `gita_impact` |
| Which other entities and tests historically change alongside this one? | `gita related <name>` | `gita_related` |
| Look up one entity's numbered source or list all symbols in a file | `gita entity <name>` | `gita_entity` |
| Which children changed inside a rolled-up class or file? | `gita expand <name> A B` | `gita_show` |
| Which entities have the highest churn, signature breaks, or oscillations? | `gita hotspots` | CLI / `gita.api` |
| How did this entity evolve across edits, renames, and moves? | `gita history <name>` | CLI / `gita.api` |
| Inspect status, verify integrity, build/update, or garbage-collect | `gita index [--status\|--verify\|--gc]` | CLI / `gita.api` |

## MCP server for coding agents

Run `gita setup` inside your repository to register `gita` automatically in VS Code (`.vscode/mcp.json`), Claude Code (`.mcp.json`), and Codex (`.codex/config.toml`), and install lightweight `post-commit` / `post-merge` / `post-checkout` hooks so the index stays fresh in the background without ever running `gita index` manually. Pass `--global` for user-level agent configs, `--uvx` to launch via `uvx gita-engine serve`, `--dry-run` to preview, or `--uninstall` to revert cleanly.

You can also start the `stdio` MCP server directly with `gita serve`. All 6 MCP tools read the committed index, are strictly read-only, format output as compact plain text with 1-based head line numbers, reuse an in-memory cache for immutable commit-to-commit diff ranges, and refuse to guess on ambiguous names. Note that MCP `gita_diff` defaults to `HEAD^..HEAD`; pass `base="HEAD", head=null` to inspect uncommitted working-tree changes through the read-only indexed overlay.

## Local web explorer

Browse an indexed repository in a read-only loopback web viewer (`http://127.0.0.1:7357`):

```bash
# Inspect your own indexed repository
python -m gita.web --repo . --scope default

# Or scaffold and open the built-in 18-commit sample repository
python -m gita.web --create-demo
```

## Documentation

The full Sphinx documentation lives under [docs/](docs/index.md):

- [Getting started](docs/getting-started/installation.md): installation, five-minute quickstart, and MCP client setup.
- [Guides](docs/guides/structural-diffs.md): structural diffs, indexed history, co-change and impact, context packs and hotspots, and the web explorer.
- [Engineering internals](docs/engineering/why-gita.md): why `gita` exists, two-engine architecture, the indexing loop and strict matching cascade, Schema v4 delta storage and verification, and co-change/budget algorithms with real code walkthroughs.
- [Benchmarks](docs/benchmarks.md): live 35-task AI agent benchmark and six-repository deterministic benchmark with charts and tables.
- [Reference](docs/reference/cli.md): CLI flags, all 6 MCP tools, the Python API, and response/error contracts.

Build the HTML documentation site locally:

```bash
pip install -e ".[docs]"
sphinx-build -W -b html docs docs/_build/html
```

## Boundaries

- `gita` never modifies Git history, branches, or working-tree files.
- Co-change (`gita related`) and impact (`gita impact`) report historical co-change probabilities and supporting commit hashes mined from the entity event log. They are not a static call graph and do not prove runtime safety.
- Indexed history covers first-parent scope with deterministic merge side-parent attribution, not every branch in the commit DAG. Both committed comparison endpoints must belong to the selected generation; an off-first-parent PR base is rejected, including by impact analysis. Queries disclose partial coverage, excluded lockfiles, and parse gaps explicitly instead of treating missing records as proof of absence.
- Indexed adapters cover 10 code languages — Python, JavaScript, TypeScript/TSX, C#, C++, C, Go, Rust, Java, and PHP — plus 4 structured document/config formats (Markdown, JSON, YAML, and TOML). SQL and CUDA are not indexed; coverage records unsupported files and extraction gaps explicitly.
- C, C#, and C++ parsing is structural: there is no compiler, macro expansion, or semantic declaration linking. `.h` files use the C++ grammar, `.c` files use the C grammar, and syntax errors mark a file's indexed coverage as unknown (`parse_error`).
- The index lives at `<git-common-dir>/gita/index.sqlite` and is shared across linked worktrees using named scopes. Schema v4 is required; incompatible schemas are preserved intact until you run `gita index --rebuild`.

## Benchmark highlights

We evaluated `gita` against raw `git` tools across 35 live AI coding tasks (Copilot SDK / `gpt-6.1-sol`, blinded `claude-sonnet-5` ReviewBench judge) and six public repositories spanning Python, TypeScript, Rust, Go, and C#. Full tables and charts live in [docs/benchmarks.md](docs/benchmarks.md).

| Metric | `git` baseline | `gita` | Change |
| --- | ---: | ---: | ---: |
| ReviewBench real bugs caught (15 PRs, 195 golden bugs) | 29 | 34 | +17.2% |
| ReviewBench false alarms | 17 | 13 | -23.5% |
| ReviewBench micro precision / F1 | 59.5% / 23.8% | 70.5% / 28.0% | +11.0 pts / +4.2 pts |
| SWE-bench source file F1 (20 tasks) | 71.0% | 73.3% | +2.3 pts |
| Cache-adjusted token cost (all 35 tasks) | 1,125k | 983k | -12.7% (-21.8% SWE-bench, -4.8% ReviewBench) |
| Tool output tokens returned to agent | 648k | 509k | -21.4% (`read_file` -54%, raw `git_diff` -100% on PRs) |
| New context written into prompt cache | 741k | 571k | -22.9% |

Across the six public open-source repositories (834 commits, 109,124 symbols, 151,672 events): 6 of 6 repositories pass full byte-match integrity verification with zero errors, 1-call `gita context` cuts pre-edit tokens by 97.1% (median 235 to 516 tokens), `gita diff` cuts total diff tokens by 88.7%, `gita + grep` catches 94 related files in the top 10 where `git grep` returned zero matches, and `gita history` preserves 76 of 76 cross-file moves (100%) versus 1 of 76 (1.3%) for `git log -L`.

[Benchmarks](docs/benchmarks.md) |
[License](LICENSE)