# Architecture

`gita` uses the committed entity index by default across the CLI, MCP server, Python SDK, and local web explorer. The old derived engine shares extraction rules but is retained only for explicit diagnostics and low-level buffer operations.

```mermaid
flowchart TB
    subgraph Surfaces
        CLI[CLI<br/>gita.cli]
        MCP[MCP server<br/>gita.mcp]
        Web[Local web UI<br/>gita.web]
    end

    SDK[Direct Python SDK<br/>gita.api]
    CLI --> SDK
    MCP --> SDK
    Web --> SDK

    subgraph Stateless["Engine 1: Structural diff (on demand)"]
        Rev[Revision loader<br/>gita.revisions]
        Diff[AST differ<br/>gita.diff]
        Ctx[Rollup and budget composer<br/>gita.context]
        Rev --> Diff --> Ctx
    end

    subgraph Indexed["Engine 2: Committed entity index (SQLite)"]
        Build[Builder and strict matcher<br/>gita.index.builder / matching]
        Store[Schema v4 delta store<br/>gita.index.store / schema]
        Verify[Integrity verifier<br/>gita.index.verify]
        Query[Queries, overlay, coupling, context pack<br/>gita.index.query / overlay / coupling / context_pack]
        Build --> Store
        Store --> Verify
        Store --> Query
    end

    SDK -. explicit diagnostics .-> Stateless
    SDK --> Indexed

    Ent[Entity extractor and language specs<br/>gita.entities]
    Git[Git object reader<br/>gita.vcs.git]

    Stateless --> Ent
    Indexed --> Ent
    Stateless --> Git
    Indexed --> Git
```

## Indexed queries and explicit legacy diagnostics

A derived structural diff re-parses two endpoints and guesses entity correspondence on each call. Normal queries instead use the index's strict, persistent identity decisions, including diff, show, expand, and history. The CLI's `--derived` and SDK's explicit `indexed=False` are diagnostic compatibility paths, not automatic fallbacks.

Conversely, answering questions across hundreds of commits (entity lineage across renames, co-change probabilities, missed-edit impact, churn oscillations, and pre-edit context packs) requires reading repository history once and storing normalized results. Re-parsing 500 commits on every query would take minutes instead of milliseconds.

The two engines meet in three places:

- `gita diff`, `gita show`, and `gita expand` compare two endpoints using persistent identities instead of on-the-fly AST similarity; the hunk renderer preserves those pairings.
- `gita.index.overlay` parses dirty and untracked working-tree files on demand and projects them onto the published index baseline without writing to SQLite.
- Both engines share the language specifications and exclusion rules in `src/gita/entities/languages.py`.

## Code layout

| Module | Role |
| --- | --- |
| `src/gita/vcs/git.py` | Reads Git trees, blobs, commits, diffs, and merge bases via batched `git cat-file` and `git diff-tree` pipes. |
| `src/gita/entities/` | Tree-sitter extraction (`extractor.py`), per-language node specs and code-first exclusions (`languages.py`), SQL scanner (`sql.py`). |
| `src/gita/diff/` | Pairwise structural diffing (`differ.py`) and change classification (`changes.py`) for the stateless engine. |
| `src/gita/context/` | Intent ranking (`rank.py`), container/test rollup (`rollup.py`), patch formatting (`patch.py`), and budget composition (`answer.py`). |
| `src/gita/index/evidence.py` | Byte-accurate tree-sitter evidence extraction, token normalization, and parse policy fingerprinting. |
| `src/gita/index/model.py` | Content-addressed canonical encoding (`canonical_encode`, `content_id`), payload compression, and core dataclasses. |
| `src/gita/index/schema.py` | Schema v4 SQLite tables, indexes, and `effective_*` delta views. |
| `src/gita/index/builder.py` | Checkpointed commit ingestion, parallel parse worker pool, lazy frontier hydration, and strict matching cascade. |
| `src/gita/index/matching.py` | Transition classification (`classify_transition`), match policy fingerprint, and similarity constants. |
| `src/gita/index/store.py` | Transactional generation staging, publishing, delta closing, and garbage collection. |
| `src/gita/index/verify.py` | Read-only SQLite, canonical hash, relational invariant, and optional Git source verification. |
| `src/gita/index/query.py` | Pinned read-only query sessions (`IndexSession`), entity resolution, paginated history, and SQL catalog queries. |
| `src/gita/index/overlay.py` | Read-only working-tree entity delta projection over a published index generation. |
| `src/gita/index/coupling.py` | Cross-language historical co-change (`related_entities`) and leakage-free missed-edit detection (`impact_analysis`). |
| `src/gita/index/context_pack.py` | Churn and oscillation scoring (`hotspots`) and the 5-stage budget-fitted pre-edit briefing (`entity_context`). |
| `src/gita/api.py` | Transport-free Python SDK returning standard response envelopes consumed by CLI, MCP, and Web UI. |
| `src/gita/mcp/` | Thin MCP stdio server (`server.py`), cached tool adapters (`tools.py`), and compact plain-text formatters (`format.py`) exposing 6 read-only tools. |
| `src/gita/cli/` | Argument parser (`__init__.py`), indexed command handlers (`indexed.py`), and terminal formatting (`render.py`). |
| `src/gita/web/` | Loopback HTTP server (`__main__.py`) with pinned SQLite reader threads and static browser UI. |

