---
title: "gita Future: Product Roadmap & Work Items"
description: "Product target state, external surfaces, backend architecture, user/agent journeys, and self-contained work items for evolving indexed gita."
---

# gita Future: From Audited Ledger to Everyday Agent Context Product

## 1. Guiding Product Thesis

`gita` already proved a foundational systems truth in [answer.py](../src/gita/context/answer.py):

> One agent turn costs ~126,000 tokens of re-sent conversation context, while a
> complete `gita` response costs ~1,500 tokens (~100× cheaper than an extra turn).

The structural engine (`diff`, `expand`, `show`) internalized this lesson and
became fast, scannable, and one-shot. The indexed engine (`index`, `id`,
`history --indexed`, `state`, `source`, `entities`) built a rock-solid F0–F3
correctness ledger — **but still behaves like a multi-turn wire protocol**.

**Product North Star:** Make indexed `gita` feel like **Git's invisible entity
brain** — fast enough to forget it's running, honest enough to trust without
double-checking, and ergonomic enough to answer real developer and coding-agent
questions in **one call** instead of five. Research/system-paper results should
emerge naturally from measuring a genuinely effective product.

**Non-negotiable invariants to preserve across all work:**
- Git remains the single source of truth; `gita` never mutates Git objects, refs, or working-tree files.
- Zero LLM or embedding dependency inside `gita`; all evidence stays deterministic and inspectable.
- Epistemic honesty stays intact: never conflate proven lineage (`eid1_`) with boundary observations (`oeid1_`) or similarity candidates, and never silently hide gaps or truncation.

---

## 2. Where Indexed `gita` Is Today

Today's F0–F3 indexed engine ([model.py](../src/gita/index/model.py),
[schema.py](../src/gita/index/schema.py), [store.py](../src/gita/index/store.py),
[builder.py](../src/gita/index/builder.py), [query.py](../src/gita/index/query.py))
is a content-addressed, transactional SQLite ledger over committed first-parent
history.

| Dimension | Today | Practical Friction |
| --- | --- | --- |
| **Lifecycle** | 100% manual (`gita index`). Policy hashes raw `.py` bytes of `builder.py` / `matching.py` and native `tree-sitter` binaries. | Any code refactor or minor grammar update forces `--rebuild`; every cold CLI open re-hashes files on disk. |
| **Build Scale** | `_Builder._inventory()` copies *all* live repo entities into temp tables (`f2_before`/`f2_after`) with 10 indexes per side on *every commit*, inside one transaction. | `O(commits × total_repo_entities)` build cost; a single file parse timeout on commit 499 of 500 rolls back the entire build. |
| **Lineage Recall** | Ultra-strict exact matching. Rename+edit or move+edit in the same commit falls to `similarity` → `candidate` → new `oeid1_`. | Candidate and ambiguous links are stored in `lineage_link` / `generation_link`, **but never returned by `query.py`** — agents hit silent dead ends. |
| **Compare / Diff** | `diff A B --indexed` ([compare.py](../src/gita/index/compare.py)) replays intermediate range events rather than computing net endpoint differences. | Cannot serve as a semantically equivalent, faster backend for everyday `gita diff A B`. |
| **Working Tree** | Committed first-parent scope only; uncommitted edits are out of scope. | Two disconnected engines; agents must switch mental models between uncommitted review and committed history. |
| **Agent UX** | 9 MCP tools ([server.py](../src/gita/mcp/server.py)); heavy JSON envelopes; `gita_source` requires echoing an exact 11-key `occurrence` object; `tools.py` shells through CLI arg parsing. | Burns 3–5 turns and thousands of envelope tokens; LLMs mis-copy large occurrence objects; plain-text CLI prints raw 69-char EIDs and 40-char SHAs. |
| **Verification** | `gita index --verify` returns `verification_unavailable`. | F4 verification contract remains unimplemented. |

---

## 3. Product Target State

1. **Zero-ceremony freshness** — Opt-in Git hooks keep the index warm incrementally after commits/merges; reads report staleness clearly without silently mutating storage.
2. **One-shot, low-ceremony answers** — Asking about an entity resolves names, returns history + patches + labeled candidate leads when lineage broke, and exposes short stable IDs (`occ1_<prefix>`, `eid1_<prefix>`) in one call.
3. **Honest *and* actionable lineage** — Keep strict accepted identity (`eid1_`) while surfacing stored `candidate` / `ambiguous` links as explicitly labeled unaccepted leads so rename+edit never looks like an unexplained deletion + birth.
4. **Scales with change size, not repo size** — Per-commit ingestion processes *changed files* and targeted lookups instead of copying the full repo population every commit; policy compatibility uses explicit semantic versions instead of raw file hashes.
5. **One unified mental model** — Indexed committed state + live working-tree overlay power both `diff` (true net endpoint comparison) and `history` (chronological evolution) through one consistent entity vocabulary.

---

## 4. External Interaction Surfaces

```mermaid
flowchart TB
    subgraph Surfaces["External Interaction Surfaces"]
        MCP["1. Agent MCP Server\n5–6 intent-shaped tools\n(gita serve)"]
        CLI["2. Developer CLI\nGit-native flags & scannable text\n(gita diff / history / entity / index)"]
        SDK["3. Python SDK\nDirect typed API\n(gita.open(repo))"]
        HOOK["4. Git Hooks\nOpt-in background catch-up\n(post-commit / post-merge)"]
        WEB["5. Local Web Explorer\nVisual timeline, diffs & candidates\n(python -m gita.web)"]
    end

    subgraph Core["Unified Product Engine"]
        Q["Unified Query & Worktree Overlay"]
        I["Delta Incremental Ingestor"]
        S["Immutable SQLite Store + F4 Verifier"]
    end

    MCP --> Q
    CLI --> Q
    SDK --> Q
    WEB --> Q
    HOOK --> I
    CLI --> I
    MCP --> I
    I --> S
    Q --> S
```

