# Indexing loop and strict matching

This page walks through the core execution path of `gita index`: how commits are planned, how files are parsed in parallel, how `_Builder` skips loading unchanged files on every commit, and how the strict matching cascade links AST nodes across adjacent commits.

## Content-addressed identities

Every persisted object in the index has a deterministic content-addressed identifier computed by `content_id()` in `src/gita/index/model.py` using BLAKE2b over a tagged canonical byte encoding:

- `ver1_<hex>`: an `EntityVersion` (location-free normalized token representations for `own`, `signature`, `body`, and `subtree`, plus `source_digest`). Because it omits file path and byte offsets, moving an unchanged function to another file reuses the exact same `version` row.
- `par1_<hex>`: a `ParseResult` keyed by `(parse_fingerprint, blob_oid, path)`. If two commits have the same file blob at the same path, the builder skips tree-sitter parsing and loads cached definitions directly from SQLite.
- `occ1_<hex>`: an `EntityOccurrence` pinning one definition to a specific `(commit, path, blob, mode)`.
- `eid1_<hex>` (or `oeid1_<hex>` for observed boundary lineages): a persistent entity lineage rooted at the commit and occurrence where that lineage began inside an `IdentityContext`.

Because identities are derived from `(anchor, boundary, parse_fingerprint, match_fingerprint)`, rebuilding the same commit range under the same policy produces bit-for-bit identical entity IDs on any machine.

## The outer indexing loop

`build()` in `src/gita/index/builder.py` drives both fresh builds and incremental updates in three steps:

1. Plan the commit chain. If a published generation already exists for the scope and `--rebuild` is false, `build()` verifies that the `parse_fingerprint`, `match_fingerprint`, and limits match. If `tip` already equals the published tip, it returns immediately. Otherwise `_walk_suffix_plan()` walks first-parent commits backward from `tip` until it reaches the published tip.
2. Split into resumable checkpoints. By default (`checkpoint_every = 100`), pending commits are sliced into 100-commit chunks. Each chunk runs inside its own SQLite transaction and publishes an intermediate generation. If a long build is interrupted at commit 340 of 500, re-running `gita index` resumes from commit 300.
3. Batch commits inside each chunk. Inside each chunk transaction, `build()` feeds commits to `_Builder.advance_batch()` in batches of 64 commits:

```python
# Simplified from src/gita/index/builder.py (build)
for chunk_index, chunk in enumerate(chunks):
    chunk_tip = chunk[-1][0]
    with store.transaction(), _spool(store, limits) as spool:
        for oid, committed in chunk:
            store.put_commit(oid, committed.tree, committed.parents, committed.message)
        generation = store.begin_generation(
            scope, context, chunk_tip, predecessor=current_predecessor,
        )
        builder = _Builder(repository, spool, None, generation, context, ...)
        batch = []
        for offset, (oid, _) in enumerate(chunk):
            batch.append((current_prefix + offset, oid))
            if len(batch) >= 64:
                builder.advance_batch(batch)
                batch.clear()
        if batch:
            builder.advance_batch(batch)
        store.publish_generation(scope, generation, expected_published=expected_published)
```

Batching 64 commits lets `_Builder.advance_batch()` prefetch changed file lists from Git in one pipelined pass (`git diff-tree`) and dispatch uncached blobs across the parallel tree-sitter worker pool (`workers`, default up to 4 CPUs) before stepping through the commits sequentially to run matching.

## Lazy frontier hydration

A repository with 300 files can have 5,000 live entities in its tip snapshot, even though a typical commit edits only 2 or 3 files. Loading all 5,000 rows into temporary SQLite matching tables on every commit was one of the largest early bottlenecks.

`_Builder` uses lazy frontier hydration (`_frontier_lazy = True`) when continuing from a predecessor generation:

1. At the start of a generation, `_Builder` copies only the file-level frontier table (`f2_files_before`, one row per file path) instead of expanding every entity in the repository.
2. When `_apply_change(path, after)` sees that a commit touched `path`, it hydrates `f2_before` rows for *that single path* via `_hydrate_frontier_rows()`.
3. Unchanged paths stay unhydrated unless a cross-file exact match later needs to check whether another file in the repository holds a duplicate copy of the same tokens.

On a 441-commit repository with 311 files, lazy hydration reduced incremental single-commit updates from several seconds to 0.23 seconds.

Fresh anchors also use a file-level frontier. The store batches their occurrences,
seeds, bindings, and observation events without hydrating matching representations.
Before a copy guard or exact-match pass reads a language's population, the builder
hydrates that language's unchanged files and invalidates cached population counts.
Structural grouping scans the changed-file index rather than the full frontier.

Subsequent seed, birth, and departure batches retain the scalar writers' commit,
parse-interpretation, boundary, and active-binding checks. Endpoint validation uses
bounded SQL batches, and failed batches roll back their inserts. Departure checks
start from the lineage binding index so unrelated file states do not dominate the
query. Publication's terminal-departure check uses the same binding-first order,
avoiding a scan of unrelated file intervals for each departed lineage. Reaching
the candidate-pair limit records coverage once and ends candidate enumeration.

The AACR evaluation runner supports `--prepare-only` to test repository
preparation without model calls. `--index-timeout-sec` sets its cold-index
deadline (900 seconds by default); each preparation records the deadline, index
time, and any failure in `preparations.jsonl`. A preparation failure stops the
runner with a nonzero exit code. Cold-index time is separate from review latency
and must be included when reporting first-use or end-to-end costs.

## The strict matching cascade

For every commit step after the anchor, `_Step` compares entities in `f2_before` (the parent commit) against `f2_after` (the current commit) inside a temporary SQLite spool database. Matching runs in ordered passes from strongest evidence to weakest, and every accepted match must satisfy a 1-to-1 bijection check (`_accept_graph()`):

```mermaid
flowchart TD
    A[Unchanged file blob at same path] -->|Carry binding_set_id unchanged| Done[Accepted continuity]
    B[Changed or moved files] --> P1[Pass 1: Structural locator<br/>same path, parent EID, kind, name]
    P1 -->|Unique 1-to-1 + copy guard passes| Done
    P1 -->|Unmatched| P2[Pass 2: Exact module blob<br/>identical file moved to new path]
    P2 -->|Unique 1-to-1 + old path gone| Done
    P2 -->|Unmatched| P3[Pass 3: Exact container subtree<br/>class/struct moved or renamed intact]
    P3 -->|Unique 1-to-1 + >= 3 tokens| Done
    P3 -->|Unmatched| P4[Pass 4: Exact leaf own/body tokens<br/>function moved or renamed intact]
    P4 -->|Unique 1-to-1 + >= 3 tokens| Done
    P4 -->|Still unmatched| P5[Pass 5: Candidate lead recording<br/>Jaccard 3-shingles >= 3/5]
    P5 --> Boundary[Record new lineage + departure<br/>Attach unaccepted candidate link]
```

### Pass 1: Structural locator and copy guard