## Extraction over bindings and declarations

One early finding in `gita`'s parser design shaped `src/gita/entities/languages.py`: in JavaScript, TypeScript, and Go, much of the code lives in function values (arrow functions, function expressions, object methods, and `func` literals) instead of top-level `function` declarations.

Tracking only syntax declarations missed roughly 65% of real edits in JS/TS repositories. Every `LanguageSpec` therefore separates declared nodes from `anonymous_nodes`, and `extractor.py` names anonymous functions from their binding site (for example, `const handleRetry = async () => ...` becomes `handleRetry`).

In TypeScript JSX (`.tsx`), inline callback props such as `onClick={() => ...}` appear inside JSX attributes on every render tree. `gita` filters ephemeral anonymous callback names in co-change and hotspot aggregation so UI event handlers do not drown out real components and hooks.

## Code-first defaults for data and config files

Enterprise repositories often store lockfiles (`package-lock.json`, `packages.lock.json`) and large JSON fixtures or snapshots alongside application code. Parsing every nested JSON key into its own entity previously produced tens of thousands of synthetic entities from a single commit.

`gita` enforces two rules in `languages.py` and `extractor.py`:

1. Known lockfiles (`EXCLUDED_FILENAMES`) and minified or generated artifacts (`EXCLUDED_SUFFIXES` such as `.min.js`, `.bundle.js`, `.deps.json`, `.js.map`) are excluded from entity extraction and disclosed explicitly in index coverage.
2. JSON and YAML pair extraction stops at bounded nesting depth (`_JSON_MAX_PAIR_DEPTH` and `_YAML_MAX_PAIR_DEPTH`), capturing top-level and section-level configuration keys without exploding data arrays into leaf entities.

Both exclusion lists and depth caps are hashed into `parse_fingerprint()` inside `src/gita/index/evidence.py`. If those rules ever change in a future release, existing indexes detect the mismatch cleanly and prompt for `--rebuild` instead of mixing incompatible parse results in one generation.

## How stateless diffs fit a token budget

When you run `gita diff`, `compose()` in `src/gita/context/answer.py` coordinates ranking, rollup, and hunk selection in one pass:

1. `diff_revisions()` reads only changed blobs from Git and computes an `EntityChange` list split into material changes and cosmetic changes.
2. `rank.py` orders entities by intent match (if `--intent` was supplied) and structural impact (signature changes ahead of body-only edits, production code ahead of tests).
3. `rollup.py` collapses bulk test files and containers with many changed children into summary lines (`Parent (+4 nested)`) when the expanded view would exceed the budget.
4. `answer.py` adds entity hunks in ranked order, measuring exact token counts with `tiktoken`, stops before exceeding `budget`, and records every omitted entity in `omitted` so the reader knows whether a follow-up `gita show` or `gita expand` is needed.