### 4.1 Agent MCP Surface (`gita serve`)
Consolidate ceremony into sharp, one-shot tools while preserving backward compatibility during migration:

| Tool | Role | Key Ergonomic Upgrade |
| --- | --- | --- |
| `gita_diff` | Net structural diff between two endpoints or `HEAD` vs. working tree | Uses warm index for committed endpoints + live worktree overlay for dirty files; true net endpoint diff (with optional revert-churn note). |
| `gita_history` | Entity evolution or chronological commit-range events | Accepts bare name, locator, or EID directly (no mandatory `gita_id` pre-call); includes budgeted patches **plus labeled `candidates` when lineage breaks**. |
| `gita_entity` | Unified identity + state + exact source lookup (replaces multi-turn `id → state → source`) | Accepts name, locator, `eid1_`/`oeid1_` prefix, or short `occ1_` prefix + optional `at`; returns identity, lifecycle state, location, and exact verified source in one call. |
| `gita_entities` | File entity outline at any revision | Paginated entity list with short IDs, spans, and kinds. |
| `gita_show` / `gita_expand` | Targeted drill-down only when `gita_diff` was truncated | Kept lean and directly navigable from `gita_diff` IDs. |
| `gita_index` | Explicit status, build/update, verify, gc | Only mutating tool; never triggered silently on read. |

### 4.2 Developer CLI (`gita`)
- Consistent, human-scannable default text output across both `diff` and indexed commands (short 8-char commit/EID/occurrence prefixes, file paths, clear flags, compact patch blocks).
- `--json` defaults to a **compact agent envelope**; `--verbose` / `--provenance` emits full cryptographic provenance (`policy` digests, `boundary`, `path_bytes_b64`, full raw link evidence).
- `gita index --install-hook` / `--uninstall-hook` for opt-in automatic incremental updates.
- `gita entity <token> [--at <rev>] [--source]` for fast CLI inspection matching `gita_entity`.

### 4.3 Python Library / SDK
- Direct typed entry point (`gita.open(repo)`) consumed directly by MCP [tools.py](../src/gita/mcp/tools.py), the web viewer, and evaluation harnesses — eliminating the current CLI arg-parsing + `StringIO` round-trip in MCP.

### 4.4 Git Hooks (Opt-In Freshness)
- Lightweight `post-commit`, `post-merge`, and `post-checkout` hook shim that runs `gita index --scope default` asynchronously (or bounded-time) without ever blocking or failing a Git command.

### 4.5 Local Web Explorer ([src/gita/web/](../src/gita/web))
- Interactive visual showcase for entity timelines, rename/move/revert history, **candidate-link inspection**, net diff vs. event timeline toggle, and index coverage/gap diagnostics.

---

## 5. Target Backend Architecture

```mermaid
flowchart LR
    Git[".git objects\n(committed blobs/trees)"] --> Ingest["Delta Ingestor\n• parse changed blobs only\n• targeted hash/copy-guard queries\n• checkpointed commits"]
    WT["Working Tree\n(dirty & untracked files)"] --> Overlay["Worktree Overlay\n• parse dirty files on demand\n• diff against indexed HEAD"]
    Ingest --> Store["SQLite Store (WAL)\n• content-addressed F0–F2 tables\n• semantic policy versions\n• occurrence & candidate indexes"]
    Store --> Verify["F4 Standalone Verifier\n• relational & hash invariants\n• optional Git blob source check"]
    Store --> Query["Unified Query Engine\n• net endpoint compare\n• history + candidate leads\n• short ID / occ1_ resolution"]
    Overlay --> Query
    Query --> Compose["Budgeted Answer Composer\n• compact agent envelopes\n• owned hunks & patches\n• explicit omissions & coverage"]
```

Key architectural shifts in the backend:
1. **Delta-based commit ingestion**: Maintain incremental population lookup tables across commits instead of rebuilding `f2_before`/`f2_after` for the entire repository on every commit.
2. **Semantic policy versioning**: Replace raw `.py`/`.pyd`/`.so` byte hashing with explicit versioned policy identifiers (e.g., per-language parser versions + `match-policy: strict-v1`) so non-semantic code edits don't invalidate stores and cold reads don't hash native binaries.
3. **Fault-isolated build progression**: Bound blast radius of a pathological file (timeout/parse crash records an explicit coverage gap instead of rolling back hundreds of valid commits) and allow checkpointed progress on large initial builds.
4. **Candidate-aware, net-diff-capable queries**: Expose stored `lineage_link` candidates/ambiguities and compute true net endpoint state comparisons directly from `file_state` + `binding`.
5. **Worktree overlay**: Combine committed indexed `HEAD` state with on-demand parsing of only dirty/untracked working-tree files.

---

## 6. Target User & Agent Journeys

### Journey A — Coding Agent Investigating a Bug or Regression (1–2 Turns)
1. Agent asks: `gita_history(entity="calculate_order_total")`
2. `gita` opens the warm index, resolves the name, and returns:
   - Persistent `eid` (`eid1_...`), commit timeline, event flags (`renamed`, `moved`, `body_changed`), and inline unified patches within budget.
   - If lineage broke at a rename+edit commit, an explicit `candidates` section shows `possible_predecessor: calculate_total (candidate, 84% overlap, commit a1b2c3d4, occ1_9f8e7d6c)`.
3. If the agent needs the complete historical function body from that commit, it calls `gita_entity(occurrence="occ1_9f8e7d6c", include_source=True)` and receives exact verified bytes.
- **Outcome:** 1–2 calls total, zero raw `git log -L` scraping, zero guessing, full evidence trail.

### Journey B — Coding Agent Reviewing a Branch or PR (Zero Raw-Diff Fallback)
1. Agent calls `gita_diff(base="main", head="HEAD", intent="...")` (or `head=None` for uncommitted edits).
2. `gita` computes a **true net endpoint diff** using indexed persistent identity (plus worktree overlay if uncommitted), returning entity-owned hunks, interface-change highlights, and a concise note if an entity underwent intermediate reverted churn.
3. Complete changed hunks fit cleanly in budget; only oversized diffs require a targeted `gita_show` / `gita_expand` using short copy-safe IDs.
- **Outcome:** Eliminates the 115/135 raw-diff fallback pattern observed in early evals.

