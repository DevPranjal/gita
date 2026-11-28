# Storage, delta generations, and verification

The committed entity index lives in a single SQLite database at `.git/gita/index.sqlite`. This page explains how Schema v4 keeps database size and incremental update latency small without giving up immutable snapshots or cryptographic auditability.

## The storage problem with immutable snapshots

Each time you run `gita index` after new commits land, `gita` publishes a new `generation` pointing to the new tip commit while keeping older generations intact until garbage collected. Keeping generations immutable prevents a write from corrupting a concurrent read (such as an MCP query or a web explorer session) and lets paginated cursors stay pinned to one exact snapshot.

If every new generation copied all rows of `membership`, `file_state`, `frontier`, `generation_event`, and `coverage` from its predecessor, incremental indexing would scale with the total history of the repository (`O(commits * files)`) instead of with the size of the new commit (`O(delta)`). On a 441-commit repository with 311 files, full copying caused the database to grow past 900 MB and slowed incremental updates to 90 seconds per commit.

## Schema v4: delta generations, SQL views, and slim canonical storage

Schema v4 pairs append-only delta generations (backed by `generation_ancestor`, `file_state_close`, and seven `effective_*` SQL views in `src/gita/index/schema.py`) with slim column-only storage for content-addressed records.

Instead of duplicating serialized `canonical_payload` blobs alongside structured SQL columns, only `version` stores a compressed `canonical_payload` blob (for normalized AST token sequences). Every other content-addressed table (`commit_object`, `interpretation`, `context`, `parse_result`, `definition`, `occurrence`, `lineage`, `binding_set`, `lineage_link`, and `event`) stores only its structured columns. `_GenerationVerifier` reconstructs canonical bytes deterministically from those columns and verifies every stored BLAKE2b content ID against the recomputed digest.

### Ancestor closure (`generation_ancestor`)

When generation `G2` continues from predecessor `G1`, `store.begin_generation()` inserts rows into `generation_ancestor(generation_id, ancestor_id, depth)` recording `G2 -> G2 (depth 0)`, `G2 -> G1 (depth 1)`, and so on back to the root generation.

Every incremental generation writes *only* the new commits in `membership`, the newly changed `file_state` rows, the new `frontier` entries, and the new `generation_event` rows. Nothing from `G1` is duplicated.

### Closing predecessor file states (`file_state_close`)

When a file at path `P` changes in `G2` at sequence `s`, its predecessor `file_state` row (owned by `G1`) must remain untouched so readers pinned to `G1` still see the old state. Instead of mutating `G1`'s row in place, `G2` inserts one tiny tombstone row into `file_state_close(generation_id, file_state_id, to_seq)` recording that `G1`'s file state closed at sequence `s` inside `G2`.

### Unified reads via `effective_*` views

Read queries join through `generation_ancestor` using SQL views so callers see a complete, flat snapshot for any pinned generation `G`:

```sql
-- From src/gita/index/schema.py
CREATE VIEW effective_frontier(generation_id, path, file_state_id) AS
    SELECT ga.generation_id, f.path, f.file_state_id
    FROM generation_ancestor ga
    JOIN frontier f ON f.generation_id = ga.ancestor_id
    WHERE NOT EXISTS (
        SELECT 1 FROM file_state_close fc
        JOIN generation_ancestor ga2 ON ga2.ancestor_id = fc.generation_id
        WHERE ga2.generation_id = ga.generation_id
          AND fc.file_state_id = f.file_state_id
    );
```

The same pattern drives `effective_membership`, `effective_file_state`, `effective_generation_event`, `effective_generation_link`, `effective_departure`, and `effective_coverage`. Readers never need to know whether a generation was built in one shot or incrementally across 50 commits.

## Payload compression and deduplication

Normalized token payloads inside `version.canonical_payload` are highly repetitive across commits. `src/gita/index/model.py` wraps each version payload with a versioned framing header (`compress_payload()` / `decompress_payload()`) using `zstd` when available (Python 3.14) and `zlib` otherwise, storing raw bytes only when compression does not shrink the payload.

Because `version` rows are keyed by content hash (`ver1_...`) and are location-free, a function whose body did not change across 400 commits exists as a single compressed row in `version`.

## Measured storage across six public repositories

Across six public open-source repositories (Python, TypeScript, Rust, Go, and C#; 834 commits, 109,124 tracked symbols, and 151,672 recorded changes), Schema v4 stores all six indexes in 1,102.9 MB total (55.6 MB on `gita`, 93.3 MB on `cobra`, 102.2 MB on `httpx`, 151.9 MB on `ripgrep`, 229.9 MB on `zod`, and 470.0 MB on `Humanizer`), with 6 of 6 repositories passing full integrity verification with zero errors. See [Benchmarks](../benchmarks.md) for the complete table.

## Cryptographic and relational verification (`gita index --verify`)

An index that silently drifts out of sync with Git or drops a row would undermine every downstream answer. `_GenerationVerifier` in `src/gita/index/verify.py` runs four read-only audit checks on a pinned generation:

1. SQLite structural integrity (`PRAGMA integrity_check` and `PRAGMA foreign_key_check`).
2. Canonical payload and digest verification: recomputes the BLAKE2b content ID of persisted `commit_object`, `interpretation`, `context`, `parse_result`, `version`, `definition`, `occurrence`, `lineage`, `binding_set`, `lineage_link`, and `event` rows and checks that every stored ID matches its decoded canonical payload.
3. Relational invariants: verifies contiguous commit sequences `0..N-1`, exact 1-to-1 bijection of accepted `lineage_link` endpoints per commit step, non-overlapping `file_state` intervals per path, exact match between `effective_frontier` and open `file_state` rows at tip, and consistency between `departure` rows and closed lineages.
4. Optional Git source check (`--source-check`): re-reads referenced commit objects and file blobs from the Git object store and confirms that stored byte spans and `source_digest` values match the real Git blobs.

### Optimizing relational invariant verification

Checking intervals and bindings row by row in Python took more than 20 seconds on large generations. `_GenerationVerifier` executes relational invariants directly inside SQLite using set-based `LEFT JOIN`, window queries, and `EXISTS` checks over the indexed columns (`file_state_path`, `file_state_close_state`, `binding_eid`, `generation_event_event`), bringing full verification down to roughly 0.45 seconds.

## Garbage collection (`gita index --gc`)

When you rebuild a scope or want to remove an old unreferenced generation, `gita index --gc --generation <id>` checks that the generation is neither currently published nor an ancestor required by a published delta generation. If safe to delete, `store.gc_generation()` removes the generation's delta rows and sweeps unreachable evidence objects (`parse_result`, `binding_set`, `occurrence`, `event`, `version`) inside a single transaction using the `generation_evidence` recursive view in `src/gita/index/schema.py`.
