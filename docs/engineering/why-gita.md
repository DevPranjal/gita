# Why gita exists

Git tracks byte snapshots of files and compares them line by line. That model works well for version storage, merging, and transport, and `gita` does not try to replace it. Instead, `gita` solves a narrower problem that shows up whenever a person or a coding agent reads a repository to understand what changed and what to edit next.

## Four problems with raw Git output

### 1. Line diffs mix noise with behavior

Reformatting a file, sorting imports, or editing a docstring produces dozens of `+` and `-` lines alongside three lines of unchanged context around every hunk. When a coding agent runs `git diff`, those bytes fill the context window and are re-sent to the model on every later turn. A human reviewer has to scan past the formatting edits by eye to find the one branch condition that changed.

### 2. File paths break when code moves

`git log -L` tracks a line range inside one path. When a developer extracts a helper into a new file, renames a method, or splits a module, line history loses continuity unless you reconstruct the move manually.

### 3. Static call graphs stop at language borders

An IDE or language server can trace callers inside Python or inside C#. Real repositories cross those borders constantly: a C# controller endpoint, a TypeScript client hook, a YAML pipeline config, and a Markdown contract often change in the same commit without sharing a compiler symbol table.

### 4. Pre-edit orientation takes too many round trips

Before editing an unfamiliar function, an agent normally runs one tool to locate the symbol, another to read the file, a third to inspect recent `git log` commits, a fourth to check uncommitted edits, and more calls to find related tests. Each step adds latency and repeats the conversation transcript.

## Design principles

Six rules appear across both engines:

1. Read-only toward Git. `gita` never mutates branches, commits, refs, or working-tree files. Its local index lives inside `.git/gita/index.sqlite` and can be deleted at any time without affecting Git.
2. Exact identity over silent guessing. When matching entities across commits, the indexer accepts continuity only when exact structural rules hold (matching locator, exact blob, or exact own/body/subtree tokens). When an edit is ambiguous or too large, the indexer records a boundary and stores similarity leads separately as unaccepted candidates. When a user passes an ambiguous name on the CLI or MCP, `gita` returns the matching candidates instead of picking one.
3. Explicit coverage disclosure. If a file fails to parse, exceeds the size limit, hits a parse timeout, or belongs to an excluded lockfile pattern, `gita` records that gap in the `coverage` table and reports it in query responses. A missing result is never disguised as proof of absence.
4. Hard token caps measured with `tiktoken`. Every response budget (`--budget`) is checked against exact token counts. When output does not fit, `gita` trims lower-priority sections in a deterministic order and reports what was omitted.
5. Code-first extraction. Source code files are parsed into functions, classes, methods, types, and namespaces. Configuration files (JSON, YAML, TOML) are parsed to bounded nesting depth so huge fixture files do not flood the index with tens of thousands of leaf keys. Lockfiles and minified bundles are excluded explicitly.
6. Honest evidence labels. Co-change and impact queries report conditional probabilities, lift, and supporting commit hashes mined from the entity event log. They never claim to be a static call graph or a proof of runtime safety.

## Explicit non-goals

Being clear about what `gita` does not do keeps the engine fast and predictable:

- `gita` does not perform type checking, whole-program dataflow analysis, or static call-graph resolution.
- `gita` does not prove semantic equivalence between two versions of a function. Whitespace and comment normalization strips cosmetic edits, but in indentation-sensitive languages or string-heavy code `gita` treats normalized equality as structural evidence, not a formal proof.
- `gita` does not replace `git add`, `git commit`, `git rebase`, `git merge`, or `git push`.
- `gita` does not run a background daemon or require external databases or cloud services.