### Journey C — Developer Onboarding a Repo (30 Seconds, Then Invisible)
1. Developer runs `gita index` (or `gita index --since HEAD~200` on a large monorepo) — delta ingestion finishes fast with live progress reporting.
2. Developer optionally enables `gita index --install-hook` so subsequent commits update the index incrementally in milliseconds.
3. Both CLI commands and MCP sessions (`gita serve`) automatically read the warm generation; `gita index --verify` validates store health on demand.

---

## 7. Prioritized Work Items (11/11 Complete)

All 11 work items across Phases 1–4 are implemented and verified. Each work item below was scoped to be picked up independently (respecting listed dependencies) and verified with concrete, measurable acceptance criteria.

```mermaid
flowchart LR
    WI01["WI-01\nDelta Ingestion"] --> WI03["WI-03\nBuild Checkpoints\n& Fault Isolation"]
    WI02["WI-02\nSemantic Policy\nVersioning"] --> WI01
    WI02 --> WI09["WI-09\nF4 Verifier"]
    WI04["WI-04\nSurface Candidate\nLineage Links"] --> WI07["WI-07\nCompact UX &\nUnified MCP/SDK"]
    WI05["WI-05\nTrue Net Endpoint\nDiff"] --> WI06["WI-06\nLive Worktree\nOverlay"]
    WI05 --> WI07
    WI06 --> WI08["WI-08\nEliminate Raw-Diff\nFallback"]
    WI07 --> WI08
    WI01 --> WI10["WI-10\nAuto-Freshness\n& Git Hooks"]
    WI04 --> WI11["WI-11\nMerge-Parent\nAwareness"]
```

---

### Phase 1 — Backend Speed, Stability & Durability

#### `WI-01` — Delta-Only Per-Commit Ingestion & Matching ✅ Done
- **Phase:** 1 (Core Backend) | **Status:** Completed | **Depends on:** `WI-02`
- **Problem:** In [builder.py](../src/gita/index/builder.py), `_Builder._inventory()` copies *every live file and every live entity in the entire repository* into `f2_before` and `f2_after` and populates 10 SQLite indexes per side on *every single commit*, even when a commit modifies only 1 file. Build complexity is `O(commits × total_repo_entities)`.
- **Goal & Design:**
  - Use `git diff-tree` (or tree delta comparison against the frontier) to identify only added, modified, removed, or mode-changed paths per commit.
  - Keep a persistent-within-build temp index of the live population (maintained incrementally by deleting only removed/changed files' old entities and inserting only changed/added files' new entities) rather than rebuilding the whole repo population every commit.
  - Preserve **exact** matching semantics: global uniqueness counts (`_count`), copy/swap guards (`_copy_guard`), and exact-relocation lookups still consult the full live population via indexed lookups, without full-table rebuilds.
- **Files:** [src/gita/index/builder.py](../src/gita/index/builder.py), [src/gita/vcs/git.py](../src/gita/vcs/git.py), tests in [tests/](../tests).
- **Acceptance Criteria:**
  - All existing F0–F3 lineage/matching tests pass with **bit-identical** published generations (same EIDs, events, links, coverage) on the test suite and demo repo.
  - Measurable benchmark: indexing 100 single-file commits on a 500-file synthetic repo is at least **5×–10× faster** than baseline, with per-commit time roughly constant as total repo size grows.
- **Guardrails:** Do not weaken copy/swap guards, global uniqueness checks, or determinism.

---

#### `WI-02` — Semantic Policy Versioning (Replace Raw File-Byte Hashing) ✅ Done
- **Phase:** 1 (Core Backend) | **Status:** Completed | **Depends on:** None
- **Problem:** [match_manifest](../src/gita/index/matching.py) hashes the raw bytes of `builder.py` and `matching.py`, and [parse_fingerprint](../src/gita/index/evidence.py) hashes `evidence.py`, `extractor.py`, `languages.py`, the AST of `model.py`, and all `.py`/`.pyd`/`.so` files in `tree-sitter` / `tree-sitter-language-pack` on every cold `open_index()`. Any harmless comment/refactor invalidates every existing index, and every CLI read pays a filesystem hashing tax.
- **Goal & Design:**
  - Replace raw source-file digests in `parse_fingerprint` and `match_fingerprint` with explicit semantic version identifiers:
    - Parser policy: adapter version + sorted per-language grammar/rule versions + explicit `EvidenceLimits` + grammar package version string (not hashing every `.pyd`/`.so` on open).
    - Matcher policy: explicit `MATCH_POLICY_VERSION` (e.g., `"strict-v1"`) + rule contract parameters (`MIN_BODY_TOKENS`, `SHINGLE_WIDTH`, `SIMILARITY_THRESHOLD`, limits).
  - Keep strict refusal (`parse_mismatch` / `match_mismatch`) whenever semantic versions or limits actually change, while allowing bugfixes/refactors/perf improvements to preserve existing indexes.
  - Document the version-bump rule clearly in [docs/FOUNDATION.md](./FOUNDATION.md).
- **Files:** [src/gita/index/evidence.py](../src/gita/index/evidence.py), [src/gita/index/matching.py](../src/gita/index/matching.py), [src/gita/index/builder.py](../src/gita/index/builder.py), [src/gita/index/query.py](../src/gita/index/query.py), [docs/FOUNDATION.md](./FOUNDATION.md).
- **Acceptance Criteria:**
  - Adding a comment or refactoring an internal helper in `builder.py` no longer triggers `match_mismatch` on an existing index.
  - Bumping a semantic version constant *does* trigger `parse_mismatch`/`match_mismatch` and refuses silent mixing.
  - Cold `open_index()` latency drops measurably (target `< 15 ms` on a warm local SQLite DB).

