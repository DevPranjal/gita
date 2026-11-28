# Indexed history and entity lineage

`git log -L` tracks a line range through Git history, which breaks easily when a function moves to another file or when surrounding code shifts heavily. `gita`'s committed entity index tracks each function, class, method, or config section under a persistent content-addressed identifier (`eid1_...`) recorded at every commit.

## Building and updating the index

Run `gita index` inside any Git repository:

```bash
gita index
```

By default, `gita index` walks the first-parent history of `HEAD`, parses changed files in parallel across up to four CPU workers, runs the strict entity matcher on each commit step, and publishes a generation inside `.git/gita/index.sqlite`.

Useful flags for large or long-lived repositories:

```bash
# Index only history since a tag, commit, or branch
gita index --since v2.0.0

# Store a separate named scope (for example, a release branch)
gita index --scope release-2.4 --ref origin/release/2.4

# Use 8 parse workers and publish resumable checkpoints every 250 commits
gita index --workers 8 --checkpoint 250

# Rebuild from scratch when upgrading parser rules or schema
gita index --rebuild
```

If an initial build is interrupted midway (for example by `Ctrl+C` or a laptop sleep), re-running `gita index` resumes from the last published checkpoint instead of starting over.

## Keeping the index current with Git hooks

Install lightweight, non-destructive hooks so every commit, merge, or checkout updates the local index incrementally:

```bash
gita index --install-hook
```

`gita` appends a delimited block to `post-commit`, `post-merge`, and `post-checkout` without overwriting any hooks that you already have. Remove those blocks at any time with:

```bash
gita index --uninstall-hook
```

## Resolving an entity's identity

Look up the persistent entity identifier for a function or class:

```bash
gita id rollup_lines
gita id src/gita/context/rollup.py::rollup_lines
```

If more than one live entity shares that name, `gita` returns status `ambiguous` along with all matching candidates and their short `eid1_` prefixes. It does not pick one silently.

To inspect an entity that was deleted in an older commit, pass `--historical`:

```bash
gita id legacy_parser --historical
```

## Inspecting identity, state, and exact source in one call

`gita entity` combines identity resolution, current lifecycle state (`present`, `removed`, `absent`, or `unknown`), byte-exact location, and committed source code:

```bash
gita entity rollup_lines
gita entity eid1_a1b2c3d4
gita entity occ1_9f8e7d6c
```

Pass `--at <commit>` to inspect the entity as it existed at an older revision, or `--no-source` if you only need metadata and line spans.

## Tracing entity history across commits

View every commit that created, renamed, moved, edited, or removed an entity:

```bash
gita history rollup_lines --indexed
```

By default, `gita history` includes exact unified patches for each material event within the token budget and filters out commits where the entity did not change. Useful options:

```bash
# Summaries only, without code patches
gita history rollup_lines --indexed --brief

# Chronological order from creation to HEAD
gita history rollup_lines --indexed --order oldest

# Inspect all entity events across a commit range
gita history v0.9.0 HEAD --indexed --limit 50
```

When a rename or move is too large for the strict matcher to accept automatically, `gita` records a creation/removal boundary instead of fabricating continuity, and attaches any high-similarity leads under `candidates` so a human or agent can inspect them directly.

## Verifying integrity and reclaiming space

Verify that the SQLite database passes schema checks, canonical payload hash checks, and relational invariants:

```bash
gita index --verify

# Also cross-check indexed blobs and spans against the Git object store
gita index --verify --source-check
```

When you rebuild a scope or accumulate old intermediate generations, reclaim unreferenced generations with garbage collection:

```bash
gita index --status
gita index --gc --generation <generation-id>
```

The currently published generation is protected and cannot be collected while active.