In `_Step._structural()`, entities that remain at the same `(path, parent_eid, kind, terminal_name)` match first. If two siblings share the same name (for example, overloaded C# methods), `_exact_sibling()` disambiguates them only when their normalized representations match uniquely; otherwise both are marked `ambiguous`.

Even when a locator matches 1-to-1, `_copy_guard()` checks whether the same normalized code also appeared in a second newly added entity in the same commit (a copy-paste or swap). If so, `_Step._structural()` does not pick a winner; it records an `ambiguous` decision with reason `copy_or_swap`.

### Passes 2 to 4: Exact cross-file moves and renames

Unmatched entities move through exact representation passes:

- `_modules()` matches whole-file synthetic roots when a file moves with identical blob bytes and the old path no longer exists.
- `_exact("subtree", container=1)` matches containers (classes, structs, namespaces) whose entire normalized subtree is identical and unique across the repository.
- `_exact("own", container=0)` and `_exact("body", container=0)` match leaf functions and methods whose normalized signature-plus-body or body tokens are identical, unique across both sides, and at least `MIN_BODY_TOKENS` (3 tokens) long so trivial stubs like `return None` never falsely link across unrelated files.

Every exact pass also checks `_gap(language)`. If another file of the same language failed to parse in that commit, the population is incomplete, so `_Step` blocks cross-file exact links in that language to prevent a false unique match against an unparsed duplicate.

### Pass 5: Similarity leads without fabricating continuity

What happens when a function is both renamed (or moved to a new file) *and* rewritten in the same commit? Exact passes cannot prove continuity, and heuristic thresholds often create silent false merges over long histories.

In `_Step._suggest()`, the builder computes 3-token shingles (`SHINGLE_WIDTH = 3`) over normalized `own` tokens and checks the Jaccard ratio:

```python
# From src/gita/index/builder.py (_Step._suggest)
max_old = old_count - matching.SHINGLE_WIDTH + 1
if max_old <= 0 or 5 * max_old < 3 * len(new_shingles):
    return False
old_shingles = self._shingles(before["version_id"], before["own_payload"])
if not old_shingles:
    return False
numerator = len(old_shingles & new_shingles)
denominator = len(old_shingles | new_shingles)
if denominator and 5 * numerator >= 3 * denominator:
    return self._refusal(
        before, after, "similarity", "candidate",
        "normalized_token_similarity", ..., (numerator, denominator), counted=True,
    )
```

Notice the integer cross-multiplication (`5 * numerator >= 3 * denominator` for the `3/5 = 0.6` threshold) and the upper-bound pre-filter (`5 * max_old < 3 * len(new_shingles)`), which skips hashing `old_shingles` whenever the old entity is too short to reach 0.6 Jaccard similarity.

When a pair clears 0.6 similarity, `_suggest()` does **not** merge the lineages. It records a `lineage_link` row with `status = 'candidate'` and `method = 'similarity'`. The old entity records a departure, the new entity starts a new lineage, and `gita history` / `gita context` display the candidate link explicitly at the boundary event so a reader sees the lead along with its exact similarity ratio.

## Transition classification

Once a link between `source` and `destination` is accepted, `classify_transition()` in `src/gita/index/matching.py` compares the two `EntityVersion` records and emits a sorted tuple of flags:

| Flag | Meaning |
| --- | --- |
| `renamed` | Terminal name changed (`source.names[-1] != destination.names[-1]`). |
| `moved` | File path or parent entity identity changed. |
| `mode_changed` | File mode changed between `100644` and `100755`. |
| `signature_changed` | Normalized `signature` tokens changed (parameters, return types, modifiers). |
| `body_changed` | Normalized `body` tokens changed. |
| `own_content_changed` | Normalized tokens outside signature and body changed (for example, decorators or attributes). |
| `descendant_changed` | A container's `subtree` changed while its own header tokens stayed identical. |
| `cosmetic` | All normalized token streams stayed identical, while raw `source_digest` bytes changed (whitespace or comments). |

An event is marked `material = 1` when it carries any structural flag (added, removed, renamed, moved, signature, body, or own content change). Pure `cosmetic` edits and unchanged carry-overs are never treated as material edits in churn, co-change, or history patches.

## Merge commits and side-parent attribution

`gita index` walks the first-parent commit chain so sequence numbers (`0, 1, 2, ...`) form a clean linear timeline. On a merge commit with multiple parents, comparing only against the first parent makes all feature-branch changes appear at the merge commit.

When an entity is created or modified on a merge commit, `_resolve_side_parents()` inspects the merge's side parent(s) to record origin attribution metadata when a feature branch introduced the edit, while keeping the primary generation timeline linear and deterministic.
