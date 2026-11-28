---
title: "gita Hackathon Presentation Notes"
description: "Brief, topic-based content for a presentation about the final gita hackathon snapshot."
---

# gita: Code Context for Agents

Final hackathon baseline: `main` at `e2954c1`, 2026-09-17.
Topic-based content to select from; no prescribed slide order.

## The Context Problem

- Agents ask about functions and behavior; Git stores files, trees and commits.
- A file patch can mix relevant changes with formatting, repeated paths and surrounding code.
- Agents spend additional calls locating definitions, reconstructing history and checking old source.
- Those reads consume context and can increase total turns, latency and cost.
- A smaller response helps only if it preserves the evidence needed to answer correctly.

## What gita Solves

**Ask about a named entity; receive scoped, inspectable evidence.**

- Structural changes: which functions/classes changed, and their code hunks.
- Persistent identity: follow supported edits, renames and moves across commits.
- Exact history: retrieve original committed source, not a generated description.
- Bounded answers: prioritize useful detail and make missing evidence visible.
- Reuse: index once, update incrementally, query a pinned snapshot.

Git remains the source of truth. gita itself uses no LLM, embeddings or inference
API. The agent reasons over gita's output; gita supplies the evidence.

## The Foundation

| Layer | Contribution |
| --- | --- |
| F0: contracts | Define content, locations, identities, links and events as immutable records. |
| F1: evidence and storage | Exact byte spans, isolated parsing, local Git objects, transactional SQLite generations. |
| F2: strict lineage | Accept supported continuations from evidence; preserve ambiguity; keep copies distinct. |
| F3: reusable queries | Incremental indexing, historical lookup, state/history/source queries and pinned pagination. |

**Repeatable does not mean infallible.** Indexed similarity suggestions do not
become accepted identity. Unknown evidence stays unknown.

F4 independent verification and real-world qualification remain unfinished.

## What an Entity Contains

An entity is a set of linked records, not just a function name:

- **Content:** language, kind, digest, own/signature/body/subtree representations.
- **Definition:** literal names, containment, discriminator and byte/line spans.
- **Occurrence:** exact commit, path, blob, mode and definition.
- **Identity/history:** persistent EID, origin evidence, transitions and matching decisions.

```mermaid
---
config:
  theme: base
  themeVariables:
    primaryColor: '#2d333b'
    primaryBorderColor: '#6d5dfc'
    primaryTextColor: '#e6edf3'
    lineColor: '#8b949e'
    clusterBkg: '#161b22'
    clusterBorder: '#30363d'
---
flowchart TB
    accTitle: What an indexed entity contains
    accDescr: A persistent identity has events with evidence. Events reference source occurrences, definitions and content versions.
    Identity["Persistent identity: EID"] --> Event["History: events and evidence"]
    Event --> Occurrence["Occurrence: commit, path, blob"]
    Occurrence --> Definition["Definition: names, parent, source span"]
    Definition --> Version["Version: digest, own, signature, body, subtree"]
    Occurrence --> Source["Exact historical source bytes"]
```

A name or path can change while a supported EID continues. `observed` means
"present at the index boundary," not necessarily "created here."

## Workflow

**Review:** orient with a diff, expand only where necessary, inspect precise code.
**Trace:** build/update an index, resolve identity, follow its history, retrieve source.

```mermaid
---
config:
  theme: base
  themeVariables:
    primaryColor: '#2d333b'
    primaryBorderColor: '#6d5dfc'
    primaryTextColor: '#e6edf3'
    lineColor: '#8b949e'
    clusterBkg: '#161b22'
    clusterBorder: '#30363d'
---
flowchart LR
    accTitle: gita review and evolution workflows
    accDescr: Review uses diff with optional expand and show. Evolution explicitly indexes and resolves an identity before querying history, state or source.
    Question["Agent question"] --> Diff["diff: what changed?"]
    Diff --> Answer["Evidence-backed answer"]
    Diff -->|Need children| Expand["expand"]
    Expand -->|Need code| Show["show"]
    Show --> Answer
    Question --> Index["index: build or update"]
    Index --> Identity["id: resolve identity"]
    Identity --> History["history or state"]
    History --> Answer
    History -->|Need more source| Source["source"]
    Source --> Answer
```

A useful diff/history response can already contain the code. Extra calls are
optional; progressive detail should not force unnecessary turns.

## Tools and Variations

| Ask | Command |
| --- | --- |
| What differs between two endpoints? | `gita diff A B` |
| What is uncommitted? | `gita diff` |
| Which methods changed inside this class? | `gita expand <container> A B` |
| What exactly changed in this function? | `gita show <entity> A B` |
| How did this function evolve? | `gita history MyFunction --indexed` |
| What happened throughout a range? | `gita history A B --indexed` |
| What identity does this name refer to? | `gita id MyFunction` |
| Build/update the committed index? | `gita index` |

- **Focus:** `--filter` selects matches; `--interface-only` selects potential interface changes.
- **Rank:** `--intent` moves task-relevant entities earlier without filtering others out.
- **Detail:** `--brief` omits code; diff `--patch` selects material hunks.
- **Bound and reuse:** `--budget`, indexed `--limit`/`--cursor`, `--scope`/`--generation`.
- **Machine-readable:** `--json`; indexed history includes events, evidence, source references and patch status.
- **No index yet:** ordinary `history MyFunction` and `history A B` remain available through the structural engine.

Variations are command-specific. One history token selects an entity; two
commit tokens select a range. Indexed history requires an explicit index build.

## Diff Versus Evolution

