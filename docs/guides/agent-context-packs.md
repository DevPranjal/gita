# Agent context packs and churn hotspots

Coding agents typically spend four to eight turns before writing a single line of code: one call to search for a symbol, another to read the file, a third to check `git log`, a fourth to inspect uncommitted edits, and more calls to hunt down related tests. Each turn replays the full conversation history.

`gita hotspots` and `gita context` compress that pre-edit orientation phase into one or two deterministic calls.

## Finding risky and volatile code (`gita hotspots`)

Rank entities across a repository by how often they change, how recently they changed, how often their signatures break, and whether they oscillate back to earlier AST versions:

```bash
gita hotspots
```

Each entry in the output reports:

- `churn_score`: composite score combining commit count, recency decay, signature changes, and structural oscillations.
- `material_commits`: count of non-bulk commits that materially modified the entity.
- `sig`: count of commits that changed the entity's signature.
- `osc`: count of times the entity reverted to a structural AST version (`version_id`) that it already had earlier in history (a concrete signal of flip-flopping fixes or reverted changes).
- `category`: `code`, `test`, `config`, or `doc`.

### Scoping hotspot scans

```bash
# Limit to the last 30 days or the last 100 commits
gita hotspots --since 30d
gita hotspots --since 100

# Restrict to production code inside one directory
gita hotspots --category code --filter src/billing/

# Inspect top 15 hotspots in JSON for a dashboard or CI gate
gita hotspots --limit 15 --json
```

## One-shot pre-edit briefing (`gita context`)

When you or a coding agent are about to modify an entity, run `gita context <entity>`:

```bash
gita context rollup_lines
```

In a single call capped at 3,000 tokens by default (`--budget 3000`), `gita context` returns six sections:

1. Identity and location: persistent `eid`, current path, qualified name, line span, and lifecycle state.
2. Verified source code: exact source text read from the committed Git blob (capped at 160 lines by default, with explicit truncation metadata if longer).
3. Live working-tree delta: whether the entity is clean, modified, added, or removed in your uncommitted working tree, plus the local unified diff if modified.
4. Churn and risk profile: total material commits, signature edits, structural oscillations, and whether this entity ranks as a hotspot.
5. Recent material history: the last five material commits that changed the entity (default `--history-limit 5`), with bounded unified patches (default 30 lines each).
6. Coupled siblings and tests: the top historically co-changed source and test entities (default `--related-limit 8`) with confidence scores and commit counts.

### Controlling size and sections

```bash
# Tighter token cap for small context windows
gita context rollup_lines --budget 1200

# Skip source code when you already have the file open in your editor
gita context rollup_lines --no-source

# Skip historical patches and working-tree checks for fast triage
gita context rollup_lines --no-patches --no-worktree

# Pin the briefing to an older commit
gita context rollup_lines --at v0.9.0
```

If the combined sections exceed `--budget`, `gita` trims sections in a fixed priority order (patches first, then long source, then secondary history/coupling tails) and records every trim in the response's `budget` block. It never drops the entity's identity or silently truncates a section without disclosing it.

## Ambiguous names

Just like `gita id` and `gita related`, `gita context` returns `status="ambiguous"` when a bare name matches multiple entities. For example, if a repository defines `UpsertUatItemsAsync` in both an interface and a concrete service class, `gita context UpsertUatItemsAsync` lists both candidates with their paths and short IDs (`oeid1_...` or `eid1_...`). Rerunning with the locator or short ID produces the full context pack immediately.
