# MCP server setup

`gita` ships a Model Context Protocol (MCP) server over `stdio` that exposes 6 read-only tools directly to coding agents. Every tool calls `gita.mcp.tools` in-process without shelling out to the CLI, returns compact plain text with 1-based head line numbers, and enforces an explicit token budget.

## Prerequisites

Install `gita-engine` (the `mcp` dependency is included by default):

```bash
pip install gita-engine
```

Or run without installing via `uvx gita-engine serve`.

Confirm that the server starts cleanly (press `Ctrl+C` to exit):

```bash
gita serve
```

You can target a specific repository with `-C /path/to/repo` or the `GITA_REPO` environment variable. Every MCP tool also accepts an optional `repo` parameter so one server instance can inspect multiple repositories.

## Automatic setup (`gita setup`)

Run one command inside your repository to register `gita` across detected clients (VS Code, Claude Code, Codex) and install non-destructive Git auto-index hooks (`post-commit`, `post-merge`, `post-checkout`):

```bash
# Register project MCP configs + install auto-index Git hooks
gita setup

# Also build the initial entity index immediately
gita setup --index

# Register user-level/global configs instead of project files
gita setup --global

# Target specific clients or configure via uvx
gita setup --client vscode,claude,codex --uvx

# Preview changes without touching any files
gita setup --dry-run

# Inspect current registrations, hooks, and index state
gita setup --status

# Remove gita entries and hook blocks cleanly (preserving other servers/hooks)
gita setup --uninstall
```

`gita setup` preserves all existing MCP servers, JSONC comments, TOML sections, and user Git hook scripts. If you prefer to configure a client manually, use the snippets below.

## VS Code (Copilot Chat / Agents)

Add `gita` to your workspace `.vscode/mcp.json` or your user-level MCP configuration:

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

If `gita` is installed inside a dedicated virtual environment that is not on your global `PATH`, point `command` to the full executable path (for example, `C:\Users\you\.gita\venv\Scripts\gita.exe` on Windows or `/Users/you/.gita/venv/bin/gita` on macOS/Linux).

## Claude Code

Register the server with the Claude CLI:

```bash
claude mcp add gita -- gita serve
```

Or add the server block directly to `.mcp.json` at the root of your project:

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

## Codex and other stdio MCP clients

Any client that supports standard `stdio` MCP servers uses the same invocation:

```toml
[mcp_servers.gita]
command = "gita"
args = ["serve"]
```

## Recommended agent workflow

When a coding agent connects to `gita`, the server sends built-in `SERVER_INSTRUCTIONS` describing how to combine the six tools without wasting turns:

1. Start change inspection with `gita_diff`. Formatting noise is stripped, interface changes are flagged, and code hunks carry 1-based head line numbers. If output is truncated, drill into one symbol or file with `gita_show` or `gita_diff(filter=...)`.
2. Before modifying an unfamiliar function, call `gita_context` once. That single call returns line-numbered source code, any uncommitted working-tree delta, churn and oscillation statistics, recent commits, and historically coupled siblings and tests under a default 1,800-token cap.
3. After finishing an edit or when reviewing a pull request, call `gita_impact` to check whether any historically co-changed code or test entity was left untouched.
4. Use `gita_related` to trace cross-file and cross-language co-change partners, and `gita_entity` for fast numbered source lookup (`entity=...`) or a file symbol outline (`path=...`).

## Read-only safety guarantees

All six MCP tools (`gita_diff`, `gita_show`, `gita_context`, `gita_impact`, `gita_related`, `gita_entity`) are strictly read-only. They never write to Git and never build or mutate `.git/gita/index.sqlite`. Run `gita index` (or install the optional Git hook with `gita index --install-hook`) from the CLI to build or update the local index.

Because every MCP response formats code as compact plain text with 1-based line numbers instead of verbose JSON envelopes, coding agents spend fewer context tokens per turn and rarely need follow-up `read_file` calls just to recover line coordinates.

See [MCP tools reference](../reference/mcp-tools.md) for the exact parameters and behavior of all 6 tools.
