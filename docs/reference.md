# Reference

Compact cheat sheet for the CLI, MCP server, Python API, and exit codes.

## CLI commands

| Command | Alias | Requires index? | What it does |
| --- | --- | --- | --- |
| `gita diff [base] [head]` | `darshan` | No | Structural diff of uncommitted work or a revision range. |
| `gita show <name> [base] [head]` | `shloka` | No | Exact hunks for one named entity. |
| `gita expand <id> [base] [head]` | `vistaar` | No | Expand a rolled-up class or file summary line. |
| `gita index` | none | Creates it | Build, incrementally update, or verify (`--verify`) the SQLite index. |
| `gita id <name>` | none | Yes | Resolve a name to its stable `oeid1_...` entity ID. |
| `gita entity <name>` | none | Yes | Show current location, language, and metadata for one entity. |
| `gita history <name>` | `katha` | Yes | Follow an entity across commits, renames, and file moves. |
| `gita related <name>` | none | Yes | Historical co-change peers with confidence, lift, and commits. |
| `gita impact [base] [head]` | none | Yes | Untouched coupled peers for working-tree or branch edits. |
| `gita hotspots` | none | Yes | Most frequently edited and oscillating entities. |
| `gita context <name>` | none | Yes | One-shot pre-edit briefing fitted to a token budget. |
| `gita serve` | `sarathi` | Auto | Start the local MCP server over stdio. |

Common flags supported across commands: `--repo <path>`, `--scope <name>`, `--json`, `--budget <tokens>`, `--limit <n>`.

Web Explorer launcher:

```bash
python -m gita.web [--repo PATH] [--scope NAME] [--port 7357] [--build-index] [--create-demo]
```

## MCP tools (`gita serve`)

| Tool | Purpose |
| --- | --- |
| `gita_diff` | Structural diff (`base="HEAD^"`, `head="HEAD"` by default; pass `head=null` for working tree). |
| `gita_show` | Exact hunks for one entity in a diff. |
| `gita_expand` | Expand a rolled-up parent entity in a diff. |
| `gita_context` | Token-budgeted pre-edit briefing (source, recent diffs, peers, churn, live status). |
| `gita_related` | Historically coupled peers for an entity. |
| `gita_impact` | Historical blast radius for uncommitted edits (`base="HEAD"`, `head=null`) or a range. |
| `gita_hotspots` | High-churn and oscillating entities. |
| `gita_entity` | Current indexed state of one entity. |
| `gita_id` | Resolve a bare name to its stable `oeid1_...` ID. |
| `gita_history` | Entity lineage or commit-range entity events with optional patches. |
| `gita_state` | Indexed entity state at a specific revision (`at`). |
| `gita_source` | Exact verified source slice for an entity occurrence. |
| `gita_entities` | List indexed entities inside a file path. |
| `gita_index` | Check index status, build/update, verify (`action="verify"`), or run garbage collection (`action="gc"`). |

## Python API (`gita.api`)

All major operations are importable directly in Python:

```python
from gita import api

repo = "."

# Structural diff (no index needed)
diff_result = api.diff(repo, base="HEAD", head=None)

# Indexed queries
context_pack = api.context(repo, "rollup_lines", budget=3000)
peers = api.related(repo, "rollup_lines", limit=10)
blast = api.impact(repo, base="HEAD", head=None)
top_churn = api.hotspots(repo, limit=10)
```

## Exit codes and error contracts

| Exit code | Meaning |
| --- | --- |
| `0` | Success. |
| `1` | Query-level issue (for example entity not found, ambiguous bare name, or verification finding). |
| `2` | Invalid CLI arguments or options. |
| `3` | Index missing, stale when auto-refresh is disabled, or incompatible schema (run `gita index --rebuild`). |

When `--json` is passed, errors return a structured object containing `status`, `error_code`, and `candidates` (for ambiguous name lookups) so scripts and agents can recover deterministically.
