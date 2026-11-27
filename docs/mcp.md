# Connect an AI agent (MCP)

`gita` ships with a local Model Context Protocol (MCP) server over stdio. Coding agents can inspect structural diffs, read entity history, check blast radius, and fetch bounded context packs without dumping full files or raw `git diff` output into their context window.

## Setup

Start the server through your MCP client using `gita serve`.

### VS Code (`.vscode/mcp.json`)

```json
{
  "servers": {
    "gita": {
      "type": "stdio",
      "command": "gita",
      "args": ["serve"]
    }
  }
}
```

### Claude Desktop or Cursor

```json
{
  "mcpServers": {
    "gita": {
      "command": "gita",
      "args": ["serve"]
    }
  }
}
```

If `gita` is installed inside a virtual environment, point `"command"` at the full path to the `gita` executable inside that environment (for example `.venv/bin/gita` on macOS/Linux or `.venv\\Scripts\\gita.exe` on Windows).

## Tools agents use most

The server exposes 14 tools. These six handle almost every review and editing task:

| Tool | When an agent should call it |
| --- | --- |
| `gita_diff` | Understand what changed between two commits or in a PR without formatting noise. |
| `gita_show` | Inspect exact hunks for one named entity from a diff. |
| `gita_context` | Get a complete pre-edit briefing for one entity (source, recent diffs, coupled peers, churn, live working-tree status) in one call. |
| `gita_related` | Find entities that historically change together with a target, with commit hashes as proof. |
| `gita_impact` | Estimate the historical blast radius of current uncommitted edits or a branch diff. |
| `gita_hotspots` | Spot high-churn or oscillating entities before refactoring. |

See the [full reference](reference.md) for all 14 tool names and parameters.

## Recommended agent workflow

1. **Orient:** Call `gita_diff` to see which named entities changed.
2. **Prepare before editing:** Call `gita_context` on the function you plan to touch. It replaces separate file reads, `git log`, and co-change searches with one bounded payload.
3. **Check blast radius before committing:** Call `gita_impact` on the working tree to see coupled peers or tests that have not been updated yet.

## Default revision behavior

Pay attention to one small difference in defaults:

- `gita_diff`, `gita_show`, and `gita_expand` default to `base="HEAD^"`, `head="HEAD"` (the latest commit). Pass `base="HEAD"` and `head=null` to inspect uncommitted working-tree edits.
- `gita_impact` defaults to `base="HEAD"`, `head=null` (uncommitted working-tree edits).

## Freshness

When the local index exists and `HEAD` has moved forward, indexed MCP tools refresh the index automatically before answering unless you explicitly opt out. If an index has never been built for a repository, run `gita index` once (or let the agent call `gita_index` with `action="build"`).
