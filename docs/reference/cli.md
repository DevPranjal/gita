# CLI reference

Every `gita` command accepts the global flags `-C`/`--repo PATH`, `--json`, `--no-color`, and `--budget TOKENS` on either side of the subcommand. `-V`/`--version` prints the installed version. `--no-pager` is also accepted and ignored for compatibility with Git habits.

## Structural diff commands

These commands use the committed entity index by default. Run `gita index` first. Working-tree changes are overlaid read-only on the indexed baseline; missing or out-of-scope evidence is an explicit error.

### `gita diff [base] [head]`

Alias: `gita darshan`

Compares two revisions as named entities. With no arguments, compares `HEAD` against the working tree (staged, unstaged, and untracked files). Accepts `LEFT...RIGHT` triple-dot merge-base syntax.

| Flag | Default | Description |
| --- | --- | --- |
| `--filter TERM` | `""` | Show only entities whose name or path contains `TERM`. |
| `--intent TEXT` | `""` | Rank entities relevant to `TEXT` first without hiding other changes. |
| `--interface-only` | `false` | Keep only changes that alter a public signature. |
| `--brief`, `--stat`, `--oneline` | `false` | Show summary and entity list without code hunks. |
| `--patch` | `false` | Emit a standard unified diff with cosmetic noise removed. |
| `--indexed` | `true` | Compatibility alias for the default indexed engine. |
| `--derived` | `false` | Explicit legacy diagnostic comparison, not indexed behavior. |
| `--scope NAME` | `default` | Named index scope. |
| `--generation ID` | latest | Pin one published generation. |
| `--budget N` | `2000` | Maximum output size in tokens. |

### `gita show <entity> [base] [head]`

Alias: `gita shloka`

Prints the exact diff hunks for one entity using indexed endpoint pairings. Accepts a bare name (`rollup_lines`), a qualified locator (`src/gita/context/rollup.py::rollup_lines`), or a file path. Defaults to `HEAD^` and `HEAD`. Accepts `--scope` and `--generation`; `--derived` explicitly selects the legacy diagnostic path.

### `gita expand <entity> [base] [head]`

Alias: `gita vistaar`

Lists indexed changed children of a rolled-up container (for example `OrderService (+6 nested)`) or changed entities inside a file path. Accepts `--budget N`, `--intent TEXT`, `--scope`, and `--generation`; `--derived` explicitly selects the legacy diagnostic path.

## Index management

### `gita index`

Builds, incrementally updates, verifies, or cleans up the local committed entity index in `.git/gita/index.sqlite`.

| Flag | Default | Description |
| --- | --- | --- |
| `--status` | `false` | Inspect published generation, freshness against `HEAD`, and coverage status without writing. |
| `--verify` | `false` | Run read-only SQLite, canonical hash, and relational invariant verification. |
| `--source-check` | `false` | With `--verify`, also cross-check stored spans and digests against Git blobs. |
| `--gc` | `false` | Delete an unreferenced generation and sweep unreachable evidence rows (requires `--generation`). |
| `--install-hook` | `false` | Add non-destructive auto-index blocks to `post-commit`, `post-merge`, and `post-checkout`. |
| `--uninstall-hook` | `false` | Remove `gita`-managed blocks from Git hooks. |
| `--scope NAME` | `default` | Target scope name. |
| `--ref COMMITISH` | `HEAD` | Tip commit to index. |
| `--since COMMITISH` | root | Explicit lower-bound commit for a bounded index. |
| `--rebuild` | `false` | Discard incompatible policy or timeline history and rebuild the scope from scratch. |
| `--workers N` | up to 4 | Parallel tree-sitter parse workers (`1` to `32`). |
| `--parse-timeout SEC` | `5.0` | Per-file parse timeout in seconds. |
| `--strict-parse` | `false` | Fail and roll back on per-file parse timeouts instead of recording `parse_timeout` coverage gaps. |
| `--checkpoint N` | `100` | Publish a resumable generation checkpoint every `N` commits (`0` disables checkpoints). |
| `--generation ID` | latest | Target generation for `--verify` or `--gc`. |

## Indexed query commands

All indexed query commands share these common flags: `--scope NAME`, `--at COMMITISH`, `--generation ID`, `--cursor TOKEN`, `--compact`, `--verbose`, and `--budget N`.

### `gita id <entity>`

Resolves a bare name, `path::Parent::child` locator, or `eid1_`/`oeid1_` prefix to a persistent entity identity. Returns candidates on ambiguity without guessing. Pass `--historical` to include removed entities and `--limit N` (default `20`).

### `gita entity <entity>`

Returns persistent identity, lifecycle state (`present`, `removed`, `absent`, `unknown`), byte-exact span, and committed source code in one call. Accepts names, locators, `eid1_`/`oeid1_` prefixes, or short `occ1_` occurrence prefixes. Pass `--no-source` to omit source bytes, `--historical` to match deleted entities, or `--limit N`.

### `gita history [entity|base] [base|head] [head]`

Alias: `gita katha`

Traces one entity across commits, or lists all entity events across a commit range (`base..head`), using the committed entity index. For one entity use `--at` to choose its revision; for repository-wide events supply two commits.