---

#### `WI-03` — Fault-Isolated & Checkpointed Builds for Real Repositories ✅ Done
- **Phase:** 1 (Core Backend) | **Status:** Completed | **Depends on:** `WI-01`
- **Problem:** A single pathological/generated file hitting the 5-second parse timeout in [worker.py](../src/gita/index/worker.py) aborts and rolls back an entire multi-hundred-commit build transaction in [builder.py](../src/gita/index/builder.py). Additionally, long initial builds provide no progress feedback and lose all work if interrupted.
- **Deliverables:**
  - **Per-file parse timeout isolation (default)** ([src/gita/index/builder.py](../src/gita/index/builder.py), [src/gita/index/model.py](../src/gita/index/model.py)): By default (`strict_parse=False`), a file hitting `parse_timeout` is recorded as an explicit `parse_timeout` coverage gap (`status='unknown'`, counted in `GAP_SQL`, never cached as an empty parse), allowing the rest of the commit and repository build to complete cleanly. Passing `--strict-parse` (`strict_parse=True`) restores fail-closed rollback behavior on timeout.
  - **Checkpointed publication & clean resume** ([src/gita/index/builder.py](../src/gita/index/builder.py), [src/gita/api.py](../src/gita/api.py), [src/gita/cli/__init__.py](../src/gita/cli/__init__.py)): Added `checkpoint_every` (default `100` commits, configurable via `--checkpoint N`, `0` disables) so large initial builds publish resumable intermediate generations; interrupting mid-build preserves prior checkpoints and re-running `gita index` resumes cleanly from the last published tip without re-parsing earlier commits.
  - **TTY progress reporting** ([src/gita/cli/indexed.py](../src/gita/cli/indexed.py)): Concise live progress reporting on `stderr` when attached to a TTY (commit count, parsed/cached files, elapsed time).
