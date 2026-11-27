# Storage, verification, and context engine

This page covers how `gita` keeps the SQLite index compact, proves stored records match Git, and computes co-change, hotspots, and budgeted context packs.

## Schema v3 delta storage

Every indexing run publishes an immutable `generation`. Early versions copied the entire repository state (`membership`, `file_state`, `frontier`, `coverage`) into every new generation, so database size grew with `O(commits * files)`.

Schema v3 (`src/gita/index/schema.py`) stores only deltas per generation:

- Each generation points to its `parent_generation_id`.
- Unchanged files and entities stay in their ancestor generation; deleted entries get a lightweight tombstone (`file_state_close` or `frontier_close`).
- Compressed entity payloads are stored once by content hash (`zlib` + canonical JSON) instead of duplicating raw fields across tables.

SQL views reconstruct the active state at any generation using a recursive common table expression (`generation_ancestor`):

```sql
WITH RECURSIVE generation_ancestor(generation_id, ancestor_id, depth) AS (
    SELECT generation_id, generation_id, 0
    FROM generation
    UNION ALL
    SELECT ga.generation_id, g.parent_generation_id, ga.depth + 1
    FROM generation_ancestor ga
    JOIN generation g ON g.generation_id = ga.ancestor_id
    WHERE g.parent_generation_id IS NOT NULL
)
```

Because each incremental commit writes only changed files and new events, adding one commit adds kilobytes instead of copying the full repository state.

## Five-stage verification (`gita index --verify`)

`gita index --verify` (`src/gita/index/verify.py`) checks a database read-only across five checks:

1. **SQLite integrity:** `PRAGMA quick_check` and `PRAGMA foreign_key_check`.
2. **Schema and policy consistency:** Verifies Schema v3 tables and active indexing policy digest.
3. **Canonical content digests:** Re-hashes stored payloads to detect silent corruption.
4. **Relational invariants:** Ensures every active entity has a valid file state, lineage, and non-broken parent pointer.
5. **Source-slice check (`--source-check`):** Fetches the exact commit blob from Git and confirms that the indexed byte/line span matches the recorded entity text.

## Co-change scoring (`src/gita/index/coupling.py`)

Given a target entity `A` and any peer `B` touched in the same commit:

```text
confidence(A -> B) = co_changes(A, B) / changes(A)
lift(A, B)         = confidence(A -> B) / (changes(B) / total_commits)
```

Before counting co-changes, `gita` excludes:

- Merge commits (which bundle unrelated branches together).
- Bulk commits touching more than the configured entity cap (which are usually repo-wide reformats or automated migrations).

Every returned peer carries the exact list of `supporting_commits` that produced the score.

## Hotspot and oscillation detection (`src/gita/index/context_pack.py`)

`_collect_churn_stats()` scans an entity's commit timeline to compute total touches, distinct commits, and an oscillation flag:

- An entity is marked **oscillating** when it changes repeatedly inside short commit windows (such as three or more rapid back-and-forth touches) or reverts to a previously seen `body_hash`.
- `gita hotspots` ranks entities using touch count, recency, and oscillation weight.

## Five-stage token budget trimmer

`gita context` guarantees its output stays within `--budget` tokens (default `3,000`). `_fit_context_budget()` in `src/gita/index/context_pack.py` drops lower-priority detail in five ordered stages until the estimate fits:

1. Trim older commit diffs while keeping commit summaries.
2. Reduce the number of coupled peers (keeping highest-confidence peers first).
3. Drop remaining inline diffs while keeping commit metadata.
4. Truncate the tail of very large entity source bodies with a line-count marker.
5. Compact optional metadata fields as a last resort.

The response always records `budget.used_tokens`, `budget.max_tokens`, and `budget.trimmed_sections` so callers know whether anything was omitted.