| Flag | Default | Description |
| --- | --- | --- |
| `--indexed` | `true` | Compatibility alias for persistent indexed lineage. |
| `--derived` | `false` | Explicit legacy Git-walking diagnostic mode. |
| `--brief`, `--stat`, `--oneline` | `false` | Omit unified code patches from events. |
| `--order {newest,oldest}` | newest (entity) / oldest (range) | Event ordering. |
| `--since`, `--until` | none | Repository range bounds; entity bounds require explicit legacy diagnostic mode. |
| `--limit N` | `20` | Maximum events per page. |

### `gita related <entity>`

Lists historically co-changed source and test entities mined from the indexed entity event log.

| Flag | Default | Description |
| --- | --- | --- |
| `--limit N` | `15` | Maximum coupled entities to return. |
| `--min-co-changes N` | `1` | Minimum shared non-bulk commits. |
| `--min-confidence PROB` | `0.0` | Minimum conditional probability `P(B|A)` in `[0, 1]`. |
| `--max-commit-entities N` | `50` | Skip bulk commits touching more than `N` entities. |
| `--include-removed` | `false` | Include coupled entities no longer live at `--at`. |

### `gita impact [base] [head]`

Lists historically coupled live entities that have not been modified yet in your working tree (default) or in `base..head` (supports `LEFT...RIGHT`).

| Flag | Default | Description |
| --- | --- | --- |
| `--limit N` | `20` | Maximum missed coupled entities to return. |
| `--min-co-changes N` | `2` | Minimum shared commits required. |
| `--min-confidence PROB` | `0.3` | Minimum conditional probability `P(B|A)`. |
| `--max-commit-entities N` | `50` | Bulk-commit skip threshold. |

### `gita hotspots`

Ranks entities by churn, recency, signature instability, and structural AST oscillations.

| Flag | Default | Description |
| --- | --- | --- |
| `--since WINDOW` | full index | Window such as `30d`, `90d`, `50` (commits), `2026-08-01`, or a commit SHA. |
| `--limit N` | `20` | Maximum entities to return. |
| `--filter TERM` | none | Keep only entities whose path or locator contains `TERM`. |
| `--category {code,test,config,doc}` | all | Restrict to one entity category. |
| `--include-removed` | `false` | Include entities removed before `--at`. |
| `--max-commit-entities N` | `50` | Bulk-commit skip threshold. |

### `gita context <entity>`

Assembles a one-shot pre-edit briefing containing identity, verified source, working-tree delta, churn profile, recent material commits with patches, and coupled siblings and tests within `--budget` (default `3000` tokens).

| Flag | Default | Description |
| --- | --- | --- |
| `--history-limit N` | `5` | Recent material commits to include. |
| `--related-limit N` | `8` | Top coupled siblings and tests to include. |
| `--no-source` | `false` | Omit committed source code. |
| `--no-patches` | `false` | Omit unified diffs on recent history events. |
| `--no-worktree` | `false` | Skip working-tree delta inspection. |
| `--max-source-lines N` | `160` | Initial source line cap before budget trimming. |
| `--max-patch-lines N` | `30` | Maximum unified diff lines per historical patch. |
| `--max-commit-entities N` | `50` | Bulk-commit skip threshold for churn and coupling. |
| `--budget TOKENS` | `3000` | Hard token cap for the assembled briefing. |

## Onboarding and server commands

### `gita setup`

Registers `gita`'s MCP server in VS Code, Claude Code, and Codex and optionally installs lightweight `post-commit`, `post-merge`, and `post-checkout` auto-index Git hooks. Preserves all existing MCP servers, JSONC comments, TOML tables, and user hook scripts.

| Flag | Default | Description |
| --- | --- | --- |
| `--client CLIENT` | `auto` | Target client(s): `auto`, `all`, `vscode`, `claude`, or `codex` (repeatable or comma-separated). |
| `--project` | `true` | Write project-level configs (`.vscode/mcp.json`, `.mcp.json`, `.codex/config.toml`) anchored at the repository root. |
| `--global`, `--user` | `false` | Write user-level configs (VS Code User `mcp.json`, `~/.claude.json`, `~/.codex/config.toml`). |
| `--hooks` / `--no-hooks` | `--hooks` in project scope | Install (or skip) non-destructive `post-commit`, `post-merge`, and `post-checkout` hooks. Defaults to off in `--global` scope unless `--hooks` is passed. |
| `--scope NAME` | `default` | Index scope name used by installed hooks and `--index`. |
| `--index` | `false` | Also build or incrementally update the local entity index immediately. |
| `--command CMD` | auto | Override the MCP server executable written to client configs. |
| `--uvx` | `false` | Configure clients to launch via `uvx gita-engine serve`. |
| `--dry-run` | `false` | Preview planned file and hook changes without modifying disk. |
| `--status` | `false` | Inspect current MCP server registrations, Git hooks, and index state. |
| `--uninstall` | `false` | Remove `gita` MCP server entries and `gita`-managed Git hook blocks. |

### `gita serve`

Alias: `gita sarathi`

Starts the MCP server (`--transport stdio`) exposing 6 read-only compact plain-text tools for coding agents.

### `python -m gita.web`

Starts the read-only loopback web explorer (`--repo PATH`, `--scope NAME`, `--port 7357`, `--create-demo`, `--build-index`).
