# Indexing and matching

To give a function a stable identity across commits, `gita` walks repository history, extracts entities with Tree-sitter, and matches vanished entities against newly appearing ones using a strict three-stage cascade.

## The incremental build loop

`build()` in `src/gita/index/builder.py` walks first-parent commits from oldest to newest and writes batches into SQLite so an interrupted build can resume cleanly:

```python
for commit in commits_to_index:
    diff_entries = git_diff_tree(commit.parent, commit.sha)
    changed_files = parse_changed_files(diff_entries)
    step = match_commit_entities(previous_frontier, changed_files)
    stage_delta(commit, step)
    if pending_commits >= checkpoint_size:
        publish_generation()
```

Two details keep incremental updates fast:

- **Lazy hydration:** When a commit touches 2 files out of 300, `gita` loads only those 2 files from the previous generation instead of deserializing every entity in the repository.
- **Deterministic merge attribution:** For merge commits, `gita` compares the first parent against the merge result and attributes changes introduced from side parents without losing first-parent linearity.

## The three-stage matching cascade

When a file changes between commit `P` and commit `C`, entities with the same `(path, canonical_name, kind)` stay linked automatically. Anything left unmatched falls into two pools: `vanished` (present in `P`, gone in `C`) and `appeared` (absent in `P`, new in `C`).

`gita` matches `vanished` against `appeared` in three ordered stages (`src/gita/index/builder.py` and `src/gita/index/matching.py`):

```{mermaid}
flowchart LR
    Pool["Unmatched vanished & appeared"] --> S1["Stage 1: Exact body hash"]
    S1 -- "Unique 1-to-1 hash match" --> Linked["Auto-linked<br/>renamed / moved"]
    S1 -- "Still unmatched" --> S2["Stage 2: 3-shingle Jaccard >= 0.62<br/>margin >= 0.05"]
    S2 -- "Clear best match" --> Cand["Recorded as candidate lead<br/>or strict transition"]
    S2 -- "No clear winner" --> S3["Stage 3: Separate<br/>deleted + added"]
```

### Stage 1: Exact body hash

Every extracted entity stores a canonical SHA-256 hash of its normalized body (`body_hash`). If one vanished entity and one appeared entity share the exact same `body_hash` (and compatible kind), `gita` links them immediately in `O(1)` hash-bucket lookups. Renaming a function or moving it to another file without rewriting its body always resolves here.

### Stage 2: 3-shingle Jaccard similarity

If the body was also edited during a rename or move, `gita` splits each normalized body into overlapping 3-token shingles and scores pairs with Jaccard similarity:

```text
jaccard(A, B) = |shingles(A) ∩ shingles(B)| / |shingles(A) ∪ shingles(B)|
```

A pair is accepted only when two thresholds hold at once (`src/gita/index/matching.py`):

- Similarity is at least `0.62`.
- The best candidate beats the runner-up by at least `0.05` (the ambiguity margin).

When two candidates are close in score (for example, two nearly identical overloaded handlers), `gita` does not flip a coin. It leaves the lineage separate and records candidate leads so a developer or agent can inspect them explicitly.

### Stage 3: Transition classification

`classify_transition()` assigns the final event verb based on what changed between the matched old and new states:

| Path changed? | Name changed? | Body changed? | Event type |
| --- | --- | --- | --- |
| No | No | Yes | `modified` |
| No | Yes | Any | `renamed` |
| Yes | No | Any | `moved` |
| Yes | Yes | Any | `moved_and_renamed` |

If an entity cannot be matched cleanly, `gita` records a `deleted` event on the old entity and an `added` event on the new one.
