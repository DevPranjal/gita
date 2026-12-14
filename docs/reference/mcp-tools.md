# MCP tools reference

`gita serve` exposes 6 read-only tools over `stdio` via `src/gita/mcp/server.py`. Every tool accepts an optional `repo: str = ""` parameter (defaulting to the server's repository path or `GITA_REPO`), calls `gita.mcp.tools` in-process, and returns compact plain text with 1-based head-file line numbers formatted by `src/gita/mcp/format.py`.

All six tools use the committed entity index. Run `gita index` before starting queries. Missing or out-of-scope evidence is an error, never an implicit switch to the derived engine. Working-tree diffs (`head=None`) overlay only dirty and untracked files on the indexed baseline.

Committed comparisons and impact analysis require both endpoints in the selected first-parent generation. Merge side-parent attribution does not make every side-branch commit queryable: an uncovered PR base returns `outside_scope`, without heuristic re-matching.

Optional reference hints use whole-word name searches, not a call graph. Generic accessor names and non-identifier callback labels are excluded from orphan/caller inference.

The AACR evaluation adapter requires indexed engine provenance for every successful Gita call and records it in the tool audit. Its runner verifies all selected repositories, including cached endpoint membership, before starting model sessions; a setup failure stops the run before either review arm. Saved treatment calls without indexed provenance cannot be resumed into the same output directory.

## Tool summary

| Tool | Engine | Mutates local index? | Default budget | Purpose |
| --- | --- | --- | ---: | --- |
| `gita_diff` | Indexed + overlay | No | 2,000 | Entity-level diff with noise filtered, interface flags, and line-numbered hunks. |
| `gita_show` | Indexed + overlay | No | none | Exact line-numbered diff hunks for one entity, container, or file path. |
| `gita_context` | Indexed + overlay | No | 1,800 | One-shot pre-edit briefing: numbered source, worktree delta, churn risk, recent commits, and coupled siblings/tests. |
| `gita_impact` | Indexed + overlay | No | 2,000 | Historically coupled live code and tests not yet modified in `base..head` or working tree. |
| `gita_related` | Indexed | No | 2,000 | Top historically co-changed functions, files, and tests for one entity across renames. |
| `gita_entity` | Indexed | No | 2,000 | Numbered committed source for one entity (`entity=`) or symbol outline for a file (`path=`). |

## Detailed signatures

### Structural diff tools

MCP `gita_diff` and `gita_show` default to `base="HEAD^", head="HEAD"`, whereas CLI `gita diff` defaults to the uncommitted working tree. Pass `base="HEAD", head=None` in MCP calls to inspect uncommitted working-tree changes.

- `gita_diff(base="HEAD^", head="HEAD", budget=2000, filter="", interface_only=False, brief=False, intent="", patch=False, indexed=True, scope=None, repo="")`
  Compares persistent endpoint states (pass `base="HEAD", head=None` for a read-only working-tree overlay). Strips formatting noise, flags interface changes, and includes 1-based head line numbers. Truncated responses name omitted entities. The server rejects `indexed=False`.
- `gita_show(entity, base="HEAD^", head="HEAD", scope=None, repo="")`
  Returns exact 1-based line-numbered diff hunks using indexed pairings for one entity ID, bare name, rolled-up container, or file path, including cross-file moves. A move without source edits returns rename metadata. When the index records separate removal and addition at one locator, both patches are retained with an explicit unproven-continuity notice, rather than silently selecting one.

### Agent orientation and co-change tools

- `gita_context(entity, scope=None, at=None, history_limit=4, related_limit=8, include_source=True, include_patches=True, include_worktree=True, max_source_lines=120, max_patch_lines=12, budget=1800, repo="")`
  One-shot pre-edit briefing combining identity, 1-based line-numbered committed source, live working-tree delta, churn and oscillation profile, recent material commits, and top coupled siblings and tests within `budget`.
- `gita_impact(base="HEAD", head=None, scope=None, limit=20, min_co_changes=2, min_confidence=0.3, budget=2000, repo="")`
  Returns historically coupled live code and tests not yet edited in the working tree (`base="HEAD", head=None`) or in a committed range (`base`, `head` or `base="main...HEAD"`).
- `gita_related(entity, scope=None, at=None, limit=15, min_co_changes=1, min_confidence=0.0, budget=2000, repo="")`
  Returns historically co-changed source and test entities with confidence, shared commit counts, and supporting commits. Tracks lineage across renames and file moves.
- `gita_entity(entity=None, path=None, scope=None, at=None, include_source=True, limit=30, cursor=None, budget=2000, repo="")`
  Pass `entity=...` (bare name, locator, `eid1_`/`oeid1_` prefix, or `occ1_` prefix) to inspect one entity's lifecycle state, location, and 1-based line-numbered committed source. Pass `path=...` to list a compact symbol outline for one repository-relative file.

Index administration (`gita index`, `gita index --verify`, `gita index --gc`, `gita hotspots`, `gita history`) remains available through the CLI and `gita.api`. Keeping the MCP server strictly read-only ensures agents never mutate `.git/gita/index.sqlite`.

