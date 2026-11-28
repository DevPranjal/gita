# gita

**git, reimagined for a world of agent coders**

**Reusable, evidence-backed code context for agents and developers. Git remains the source of truth.**

gita changes the unit of investigation from lines to named entities: functions,
classes and other supported code or document structures. Structural diffs show
what changed; a persistent index follows supported identity through edits,
renames and moves. Agents can ask for one entity's history or exact historical
source without repeatedly reconstructing it from whole-file diffs.

## Documentation

| Document | Purpose |
| --- | --- |
| [docs/TECHNICAL.md](docs/TECHNICAL.md) | Foundations, entity records, architecture, tools, budgets and failure contracts. |
| [docs/HACKATHON-PRESENTATION.md](docs/HACKATHON-PRESENTATION.md) | Brief topic-based presentation content, diagrams, milestones and win criteria; evaluations left empty. |
| [docs/QUICKSTART.md](docs/QUICKSTART.md) | Installation, runnable walkthrough and CLI/MCP options. |
| [docs/FOUNDATION.md](docs/FOUNDATION.md) | Detailed foundation matching, storage and query contracts. |
| [evals/RESULTS.md](evals/RESULTS.md) | Measured efficiency gains, benchmark methodology and complete evaluation findings. |

## Start Here

Requires Git and Python 3.11+. Follow [docs/QUICKSTART.md](docs/QUICKSTART.md)
for installation, parser-grammar provisioning and repository setup. No LLM,
cloud account or inference API key is required to run gita. Indexed operations
use local Git objects after grammar provisioning.

Run these from the repository being inspected. Replace `MyFunction` and entity
locators with real names; `HEAD~1` requires a preceding commit.

```bash
gita diff HEAD~1 HEAD
gita diff HEAD~1 HEAD --filter MyFunction
gita show path/to/file.py::MyFunction HEAD~1 HEAD
gita history MyFunction
gita index --scope demo
gita id MyFunction --scope demo
gita history MyFunction --indexed --scope demo
gita history HEAD~1 HEAD --indexed --scope demo --brief
```

Bare `gita diff` inspects uncommitted changes. A full-history index can be costly
on a large repository; the quickstart describes a bounded `--since HEAD` scope.
Repeat indexing after commits to process the new suffix, or opt in to
non-blocking auto-updates with `gita index --install-hook` (remove with
`--uninstall-hook`). Indexed reads never build an index on demand and report
exact commit lag when `HEAD` moves ahead of the published tip.

## Questions and Tools

| Question | CLI | MCP |
| --- | --- | --- |
| What differs between endpoints? | `diff A B` | `gita_diff` |
| What code changed in this entity or file? | `show <entity> A B` | `gita_show` |
| Which children changed? | `expand <container> A B` | `gita_show` / `gita_diff(filter=...)` |
| How did this entity evolve? | `history <entity> [--indexed]` | `gita_history(entity=...)` |
| What happened throughout a range? | `history A B [--indexed]` | `gita_history(base=..., head=...)` |
| Identity, state, and exact source in one call? | `entity <name\|occ1_...>` | `gita_entity(entity=...)` |
| Which entities existed in this file? | Python API (`api.entities`) | `gita_entity(path=...)` |
| Is an index ready; build, verify, or collect it? | `index --status` / `index` | `gita_index` |

Use `--filter` to narrow diffs, `--interface-only` for potential interface
changes, and `--intent` to rank relevant changes first without filtering the
others. `--brief` omits code; `--patch` selects a noise-filtered diff format.
Supported commands also expose `--budget` and `--json`; use command help for
their individual options. Indexed pages preserve generation, coverage and
continuation metadata. `show` returns hunks, not a complete source snapshot.

Indexed history includes exact-source inline patches within budget. `--brief`
skips source reads. A per-event `patch_status` makes omitted or unavailable
patches explicit, and source/destination references remain retrievable.

**Diff and event history are different.** `diff A B` (including `diff A B --indexed`)
compares net endpoints; `history A B --indexed` retains intermediate transitions,
including reverted and transient edits. There is no separate `gita events` command.

## Web Demo

The GitHub-style, read-only viewer runs locally with Python and Git. Install
gita and provision parser grammars using the quickstart above, then run:

```bash
python -m gita.web --create-demo
```

Open `http://127.0.0.1:7357`. This creates `.demo/relay`, a fictional retail
backend with 18 commits, three release tags, and 64 named entities at HEAD.
The scaffold refuses existing directories. Restart with `python -m gita.web`;
use `--port 7358` if the default port is occupied. No frontend build or CDN
is required. The bundled Lucide icons retain their ISC license.

Compare releases, select an entity, and switch between its patch, indexed
history and exact source. `calculate_order_total` demonstrates a rename;
`estimate_delivery` demonstrates a move; `shipping_cost` retains an experiment
and its revert in history even though the release-to-release diff is empty.

The viewer pins the repository's first-parent commits and index generation at
startup. Restart it after updates; explicitly use `--build-index` to update
the index. It is a small-repository demonstration, not a production Git host.
Coverage and unavailable evidence remain visible; no semantic equivalence or
complete analysis is implied. Python standard-library HTTP serving binds only
to loopback and exposes no Git mutation endpoints.

## Agent Integration

Install the optional MCP dependency and start `gita serve` for stdio transport.
The server exposes the five sharp tools above (`gita_diff`, `gita_show`,
`gita_history`, `gita_entity`, `gita_index`). `gita_index` defaults to
read-only status; building or collecting a generation requires an explicit action.

