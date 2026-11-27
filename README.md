# gita

Entity-level Git intelligence for developers and coding agents.

Git tracks files and lines. `gita` parses commits with Tree-sitter and builds a local SQLite index of functions, classes, methods, and sections. You get noise-free structural diffs, history that follows renames across files, co-change and blast-radius queries, hotspot detection, and one-shot context packs fitted to a token budget.

[Read the documentation](https://devpranjal.github.io/gita/)

## Install

```bash
git clone https://github.com/DevPranjal/gita.git
cd gita
pip install -e .
```

Requires Python 3.11+ and Git. Tree-sitter grammars download on first use.

## Quick tour

```bash
# Structural diff of uncommitted work (no index required)
gita diff

# Build the local SQLite entity index inside .git/gita/index.sqlite
gita index

# One-shot pre-edit briefing for an entity (source, history, coupled peers, live edits)
gita context rollup_lines

# Entities that historically change with a symbol, plus supporting commits
gita related rollup_lines

# Blast radius for uncommitted edits or a branch range
gita impact
gita impact main HEAD

# Most frequently changed and oscillating entities
gita hotspots --limit 10

# Visual browser UI
python -m gita.web
```

## Connect to an AI agent (MCP)

Start the local MCP server with `gita serve` (stdio transport) and add it to VS Code, Claude Desktop, or Cursor:

```json
{
  "mcpServers": {
    "gita": {
      "command": "gita",
      "args": ["serve"]
    }
  }
}
```

The server exposes 14 tools, including `gita_diff`, `gita_show`, `gita_context`, `gita_related`, `gita_impact`, `gita_hotspots`, and `gita_history`.

## What gita does and does not do

- `gita` never modifies Git history, branches, or working-tree files.
- `gita related` and `gita impact` report historical co-change probabilities with commit hashes. They are not a static call graph and do not prove runtime safety.
- Supported languages: Python, JavaScript, TypeScript, TSX, C#, C++, Go, Rust, Markdown, JSON, YAML, and TOML. Lockfiles and unsupported files are reported explicitly in coverage metadata.
- The local index lives in `<git-common-dir>/gita/index.sqlite` and is verified read-only with `gita index --verify`.

## Evaluation highlights

In a controlled GPT-5.6 Sol code-review study covering 135 paired pull-request reviews across 46 repositories (same review prompt with and without `gita`):

| Metric | Git baseline | Git + gita | Change |
| --- | ---: | ---: | --- |
| Reported AI credits per review | 35.94 | 27.64 | 23.1% lower |
| Serialized tool-output tokens per review | 43,144 | 35,063 | 18.7% lower |
| Model input tokens per review | 163,235 | 150,922 | 7.5% lower point estimate |
| Tool calls per review | 34.7 | 33.3 | 4.0% fewer |
| `gita` tool invocation | Not available | 135/135 reviews | 100% |

Reported-credit savings had a 95% confidence interval of 18.0% to 27.1% lower in that environment. Credits depend on prompt caching, and the input-token interval includes zero change.

[Documentation](https://devpranjal.github.io/gita/) |
[Evaluation results](evals/RESULTS.md) |
[Changelog](CHANGELOG.md) |
[License](LICENSE)