- **Diff:** how endpoints differ.
- **Entity history:** what happened to one persistent identity.
- **Range history:** what happened to any indexed entity between two commits.
- An edit followed by its reversal may disappear from an endpoint diff but remains in event history.
- Indexed history includes source patches by default; `--brief` avoids source reads.

Final-snapshot caveat: `diff --indexed` still renders range events, not net
endpoint changes. Use plain `diff A B` for endpoints. There is no separate
`gita events` command; indexed range history provides that query.

## How gita Evolved

The repository starts with the combined F0-F3 preview. Earlier architectural
stages are not separately released versions in this Git history. Subsequent
milestones below are merged additions, not measured ablation results.

| Milestone | What it added | Evidence |
| --- | --- | --- |
| Structural context and F0-F3 preview | Entity diffs and drilling, persistent evidence/lineage, incremental queries, initial three-tool MCP surface. | [17db5d7](https://github.com/prgulati_microsoft/gita/commit/17db5d7) |
| Git-compatible range selection | Merge-base handling for triple-dot diffs. | [PR #1](https://github.com/prgulati_microsoft/gita/pull/1) |
| Navigable source locations | Entity line ranges and absolute file hunk positions. | [PR #2](https://github.com/prgulati_microsoft/gita/pull/2) |
| Duplicate-name lineage | Exact evidence for supported repeated-name siblings and overload continuations. | [PR #3](https://github.com/prgulati_microsoft/gita/pull/3) |
| Indexing throughput work | Parallel parsing, reusable evidence and benchmark controls; speedup still requires measurement. | [PR #4](https://github.com/prgulati_microsoft/gita/pull/4) |
| Broader language support | C# and C++ structural diffs and indexed history. | [PR #5](https://github.com/prgulati_microsoft/gita/pull/5) |
| Compact change presentation | Less repeated change/path text and compact file-level presentation; preserve entity-history and untracked discovery. | [PR #6](https://github.com/prgulati_microsoft/gita/pull/6), [699e04e](https://github.com/prgulati_microsoft/gita/commit/699e04e) |
| Intent-aware ordering | Deterministic task-term ranking over names, containers, paths and signatures. | [PR #7](https://github.com/prgulati_microsoft/gita/pull/7) |
| Indexed comparison adapter | Reuse indexed event evidence in the familiar diff vocabulary. | [PR #8](https://github.com/prgulati_microsoft/gita/pull/8) |
| Better budget use | Spend unused detail budget on additional entity names before withholding them. | [be20267](https://github.com/prgulati_microsoft/gita/commit/be20267) |
| Reproducible test environment | Isolate tests from developer Git configuration. | [PR #10](https://github.com/prgulati_microsoft/gita/pull/10) |
| More accurate coverage reporting | Separate deliberate exclusions from lineage-relevant gaps. | [PR #11](https://github.com/prgulati_microsoft/gita/pull/11) |
| Unified history and complete query access | Entity/range history, nine MCP tools, inline indexed patches, brief mode and explicit patch omissions. | [PR #13](https://github.com/prgulati_microsoft/gita/pull/13) |

## MCP Server Exposed

**Nine tools, stdio transport, started with `gita serve`.**

| Tool | Purpose |
| --- | --- |
| `gita_diff` | Orient to structural changes and selected code. |
| `gita_expand` | Discover changed descendants. |
| `gita_show` | Inspect exact change hunks. |
| `gita_history` | Entity evolution or range transitions, with budgeted patches. |
| `gita_id` | Resolve a persistent identity. |
| `gita_index` | Inspect status or explicitly build/update/collect an index. |
| `gita_state` | Present/removed/absent/unknown at a revision. |
| `gita_source` | Exact source from a returned occurrence. |
| `gita_entities` | Enumerate indexed entities in a file. |

Reads do not build indexes. Carry scope/generation/cursors across calls.
MCP diff defaults to the last commit; use `base="HEAD", head=null` for uncommitted work.
`gita_index` defaults to status, unlike CLI `gita index`, which builds/updates.

## What Counts as a Win

- Correct answers with retrievable evidence and visible uncertainty.
- Less total context for the same investigation, without sacrificing relevant facts.
- Fewer unnecessary tool calls and agent turns, not merely smaller individual responses.
- Lower end-to-end latency/cost after accounting for index creation and updates.
- Repeatable comparisons on pinned revisions, tasks and model settings.
- Separate cold-build, incremental-update and warm-query costs.
- Distinguish tool-output tokens from session tokens, and fresh from cached input.
- Validate semantic correctness alongside required-entity recall; name matching alone is insufficient.

**The goal: less reconstruction, more useful evidence per investigation.**
Feature availability, passing tests and shorter output are not benchmark wins by themselves.

## Scope of the Hackathon Build

- F0-F3, structural review, indexed evolution, exact source and MCP are implemented.
- Indexed history is first-parent and committed-scope only; coverage can be partial.
- Indexed adapters cover Python, JS/TS/TSX, C#, C++, Go, Rust, Markdown, JSON, YAML and TOML.
- No caller graph, affected-test selection, merge-safety proof, automated Git mutation or local-model integration.
- Independent F4 verification and real-world performance qualification remain open.

## Technical Evidence

Architecture and contracts: [TECHNICAL.md](TECHNICAL.md).
Record model: [model.py](../src/gita/index/model.py).
Query behavior: [query.py](../src/gita/index/query.py).
Answer composition: [answer.py](../src/gita/context/answer.py).
Public tools: [server.py](../src/gita/mcp/server.py).
Evaluation metric definitions: [score.py](../src/gita/eval/score.py).

## Evaluations