CLI `diff` and MCP `gita_diff` have different defaults: MCP defaults to
`HEAD^`/`HEAD`. For uncommitted MCP diffs, pass `base="HEAD", head=null`.
Keep the same revisions when moving between `diff`, `expand` and `show`.
Restart an installed MCP server after upgrading to discover the new tools.
See [src/gita/mcp/server.py](src/gita/mcp/server.py) for the tool schemas.

## The Foundation

| Layer | What it adds |
| --- | --- |
| F0: contracts | Immutable versions, definitions, occurrences, lineage and events; canonical, policy-qualified identities. |
| F1: evidence and storage | Exact source spans, isolated parsing, committed Git object access, SQLite transactions and immutable generations. |
| F2: strict lineage | Evidence-based continuation through supported edits, renames and moves; copies remain distinct; uncertainty stays explicit. |
| F3: reusable queries | Incremental updates, historical name lookup, identity/state/history/source queries, candidate leads, net diff, worktree overlay and pinned pagination. |
| F4: verification & operations | Standalone read-only integrity/digest/invariant/`--source-check` verifier, fault-isolated checkpointed builds, opt-in Git auto-freshness hooks, and deterministic merge side-parent attribution. |

The original structural engine still powers ordinary diff/show/expand and
unindexed history. The indexed engine makes stricter identity decisions once
at build time. They are complementary paths, not interchangeable correctness
guarantees. See [docs/FOUNDATION.md](docs/FOUNDATION.md) for the storage and
matching contracts.

Normal and brief summaries retain group membership when fitting output. Grouping
entities or dropping line ranges alone is not truncation, and a displayed hunk
does not need a duplicate summary entry. Missing source hunks and undisplayed
metadata-only moves still produce omission notices. Token caps are unchanged.

`gita diff --patch --json` reports `status` (`complete`, `partial`, or
`nothing_fits`), effective `budget`, `requested_budget`, `detailed` entity IDs,
and `omitted` IDs. Partial output warns; if nothing fits, the command exits 6
instead of claiming no material changes. Python callers receive `PatchAnswer`;
`.patch` contains the budgeted text.

## Boundaries

- Indexed history covers committed first-parent scope, not working-tree edits,
	staged edits or full side-branch DAG traversal. An observed anchor is not a
	proven birth; merge commits deterministically attribute newly appearing
	entities from matching side parents (`merged_from_side_parent`, keeping
	`oeid1_` observed identity with explicit merge-parent provenance rather than
	inventing `eid1_` genesis claims).
	`gita diff --indexed` (and MCP `gita_diff(base="HEAD", head=null, indexed=true)`)
	supports a read-only working-tree overlay on top of a warm committed index,
	parsing only dirty/untracked files in memory without mutating `index.sqlite`.
- Deterministic output is not proof of semantic equivalence. There is no caller
	graph, affected-test selection, merge-safety verdict or automatic Git mutation.
- Indexed adapters cover Python, JavaScript, TypeScript/TSX, C#, C++, Go, Rust,
	Markdown, JSON, YAML and TOML. SQL, `.c` and CUDA are not indexed. Coverage
	reports unsupported files and extraction gaps rather than guessing absence.
- C# and C++ parsing is structural: no compiler, macro expansion or semantic
	declaration linking. `.h` uses the C++ grammar; indexed syntax errors leave
	the whole file's coverage unknown.
- The index lives at `<git-common-dir>/gita/index.sqlite`, shared by linked
	worktrees. Use named scopes. Schema v3 is required; incompatible schemas are
	preserved and refused, not automatically migrated. Never replace active
	database/WAL/SHM files. Policy changes can require an explicit rebuild.
- Telemetry is opt-in. `gita index --verify` (with optional `--source-check`)
	runs standalone read-only integrity, canonical-digest, relational-invariant,
	and Git blob/slice verification; large-scale real-world accuracy, memory,
	performance and end-to-end lineage evaluation remain ongoing.
- On-device model integration and a complete branch-review/handoff workflow
	remain future work. gita itself does not invoke a language model.

## Evaluation highlights

**Lower reported review cost. More compact evidence. Consistent agent adoption.**

In a controlled GPT-5.6 Sol code-review study, gita's independent holdout covered
**135 paired PR reviews across 46 repositories**, using the same review prompt
with and without gita.

| Metric | Git baseline | Git + gita | Observed change |
| --- | ---: | ---: | --- |
| Reported AI credits per review | 35.94 | **27.64** | **23.1% lower** |
| Serialized tool-output tokens per review | 43,144 | **35,063** | **18.7% lower** |
| Model input tokens per review | 163,235 | **150,922** | **7.5% lower point estimate** |
| Tool calls per review | 34.7 | **33.3** | **4.0% fewer** |
| Gita tool invocation | Not available | **135/135 reviews** | **100% invocation** |

The strongest measured signal is reported-credit savings: the 95% interval is
**18.0% to 27.1% lower** in this environment. Credits depend on caching;
tool-output tokens are a diagnostic rather than billed model tokens. The
input-token result remains directional: its interval includes no improvement.
These are controlled review-workflow results, not a general task-success claim.

The study scheduled all **196 benchmark PRs**, retained failures and negative
results, and includes a reproducible harness, native usage records and portable
evidence. **144 targeted tests passed**, and the portable verifier reproduced
184 paired grades without additional model calls.

[Full results, quality analysis and methodology](evals/RESULTS.md) |
[Run the evaluation harness](evals/README.md) |
[Decision log](evals/LIVE.md)

[CHANGELOG.md](CHANGELOG.md) | [LICENSE](LICENSE)