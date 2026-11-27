# Quickstart

Get `gita` installed and run its core commands on any Git repository in under three minutes.

## Install

`gita` requires Python 3.11+ and Git on your `PATH`.

```bash
git clone https://github.com/DevPranjal/gita.git
cd gita
pip install -e .
```

Verify the install:

```bash
gita --help
```

Tree-sitter language grammars download automatically on first use. If you want to pre-fetch them ahead of time:

```bash
python -c "from tree_sitter_language_pack import download; download(['python','javascript','typescript','tsx','csharp','cpp','go','rust','json','yaml','toml','markdown'])"
```

## 1. Run a structural diff (no index needed)

`gita diff` works immediately on any repository with no setup:

```bash
# Uncommitted changes in your working tree
gita diff

# Compare two commits or branches
gita diff main HEAD

# Show only public signature or interface changes
gita diff main HEAD --interface-only
```

Instead of raw line hunks, `gita diff` lists which named functions, classes, and methods changed and filters out formatting and import noise. Drill into one entity with `gita show`:

```bash
gita show rollup_lines
```

## 2. Build the local entity index

History, co-change, hotspots, and context packs read from a local SQLite index stored inside `.git/gita/index.sqlite`.

```bash
gita index
```

Re-running `gita index` after new commits updates only the new commits incrementally. You can check database integrity at any time:

```bash
gita index --verify
```

## 3. Ask history and impact questions

Once the index exists, run entity-level queries:

```bash
# Trace a function across renames and file moves
gita history rollup_lines

# See which entities historically change alongside it
gita related rollup_lines

# Check the historical blast radius of your current uncommitted edits
gita impact

# Find the most frequently edited and oscillating entities
gita hotspots --limit 10
```

## 4. Get a one-shot context pack before editing

Before editing a function, or before asking a coding agent to edit it, run `gita context`:

```bash
gita context rollup_lines
```

This returns the current source code, recent commit diffs, coupled peers, churn signals, and any live uncommitted changes in one compact response fitted to a default budget of 3,000 tokens.

## 5. Open the Web Explorer

Prefer a visual interface? Launch the local browser viewer:

```bash
python -m gita.web
```

Open `http://127.0.0.1:7357` to browse files, inspect entity timelines, and view structural diffs.

## Next steps

- [Connect an AI agent via MCP](mcp.md)
- [Learn how structural diffs and history work](guides/diffs-and-history.md)
- [Explore co-change, impact, and context packs](guides/impact-and-context.md)
