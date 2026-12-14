# Quickstart

This walkthrough takes about five minutes on any Git repository that contains Python, TypeScript, JavaScript, C#, Go, Rust, C++, C, Java, or PHP code.

## Step 1: Read your working tree as entities

Build the entity index, then run `gita diff` inside a repository that has uncommitted edits:

```bash
gita index
gita diff
```

To inspect a specific commit or pull request branch instead, pass two revisions or Git's triple-dot range syntax:

```bash
gita diff HEAD~1 HEAD
gita diff main...HEAD
```

A typical output starts with a headline, groups changes by file, and prints only the code hunks that fit inside the token budget:

```text
3 material changes across 2 files (1 cosmetic filtered)

src/gita/api.py
  ~ context (body)
  ~ diff (signature, body)

src/gita/index/context_pack.py
  ~ _collect_churn_stats (body)
  ~ _fit_context_budget (body)
```

If an entity has only formatting or comment edits, `gita` counts it in the headline as cosmetic and omits its diff lines. If a container or test file has many edited children, `gita` rolls them into a single line such as `Tests (+12 nested)`.

To drill into one function or rolled-up container, run:

```bash
gita show _fit_context_budget
gita expand src/gita/index/context_pack.py
```

To see only edits that alter a public signature (parameters, return types, or visibility):

```bash
gita diff main...HEAD --interface-only
```

## Step 2: Keep the local entity index current

Diffs, drill-downs, history, co-change, impact, hotspots, and context packs all use the same local entity index. No query silently falls back to heuristic entity matching.

Incrementally update it after new commits from the repository root:

```bash
gita index
```

On a 440-commit polyglot repository, an initial build finishes in roughly 6 seconds and writes a SQLite database inside `.git/gita/index.sqlite`. Your Git objects, branches, and working tree are untouched.

Check what was indexed:

```bash
gita index --status
```

If you want the index to update automatically whenever you commit, merge, or switch branches (and register `gita`'s MCP server in VS Code, Claude Code, and Codex at the same time), run:

```bash
gita setup
```

Or install only the Git hooks with `gita index --install-hook`. Subsequent incremental updates run in the background, process only the new commits, and usually complete in well under a second.

## Step 3: Ask questions that Git cannot answer

Once the index exists, try four commands against a function or class that you edit often.

Find the riskiest and most frequently edited entities in the repository:

```bash
gita hotspots --limit 10
```

See which other functions, config files, and tests historically change alongside an entity:

```bash
gita related _fit_context_budget
```

Before opening a pull request, check whether your current uncommitted changes missed a historically coupled file or test:

```bash
gita impact
```

Generate a single pre-edit briefing for an entity (identity, source code, working-tree delta, churn risk, recent material commits, and coupled siblings) inside a 3,000-token cap:

```bash
gita context _fit_context_budget
```

## Step 4: Inspect history across renames

Trace every material commit that touched an entity, even if it was renamed or moved to a different file:

```bash
gita history _fit_context_budget --indexed
```

If a bare name matches more than one entity in the repository, `gita` does not pick one silently. It prints all matching candidates with their paths and short entity identifiers (`eid1_...` or `oeid1_...`) so you can rerun the command with an unambiguous target.

## Next steps

- Wire `gita` into your coding agent via [MCP setup](mcp-setup.md).
- Read [Guides](../guides/structural-diffs.md) for task-specific flags and output shapes.
- Read [Engineering internals](../engineering/why-gita.md) to see how the matcher, delta store, and token budget work in code.