- **Files:** [src/gita/index/model.py](../src/gita/index/model.py), [src/gita/index/builder.py](../src/gita/index/builder.py), [src/gita/api.py](../src/gita/api.py), [src/gita/cli/__init__.py](../src/gita/cli/__init__.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [tests/test_index_resilience.py](../tests/test_index_resilience.py).
- **Acceptance Criteria:**
  - A commit containing a simulated timeout file completes the build, records `parse_timeout` in `coverage` (counted in `GAP_SQL`), never caches an empty parse, and leaves all other files indexed cleanly (`--strict-parse` still fails closed). ✅
  - Interrupting a multi-commit build after a checkpoint and re-running `gita index` resumes from the next commit without re-parsing prior checkpointed commits. ✅

---

### Phase 2 — Lineage Value & Unified Diff/Worktree Engine

#### `WI-04` — Surface Stored `candidate` & `ambiguous` Lineage Links in Queries ✅ Done
- **Phase:** 2 (Core Product Value) | **Status:** Completed | **Depends on:** None
- **Problem:** [builder.py](../src/gita/index/builder.py) already computes and persists `candidate`, `ambiguous`, and `rejected` records in `lineage_link` and `generation_link` (with exact shingle Jaccard ratios and reasons like `normalized_token_similarity`, `copy_or_swap`, `kind_changed`), **but [query.py](../src/gita/index/query.py) never exposes them**. When a real-world commit renames and edits a function simultaneously, `history()` stops cold at an `observed` birth or `removed` departure with no lead.
- **Goal & Design:**
  - Add an index on `lineage_link(destination, status)` and `lineage_link(source, status)` if needed for fast lookup.
  - Extend `IndexSession.history()` (and add a dedicated helper `session.candidates_for(occurrence_id)`) to attach non-accepted `candidate` / `ambiguous` links at boundary events (`observed` births → incoming predecessor candidates; `removed`/`unknown` departures → outgoing successor candidates).
  - Clearly label every surfaced link with `accepted: false`, `status` (`candidate` / `ambiguous`), `method`, `reason`, similarity ratio, and the related entity's `eid` + short `occurrence_id` + locator so an agent or user can follow the trail in one step.
  - Render candidate leads cleanly in CLI text output, JSON output, and the web demo.
- **Files:** [src/gita/index/schema.py](../src/gita/index/schema.py), [src/gita/index/query.py](../src/gita/index/query.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [src/gita/web/](../src/gita/web).
- **Acceptance Criteria:**
  - On a commit that renames `foo` → `bar` *and* edits its body (≥60% shingle similarity), `gita history bar --indexed` shows `observed` at that commit **and** lists `foo` as an unaccepted `candidate` predecessor with its `eid`, score, and commit.
  - `gita history foo --indexed` shows its departure **and** lists `bar` as an unaccepted `candidate` successor.
  - Accepted lineage invariants (`eid1_` vs `oeid1_`) remain strictly unchanged.

---

#### `WI-05` — True Net Endpoint Diff in Indexed Compare ✅ Done
- **Phase:** 2 (Core Product Value) | **Status:** Completed | **Depends on:** None
- **Problem:** [compare.py](../src/gita/index/compare.py) currently converts `session.events_in(base, head)` directly into a `ChangeSet`, which replays *all intermediate transitions* (including edits that were later reverted, or 5 sequential edits to the same function) instead of comparing endpoint `base` to endpoint `head`. Both [README.md](../README.md) and [TECHNICAL.md](./TECHNICAL.md) currently flag this as a known caveat.
- **Goal & Design:**
  - Implement true net endpoint comparison between `base` and `head` inside a pinned generation:
    - Query active bindings at `base_seq` and `head_seq` via `file_state` + `binding`.
    - Join by persistent `eid`:
      - Present in both `base` and `head`: compare `base` occurrence/definition/version directly against `head` occurrence/definition/version using `classify_transition` — omit if net-identical (or mark cosmetic if only formatting changed).
      - Present only at `head`: `ADDED` (or `OBSERVED`).
      - Present only at `base`: `REMOVED`.
    - Optionally attach lightweight churn metadata (e.g., `intermediate_events: 3`, `reverted: true`) when an entity changed and returned to its original state in `(base, head]`, so the index adds value over plain `git diff` without polluting net changes.
  - Keep `gita history base head --indexed` strictly for full chronological event replay.
- **Files:** [src/gita/index/compare.py](../src/gita/index/compare.py), [src/gita/index/query.py](../src/gita/index/query.py), [docs/TECHNICAL.md](./TECHNICAL.md), [README.md](../README.md).
- **Acceptance Criteria:**
  - On the demo repo's `shipping_cost` (edited then reverted between two tags): `gita diff v0.1.0 v0.3.0 --indexed` reports **no net change** (matching `gita diff v0.1.0 v0.3.0`), while `gita history v0.1.0 v0.3.0 --indexed` still shows both the edit and the revert.
  - On a function edited 4 times across 4 commits between `base` and `head`, `gita diff base head --indexed` produces **1 net `EntityChange`** with the exact `base → head` hunk, not 4 duplicate entries.

---

#### `WI-06` — Live Working-Tree Overlay on Top of Committed Index ✅ Done
- **Phase:** 2 (Core Product Value) | **Status:** Completed | **Depends on:** `WI-05`
- **Problem:** Developers and coding agents constantly inspect uncommitted edits (`gita diff` with `head=None`). Today, `--indexed` refuses working-tree comparisons completely, forcing two separate engines with different identity guarantees.
- **Goal & Design:**
  - Build a lightweight read-only overlay adapter: when `base` is in a published generation (e.g., `HEAD` or `main`) and `head` is the working tree:
    - Read `base`'s entity bindings directly from the pinned SQLite generation (zero re-parsing of `base`!).
    - Enumerate dirty/untracked files via Git status and parse **only those files** on demand with the same parser/representation rules.
    - Match dirty-file entities against `base` using the indexed matching contract, and produce a standard `ChangeSet` tagged with `working_tree: "overlay"`.
  - Never write working-tree parses into the committed SQLite store.
- **Files:** New `src/gita/index/overlay.py` (or extension of [src/gita/index/compare.py](../src/gita/index/compare.py)), [src/gita/revisions.py](../src/gita/revisions.py), [src/gita/cli/__init__.py](../src/gita/cli/__init__.py).
- **Acceptance Criteria:**
  - `gita diff --indexed` (uncommitted edits) works cleanly against a warm index at `HEAD`, parses only modified/untracked files, and leaves `index.sqlite` untouched (read-only).
  - Unchanged committed files incur zero tree-sitter parse calls.

---

### Phase 3 — Agent & Human Ergonomics (Cut Turn Waste & Token Ceremony)

#### `WI-07` — Compact Envelopes, Short Reference IDs & Unified `gita_entity` / SDK Layer ✅ Done
- **Phase:** 3 (External Interaction UX) | **Status:** Completed | **Depends on:** `WI-04`, `WI-05`
- **Problem:**
  1. `gita_source` currently requires passing back an exact 11-key `occurrence` JSON dict (`path_bytes_b64`, `definition_id`, nested `commit`/`blob`/`span`) — LLMs burn tokens copying it and fail on any mismatch.
  2. Default indexed JSON envelopes carry bulky cryptographic metadata (`policy` 64-char hex digests, `boundary`, `refs`, `path_bytes_b64` even for ASCII paths) before a single line of code.
  3. Default CLI plain text (`_text` in [indexed.py](../src/gita/cli/indexed.py)) dumps raw 69-char EIDs and 40-char SHAs on every line.
  4. [tools.py](../src/gita/mcp/tools.py) shells through CLI argument parsing + `StringIO` + `json.loads` instead of calling a clean Python API.
- **Goal & Design:**
  - **Direct occurrence/entity resolution**: Allow `session.source()` and MCP tools to resolve by short `occ1_<8+ hex>` prefix (validated uniquely within the pinned generation) OR `(eid_or_name, at)` — while still accepting full occurrence dicts for backward compatibility.
  - **Unified `gita_entity` MCP tool & `gita entity` CLI command**: Given a name, locator, EID prefix, or `occ1_` prefix (plus optional `at` and `include_source=True`), return identity + lifecycle state + location + exact source in **one call**.
  - **Tiered response envelopes**:
    - Default (compact): omit `path_bytes_b64` when `path` is valid UTF-8, collapse boilerplate provenance to `{scope, generation, tip}` (shortened or compact), keep `coverage.gaps` & `freshness` concise.
    - Verbose (`--verbose` / `include_provenance=True`): emit the complete cryptographic audit envelope (preserving 100% backward compatibility for verification/audit callers).
  - **Clean CLI text renderer**: Match the crisp visual hierarchy of `gita diff` (8-char SHAs, short EIDs, clean commit headers, candidate leads clearly indented).
  - **Direct Python SDK**: Extract a clean `gita.api` module used directly by both CLI and MCP [tools.py](../src/gita/mcp/tools.py), removing the `cli._parser` + `StringIO` indirection.
- **Files:** [src/gita/index/query.py](../src/gita/index/query.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [src/gita/mcp/tools.py](../src/gita/mcp/tools.py), [src/gita/mcp/server.py](../src/gita/mcp/server.py), new `src/gita/api.py`.
- **Acceptance Criteria:**
  - Fetching an entity's identity + state + exact historical source takes **1 MCP call** (`gita_entity`) instead of 3 (`gita_id → gita_state → gita_source`).
  - `gita_source(occurrence="occ1_<8-hex>")` works without echoing an 11-key dict.
  - Default compact JSON envelope overhead for a 5-event `gita_history` drops by **≥40% tokens** compared to current output, while `--verbose` preserves full provenance fields.
  - Zero CLI argument-parser round-trips remain inside [src/gita/mcp/tools.py](../src/gita/mcp/tools.py).

---

#### `WI-08` — Eliminate Raw-Diff Fallback & Truncation Friction in `gita_diff` ✅ Done
- **Phase:** 3 (External Interaction UX) | **Depends on:** `WI-05`, `WI-06`, `WI-07`
- **Problem:** In the 135-PR AACR holdout ([RESULTS.md](../evals/RESULTS.md)), **115/135** gita reviewers fell back to raw `git diff`, **90/135** received a truncated first answer, and models occasionally guessed entity IDs instead of copying them — neutralizing much of the 18.7% tool-output compression.
- **Root-Cause Audit (all 135 paired reviews in [HOLDOUT-TRACES.json](../evals/HOLDOUT-TRACES.json) & [EVIDENCE-HOLDOUT.json](../evals/EVIDENCE-HOLDOUT.json)):**
  - **53.2% false small-PR truncation (50/94 PRs < 6k raw tokens):** `DEFAULT_BUDGET` was hardcoded to `2500` tokens while `_compose` spent budget on verbose outlines before hunks, triggering truncation even on small PRs where compact complete hunks easily fit under both `6000` tokens and raw diff size.
  - **100% wrong-surface CLI hints in MCP:** `compose()` embedded CLI commands (`gita show`, `gita expand`, `gita diff --filter`) into MCP answers, and `next` pointers only listed top-ranked (already-shown) entities rather than the omitted ones.
  - **Tool friction & dead-end errors:** `gita_expand` failed on 75% (3/4) of calls because agents passed file paths; `gita_show` failed on `path::<module>`, status-prefixed/backticked IDs, line-span suffixes, and dotted names; `gita_diff(filter=...)` returned empty dead ends with no changed-file recovery hints; redundant double `gita_diff` calls occurred 45 times.
- **Deliverables:**
  - **Adaptive budget + compact-complete rescue** ([src/gita/context/answer.py](../src/gita/context/answer.py)): Raised `DEFAULT_BUDGET` to `6000` (still strictly capped by raw diff tokens via `capped_by_raw`), added `_try_compact_complete()` to pack all hunks cleanly when complete output fits under the cap, exposed `omitted` / `names_hidden` / `capped_by_raw` on `Answer`, and added `surface="mcp"|"cli"` so MCP answers never leak CLI commands.
  - **Forgiving query normalization & recovery hints** ([src/gita/context/resolve.py](../src/gita/context/resolve.py), [src/gita/context/navigate.py](../src/gita/context/navigate.py), [src/gita/context/patch.py](../src/gita/context/patch.py)): Added `normalize_entity_query()` (strips status prefixes, backticks, `L10-20` spans, `::<module>`/`::<file>` suffixes, and handles dotted `Class.method` variants), `expand_matches()` (supports file-path and normalized container expansion), `suggest_entities()` recovery hints, and bare file-path + working-tree (`head=None`) fallback in `entity_diff()`.
  - **MCP/API/CLI wiring & omitted-targeted `next` hints** ([src/gita/api.py](../src/gita/api.py), [src/gita/mcp/tools.py](../src/gita/mcp/tools.py), [src/gita/mcp/server.py](../src/gita/mcp/server.py), [src/gita/cli/__init__.py](../src/gita/cli/__init__.py)): Wired `surface="mcp"`, prioritized `omitted` entities in `next` suggestions, added `available_files` / `suggestions` on empty `filter`, enriched `gita_show`/`gita_expand` error payloads with `suggestions` and `changed_files`, and tightened `SERVER_INSTRUCTIONS` to discourage raw `git diff` fallback and redundant `gita_diff` calls.
- **Measured Results (60-commit repo benchmark, 48 non-merge commits, plus 6-case holdout replay):**
  - Small-commit (<6k raw tokens) truncation: **16.2% (6/37) → 2.7% (1/37)** (-83% relative reduction; the single remaining case is strictly raw-token-capped at 2,414 vs. 2,503 raw tokens).
  - Overall truncation: **33.3% (16/48) → 20.8% (10/48)** (6 commits rescued to complete first-call answers).
  - Total tokens across all 48 commits: **116,243 → 116,193 (-50 tokens)** with **0/48** over-raw-token violations, **0/48** MCP CLI-hint leaks, and **10/10** omitted-targeted `next` suggestions valid.
  - All 6 holdout failure shapes (`gita_expand` on file paths, `gita_show` on `::<module>` and status-prefixed/backticked/line-span IDs, empty-filter recovery, and miss suggestions) succeed cleanly with 23 new regression tests.
- **Files:** [src/gita/context/answer.py](../src/gita/context/answer.py), [src/gita/context/resolve.py](../src/gita/context/resolve.py), [src/gita/context/navigate.py](../src/gita/context/navigate.py), [src/gita/context/patch.py](../src/gita/context/patch.py), [src/gita/context/__init__.py](../src/gita/context/__init__.py), [src/gita/api.py](../src/gita/api.py), [src/gita/mcp/tools.py](../src/gita/mcp/tools.py), [src/gita/mcp/server.py](../src/gita/mcp/server.py), [src/gita/cli/__init__.py](../src/gita/cli/__init__.py), [tests/test_resolve.py](../tests/test_resolve.py), [tests/test_answer.py](../tests/test_answer.py), [tests/test_mcp.py](../tests/test_mcp.py), [tests/test_cli.py](../tests/test_cli.py).
- **Acceptance Criteria:**
  - Documented root-cause breakdown of the sampled fallback traces (expanded to full 135-PR audit). ✅
  - On local commit benchmark & holdout failure-shape replay, first-call truncation rate drops substantially without inflating total tokens. ✅

---

### Phase 4 — Operational Completeness, Trust & Scale Qualification

#### `WI-09` — Implement F4 Standalone Index Verifier (`gita index --verify`) ✅ Done
- **Phase:** 4 (Trust & Verification) | **Depends on:** `WI-02`
- **Problem:** `gita index --verify` and `gita_index(action="verify")` previously returned `verification_unavailable` (exit 3), leaving the F4 verification contract unfinished.
- **Deliverables:**
  - **Standalone read-only verifier** ([src/gita/index/verify.py](../src/gita/index/verify.py)): Opens `IndexStore(..., read_only=True)` inside a single read snapshot (`verify_generation`, `verify_store_generation`) and runs 4 explicit layers without ever mutating SQLite or short-circuiting on older parser/matcher policies:
    1. `sqlite_integrity`: `PRAGMA integrity_check`, `PRAGMA foreign_key_check`, and `gc_guard` emptiness check.
    2. `canonical_records`: Full canonical payload & BLAKE2b-256 ID / column verification across all generation-reachable rows (`context`, `interpretation`, `commit_object`, `version`, `parse_result`, `definition`, `occurrence`, `lineage`, `binding_set`/`binding`, `lineage_link`, `event`).
    3. `relational_invariants`: Contiguous `membership` `0..N-1` and first-parent chain to `tip`, gap-free/non-overlapping `file_state` intervals, open `frontier` exact alignment, extraction `coverage` completeness, unique active binding per EID per sequence, `lineage` seed first-appearance & contiguous presence, terminal `departure` alignment, and validation of `file_state` payloads, `generation_link`, and `generation_event`.
    4. `source_check` (optional `--source-check` / `source_check=True`): Verifies every membership commit against Git and reads each unique parsed blob once to verify `byte_length` and BLAKE2b-256 `version.source_digest` on every definition slice `[start_byte:end_byte]`, reporting `source_unavailable` (exit `4`) on missing Git objects and `verification_failed` (exit `5`) on digest/length mismatches.
  - **CLI, Python SDK & MCP integration** ([src/gita/api.py](../src/gita/api.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [src/gita/mcp/server.py](../src/gita/mcp/server.py)): Wired `gita index --verify [--source-check]`, `api.index(..., action="verify", source_check=...)`, and `gita_index(action="verify", source_check=...)` with structured findings, human-readable text output, `policy_compatible` reporting, and exact exit codes (`0` verified, `5` corruption/invariant/digest failure, `4` missing Git source, `3` unbuilt/collected, `2` wrong scope).
  - **Fault-injection & checkpoint coverage** ([tests/test_index_verify.py](../tests/test_index_verify.py), [verify/check.py](../verify/check.py), [tests/test_cli.py](../tests/test_cli.py), [tests/test_mcp.py](../tests/test_mcp.py), [tests/test_index_query.py](../tests/test_index_query.py)): 18 dedicated tests covering healthy verification, strict byte-for-byte read-only guarantee, bounded `--since` scopes, `policy_compatible=False` generations, tampered `version`/`parse_result`/`event` payloads, broken `file_state` intervals, missing `frontier` rows, broken `membership` chains, unfinished `gc_guard`, corrupt SQLite headers, forged Git blob digests, missing loose Git blobs, and error contracts.
- **Measured Results (real 91 MiB repo `index.sqlite`, 2 published scopes):**
  - `demo` scope (`1` commit, `2,124` versions, `93` parses, `2,150` occurrences/lineages/events): `exit=0`, `status: verified`, **88 blobs & 2,150 BLAKE2b-256 slices verified in 7.76s** (warm), correctly flagging `policy_compatible=false` while validating every stored record.
  - `history-sample-70835be7` scope (`3` commits, `2,330` versions, `107` parses, `3,118` occurrences, `2,354` lineages, `2,400` events): `exit=0`, `status: verified`, **102 blobs & 2,947 BLAKE2b-256 slices verified in 9.92s** (`+0.39s` source-check overhead over `9.53s` offline verify).
- **Files:** [src/gita/index/verify.py](../src/gita/index/verify.py), [src/gita/api.py](../src/gita/api.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [src/gita/mcp/server.py](../src/gita/mcp/server.py), [verify/check.py](../verify/check.py), [tests/test_index_verify.py](../tests/test_index_verify.py), [tests/test_cli.py](../tests/test_cli.py), [tests/test_mcp.py](../tests/test_mcp.py), [tests/test_index_query.py](../tests/test_index_query.py), [docs/FOUNDATION.md](./FOUNDATION.md).
- **Acceptance Criteria:**
  - `gita index --verify` and `gita index --verify --source-check` return `status: "verified"` (exit 0) on healthy stores. ✅
  - Fault-injection tests (tampered payload byte, broken interval, missing Git blob) fail closed with exact diagnostic codes and exit `5`/`4`. ✅

---

#### `WI-10` — Opt-In Auto-Freshness (Git Hooks & Staleness UX) ✅ Done
- **Phase:** 4 (Operations & Daily Habit) | **Status:** Completed | **Depends on:** `WI-01`
- **Problem:** Even a fast index fails as a product if users forget to run `gita index` after committing and agents constantly hit stale generations (`freshness: behind`).
- **Goal & Design:**
  - Add `gita index --install-hook` and `gita index --uninstall-hook` to install a non-destructive, idempotent Git hook block in `post-commit`, `post-merge`, and `post-checkout` (respecting existing hooks and `core.hooksPath`).
  - Hook spawns a detached/bounded incremental `gita index --scope default` update that never blocks or fails the user's Git command.
  - Surface clear, concise staleness info on read queries when `HEAD` is ahead of the published tip (e.g., `behind by 2 commits`) without ever mutating storage during reads.
- **Files:** New [src/gita/index/hooks.py](../src/gita/index/hooks.py), [src/gita/cli/__init__.py](../src/gita/cli/__init__.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [src/gita/api.py](../src/gita/api.py), [src/gita/mcp/tools.py](../src/gita/mcp/tools.py), [tests/test_index_hooks.py](../tests/test_index_hooks.py).
- **Acceptance Criteria:**
  - Installing hooks on a repo with an existing `post-commit` hook preserves existing hook behavior; uninstalling removes only the `gita` block cleanly. ✅
  - Respects custom `core.hooksPath` (relative, absolute, and rejecting `/dev/null`) and linked Git worktrees (`<git-common-dir>/hooks`). ✅
  - Making a new Git commit or branch checkout updates the target scope incrementally via detached background execution without blocking or failing Git (even if the store is corrupt or mid-rebase); file-only checkouts (`post-checkout` flag `0`) are skipped. ✅
  - Read queries (`id`, `entity`, `history --indexed`, `index --status`, `index --verify`) report exact read-only commit lag (`behind_by`, `summary`, and `diverged` on branch switch/rewrite) without mutating index storage. ✅

---

#### `WI-11` — Merge-Commit & Side-Parent Lineage Exploration ✅ Done
- **Phase:** 4 (Lineage Completeness — Scoped Investigation + Implementation) | **Status:** Completed | **Depends on:** `WI-01`, `WI-04`
- **Problem:** In repositories using merge commits (rather than squash merges), every entity created on a merged PR branch enters the first-parent chain with `len(self.parents) > 1` and gets labeled `oeid1_` (`side_parent_origin_unresolved`), hiding its branch history and weakening provenance.
- **Deliverables:**
  - **Deterministic side-parent attribution with zero schema migration (`SCHEMA_VERSION == 2`)** ([src/gita/index/model.py](../src/gita/index/model.py), [src/gita/index/matching.py](../src/gita/index/matching.py), [src/gita/index/builder.py](../src/gita/index/builder.py)):
    - Added `"merged_from_side_parent"` to `_OBSERVED_REASONS` (preserving `oeid1_` observed identity and requiring a 32-byte `evidence_digest`; zero false `eid1_` genesis claims) and recorded `"merge_side_parents": "direct-side-parent-blob-and-exact-attribution"` in `match_manifest`.
    - Implemented `_resolve_side_parents()` with a zero-extra-parse fast path when a merged file's blob matches `parent[1..k]` verbatim, plus strict 1-to-1 structural locator + `exact_subtree`/`exact_own`/`exact_body` matching via read-only transient parsing (`_parse_transient`) when a file was modified during merge resolution.
    - Cleanly falls back to `side_parent_origin_unresolved` for missing/shallow side parents, multi-parent ambiguity in octopus merges, parse gaps, or code authored directly in the merge commit.
  - **F4 verification, query & CLI surfacing** ([src/gita/index/verify.py](../src/gita/index/verify.py), [src/gita/index/query.py](../src/gita/index/query.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py)):
    - F4 verifier enforces that every `merged_from_side_parent` seed sits on a real merge commit with `>= 2` parents.
    - `query.py` surfaces `origin: {reason, merge_parents}` on birth/observation events and unique `entity()` results; CLI text renders `origin merged_from_side_parent via merge parent <short_sha>`.
- **Measured Results (BEFORE vs. AFTER on 3 real merge-heavy repositories):**
  - `gita-demo-itsdangerous` (64 merges): `761 → 39` unexplained `side_parent_origin_unresolved` (**-94.9%**, 722 attributed; 29.09s → 31.36s, +7.8%).
  - `Voyager` (22 merges): `23 → 0` unexplained (**-100.0%**, 23 attributed; 11.70s → 11.97s, +2.3%).
  - `gita` (first 13 merge commits): `385 → 0` unexplained (**-100.0%**, 385 attributed; 63.14s → 64.61s, +2.3%).
  - **Combined total:** **1,169 → 39** unexplained merge entities (**-96.7% reduction**, **1,130** entities deterministically attributed to their merge side parent), confirming that first-parent + scoped side-parent attribution captures >96% of real-world merge value without full branch-DAG indexing complexity.
- **Files:** [src/gita/index/model.py](../src/gita/index/model.py), [src/gita/index/matching.py](../src/gita/index/matching.py), [src/gita/index/builder.py](../src/gita/index/builder.py), [src/gita/index/verify.py](../src/gita/index/verify.py), [src/gita/index/query.py](../src/gita/index/query.py), [src/gita/cli/indexed.py](../src/gita/cli/indexed.py), [tests/test_index_merge.py](../tests/test_index_merge.py), [docs/FOUNDATION.md](./FOUNDATION.md).
- **Acceptance Criteria:**
  - Quantitative report across real merge-commit repos showing reduction in unexplained `oeid1_` entities (-96.7% across 3 real repos). ✅
  - Deterministic, strictly verified provenance on merge commits with zero false genesis claims (`oeid1_` preserved, F4 verifier enforced, 7 dedicated tests in [tests/test_index_merge.py](../tests/test_index_merge.py)). ✅

---

## 8. Suggested Pick-Up Order (Fastest Path to Visible Wins)

If picking items one by one for maximum momentum and early measurable results:

1. **`WI-02` (Semantic policy versioning)** — small, clean, immediately stops index invalidation while we work on everything else.
2. **`WI-01` (Delta-only ingestion)** — unlocks real-repo speed so we can dogfood on medium/large repos right away.
3. **`WI-04` (Surface candidate links)** — immediately makes indexed history dramatically more useful on real refactors without compromising strictness.
4. **`WI-05` (True net endpoint diff)** — makes `diff --indexed` semantically right and unlocks unified diff workflows.
5. **`WI-07` (Compact UX, short IDs & unified `gita_entity` / SDK)** — transforms how `gita` feels to both humans and agents on every turn.
6. **`WI-06` (Live worktree overlay)** + **`WI-08` (Fallback reduction)** — unifies committed + uncommitted workflows and directly improves agent benchmark efficiency.
7. **`WI-09` (F4 verifier)** + **`WI-10` (Auto-freshness hooks)** + **`WI-03` (Fault isolation/checkpoints)** — makes the product rock-solid for daily use and ready for full system + agent evaluations.
8. **`WI-11` (Merge-parent awareness)** — closes the final major lineage gap on real-world Git workflows.

Once Phases 1–4 are complete, the **natural next step** is the evaluation suite (lineage accuracy vs. CodeShovel/CodeTracker, real-repo build/query scale benchmarks, and paired multi-model agent studies on both evolution/regression tasks and PR review) — turning a genuinely effective product directly into a compelling systems/SE paper.
