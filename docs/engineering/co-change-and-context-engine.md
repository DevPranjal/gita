# Co-change, hotspots, and the context pack engine

Once the SQLite index records every material entity event across repository history, four higher-level analyses run as direct SQL queries instead of slow Git walks: historical co-change (`gita related`), missed-edit impact (`gita impact`), churn hotspots (`gita hotspots`), and the one-shot pre-edit briefing (`gita context`).

## Historical co-change (`src/gita/index/coupling.py`)

Given a resolved persistent entity `A` at revision sequence `T`, `related_entities()` asks which other entities `B` changed in the same commits as `A` across sequences `1..T` (sequence `0`, the initial anchor snapshot, is excluded because every entity present at the anchor shares sequence `0`).

### Bulk-commit filtering and ephemeral noise removal

Two kinds of commits corrupt naive co-change counts:

1. Mass-edit commits (running a formatter, updating copyright headers, or regenerating schemas) touch dozens or hundreds of unrelated entities at once. `related_entities()` skips any commit sequence whose count of distinct materially touched non-module entities exceeds `max_commit_entities` (default 50).
2. Ephemeral anonymous callbacks (such as inline JSX handlers named `<anonymous>` or single-expression arrow props) appear across unrelated components and are filtered by `_is_ephemeral_name()`.

### Confidence and lift

Let `N` be the number of non-bulk commits in `1..T` that contain at least one material entity change, `c(A)` be the count of non-bulk commits touching `A`, `c(B)` be the count touching `B`, and `c(A, B)` be the count touching both `A` and `B`. For each candidate `B`:

```text
confidence(A -> B) = P(B | A) = c(A, B) / c(A)
lift(A, B)         = P(B | A) / P(B) = (c(A, B) * N) / (c(A) * c(B))
```

Confidence answers "when `A` changes, how often does `B` also change?". Lift separates genuine coupling from global hubs (for example, a central `index.ts` or `CHANGELOG.md` that changes in half of all commits). Candidates are ranked by `(co_change_count, confidence, lift)` descending, with live entities at sequence `T` resolved to their current path, name, and line span through `effective_file_state` and `binding`.

Every returned pair includes `evidence_commits`, listing up to five recent commit hashes where `A` and `B` changed together, and splits coupled results into code/config entities and test entities (`category == "test"`).

## Leakage-free impact analysis (`impact_analysis`)

`impact_analysis()` in `src/gita/index/coupling.py` takes a set of changed entities `S` from either:

- the uncommitted working tree (projected read-only onto `HEAD` by `worktree_changed_entities()` in `src/gita/index/overlay.py`), or
- a committed range `base..head` (resolved from `effective_generation_event` between `base_seq` and `head_seq`).

For a committed range `base..head`, `impact_analysis()` sets `history_cutoff = base_seq`. It queries co-change counts strictly from sequences `1..base_seq` so commits inside `base..head` never leak into the historical prior. For each coupled entity `B` not in `S` that is still live at the target revision, it aggregates the strongest supporting trigger entity `A` in `S`, reports the combined confidence and commit evidence, and ranks missed entities so tests and high-confidence siblings appear at the top.

### Read-only working-tree overlay (`src/gita/index/overlay.py`)

Query commands never mutate `.git/gita/index.sqlite`. When `gita impact`, `gita context`, or `gita diff --indexed` inspects uncommitted work, `overlay.py` reads the list of dirty and untracked paths from `git status`, parses only those files in memory with tree-sitter, and matches their entities against the published `HEAD` frontier in SQLite. That gives working-tree awareness in tens of milliseconds while keeping the index read-only.

## Churn hotspots and structural oscillations (`src/gita/index/context_pack.py`)

`_collect_churn_stats()` scans `effective_generation_event` joined with `event`, `occurrence`, and `definition` in a single SQL query ordered by `ge.sequence ASC`. For each non-bulk commit in the selected window (`--since`), it tracks per entity:

- `material_commits`: count of non-bulk commits that materially modified the entity.
- `signature_changed`, `body_changed`, `renamed`, `moved`: counts broken down by transition flag.
- `revert_commits`: commits whose subject matches a Git revert header (`Revert "..."`).
- `oscillations`: structural flip-flops detected via content-addressed `version_id`.

Here is how oscillation detection works without relying on commit message conventions:

```python
# Simplified from src/gita/index/context_pack.py (_collect_churn_stats)
# Seed with the pre-window version so a return to the baseline AST counts too.
if src_version_id is not None and not rec["versions_seen"]:
    rec["versions_seen"].add(src_version_id)
    rec["last_version"] = src_version_id

if dst_version_id is not None:
    if dst_version_id in rec["versions_seen"] and dst_version_id != rec["last_version"]:
        rec["oscillations"] += 1
    rec["versions_seen"].add(dst_version_id)
    rec["last_version"] = dst_version_id
```

Because `version_id` (`ver1_...`) hashes normalized AST tokens instead of formatting or line numbers, if a developer makes an edit in commit 10, changes it again in commit 12, and puts back the commit-10 logic manually in commit 15 (even without running `git revert` and even with different whitespace), `dst_version_id` matches the earlier `ver1_` hash and increments `oscillations`.

Recency weighting applies exponential decay by commit age (30-day half-life when commit timestamps are available, or sequence-distance decay otherwise), combining commit count, recency, signature instability, and oscillations into a single `churn_score` that ranks unstable code above old one-time edits.

## One-shot context pack and 5-stage budget trimming

`entity_context()` in `src/gita/index/context_pack.py` assembles six pieces of evidence for one entity in a single call:

1. Resolved identity, locator, kind, language, span, and lifecycle state.
2. Verified committed source text read via `_read_verified_source()` (which checks the Git blob and byte span against the stored `source_digest`), capped at `max_source_lines` (default 160).
3. Live working-tree delta from `worktree_entity_delta()` (status plus unified patch if dirty).
4. Churn and oscillation profile computed from `_collect_churn_stats()`.
5. Recent material history (`_recent_material_history()`) with bounded unified patches and any unaccepted boundary similarity candidates.
6. Top coupled siblings and tests from `related_entities()`.

To guarantee that the JSON payload fits inside `--budget` (default 3,000 tokens, measured with `tiktoken`), `_fit_context_budget()` trims sections progressively across five ordered stages and records every cut in `pack["budget"]["trimmed"]`:

```text
Stage 1: Drop unified patches from the oldest history events first (mark patch_status = "omitted_budget")
Stage 2: Drop the working-tree unified patch while keeping worktree status and line counts
Stage 3: Shorten source content through line caps (80 -> 40 -> 20 lines), then omit source body if still over budget
Stage 4: Trim non-test coupled siblings down to 3 (preserving coupled tests), then trim history events down to 2
Stage 5: Under ultra-tight budgets (e.g., 650 tokens), drop coupling metadata and remaining secondary tails while preserving core identity and risk summary
```

Every stage checks exact token count and stops as soon as `estimated_tokens <= budget`. In live runs on real C# and Python entities, a full pre-edit briefing with source, history patches, churn stats, and coupled tests typically lands around 2,500 to 2,700 tokens without hitting Stage 3.
