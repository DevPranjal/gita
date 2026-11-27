# How gita works

This page explains why `gita` exists, how its two engines fit together, and what boundaries it enforces by design.

## The gap in Git

Git stores snapshots of bytes and files. That model works well for version control, and poorly for three daily engineering questions:

1. **Structural review:** When a commit reformats code or reorders imports alongside a two-line bug fix, `git diff` prints every touched line with equal weight.
2. **Rename-safe history:** When a function moves to a new file or gets renamed, `git log -L` stops at the move boundary.
3. **Cross-file coupling:** Static call graphs follow explicit imports, so they miss handlers linked to JSON schemas, Terraform/YAML configs, or tests in another language.

## Two engines, one vocabulary

`gita` splits fast ephemeral reads from persistent history:

```{mermaid}
flowchart TB
    subgraph E1["Engine 1: Structural diff (on demand)"]
        A1["Two Git revisions or working tree"] --> A2["Tree-sitter extraction"]
        A2 --> A3["Entity diff, noise filter, rollup & token budget"]
    end

    subgraph E2["Engine 2: Indexed entity history (SQLite)"]
        B1["First-parent commit walk + merge parents"] --> B2["Tree-sitter extraction + 3-stage matcher"]
        B2 --> B3["Schema v3 delta SQLite store"]
        B3 --> B4["Lineage · Co-change · Impact · Hotspots · Context"]
    end

    A3 --> S["CLI · MCP Server · Web Explorer"]
    B4 --> S
```

- **Engine 1 (structural diff)** parses only the files changed between two revisions. It needs no database and works on any repository immediately.
- **Engine 2 (indexed entity history)** walks commits once, matches entities across commits into stable IDs (`oeid1_...`), and stores compressed deltas in `<git-common-dir>/gita/index.sqlite`. Subsequent commits update incrementally in seconds.

Both engines share the same Tree-sitter extractors in `src/gita/entities/` and the same `path::Container::name` naming scheme.

## Supported languages and code-first defaults

`gita` extracts named entities from:

- **Code:** Python, JavaScript, TypeScript, TSX, C#, C++, Go, and Rust.
- **Docs and config:** Markdown headings, JSON, YAML, and TOML.

Lockfiles (`package-lock.json`, `yarn.lock`, `poetry.lock`, `Cargo.lock`, `pnpm-lock.yaml`) and large generated data files are excluded by default so they do not flood the index with tens of thousands of synthetic leaf keys. Unsupported files (such as `.sql` or `.c`) and syntax errors are recorded explicitly in the `coverage` table instead of being silently dropped.

## Explicit design boundaries

- **Read-only on Git:** `gita` never runs mutating Git commands, rewrites commits, or edits working-tree files.
- **No compiler or type checker:** C# and C++ parsing is structural only (no macro expansion or compiler symbol resolution).
- **No silent guessing:** Ambiguous bare names return all matching entity IDs and exit non-zero. Missing history coverage is disclosed in query metadata instead of claiming an entity never existed.
- **Co-change is statistical:** `gita related` and `gita impact` report observed commit correlations with commit hashes, not a static proof of runtime reachability.
