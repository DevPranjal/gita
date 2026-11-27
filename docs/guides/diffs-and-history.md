# Diffs and entity history

`gita` splits its work into two parts: on-demand structural diffs (no setup required) and indexed entity history (tracked across renames and file moves in SQLite).

## Structural diffs

Run `gita diff` the same way you run `git diff`:

```bash
# Uncommitted working-tree edits
gita diff

# Last commit
gita diff HEAD~1 HEAD

# Branch diff (uses Git merge-base with ...)
gita diff main...HEAD
```

What `gita diff` changes compared to raw `git diff`:

- Lists named entities (`path::Class::method`) with change types (`added`, `modified`, `deleted`, `renamed`, `moved`).
- Strips formatting-only hunks, whitespace churn, and reordered imports, and prints how much noise was filtered out.
- Collapses bulk test churn and nested child methods into single summary lines (`(+4 nested)`) so you see the shape of a change first.

### Useful flags

```bash
gita diff main HEAD --interface-only   # only signature or export changes
gita diff main HEAD --filter parser    # narrow by entity name or file path
gita diff main HEAD --budget 1200      # cap output at ~1,200 tokens
gita diff main HEAD --patch            # plain unified diff with noise removed
gita diff main HEAD --json             # structured JSON output
```

### Drill into one entity

When a summary line shows an entity you want to inspect, call `gita show` with a bare name or a full `path::Class::method` ID:

```bash
gita show rollup_lines
gita show src/gita/diff/render.py::rollup_lines main HEAD
```

If a parent class or file shows `(+4 nested)`, open its children with `gita expand`:

```bash
gita expand src/gita/index/builder.py::Builder
```

## Indexed entity history

`git log -L` follows a line range inside one file, so it breaks when a function is renamed or moved across files. `gita index` parses commits into a local SQLite database at `.git/gita/index.sqlite` and assigns each logical entity a stable ID (`oeid1_...`).

Build or refresh the index:

```bash
gita index
```

### Inspecting an entity

Look up an entity's stable ID, current location, or full timeline:

```bash
# Resolve a name to its stable entity ID
gita id rollup_lines

# Inspect current state and metadata
gita entity rollup_lines

# Walk through every commit that created, modified, renamed, or moved it
gita history rollup_lines
gita history rollup_lines --patches
```

When two entities share the same bare name (for example `process` in two modules), `gita` does not guess. It exits with an ambiguity message listing each candidate's path and stable `oeid1_...` ID so you can pick the exact one.

### Named scopes and linked worktrees

Linked Git worktrees share one `<git-common-dir>/gita/index.sqlite` database. Use `--scope <name>` when you want separate indexed histories for different branches or release lines inside the same repository:

```bash
gita index --scope release-v1 --ref release/v1
gita history parse_config --scope release-v1
```
