"""MCP server exposing gita's 6 data-backed agent tools.

Thin by design: delegates to ``gita.mcp.tools`` and formats every response as
compact, 1-based line-numbered plain text via ``gita.mcp.format``.
"""

from __future__ import annotations

import os

from . import format as fmt
from . import tools

SERVER_INSTRUCTIONS = """\
gita gives you entity-level diffs, history, and co-change intelligence as compact, line-numbered text.

Reviewing a diff or PR:
- Start with gita_diff: strips formatting noise, flags interface changes, and includes line-numbered hunks. Pass base="HEAD", head=null for uncommitted work.
- If output is truncated, drill into one symbol or file with gita_show or gita_diff(filter=...).
- Run gita_impact to find historically coupled code and tests NOT yet edited in the diff.

Investigating or editing a symbol:
- Use gita_context for a one-shot briefing: line-numbered source, churn risk, recent commits, and coupled siblings/tests.
- Use gita_related for co-change partners across files and languages.
- Use gita_entity(entity=...) for fast numbered source lookup, or gita_entity(path=...) for a file symbol outline.

All line numbers are 1-based head-file coordinates. Co-change tools report historical evidence, not a static call graph.
"""


def _default_repo() -> str:
    return os.environ.get("GITA_REPO", ".")


def build_server(repo_path: str | None = None):
    """Construct the MCP server. Imported lazily so the CLI works without the SDK."""
    try:
        from mcp.server import MCPServer as _Server  # SDK 2.x
    except ImportError:  # pragma: no cover - depends on installed SDK generation
        try:
            from mcp.server.fastmcp import FastMCP as _Server  # SDK 1.x
        except ImportError as error:
            raise RuntimeError(
                "the MCP server requires the `mcp` package: "
                "pip install gita-engine"
            ) from error

    root = repo_path or _default_repo()
    server = _Server("gita", instructions=SERVER_INSTRUCTIONS)

    @server.tool()
    def gita_diff(base: str = tools.DEFAULT_BASE, head: str | None = tools.DEFAULT_HEAD,
                  budget: int = tools.DEFAULT_BUDGET, filter: str = "",
                  interface_only: bool = False, brief: bool = False,
                  intent: str = "", patch: bool = False, indexed: bool = True,
                  scope: str | None = None, repo: str = "") -> str:
        """Entity-level diff with noise filtered, interface changes flagged, and 1-based head line numbers.

        Pass base="HEAD", head=null for uncommitted work, or filter/intent to narrow large diffs.
        """
        if not indexed:
            raise ValueError("MCP queries require the indexed engine; run gita index first")
        res = tools.diff_tool(
            repo or root, base=base, head=head, budget=budget, filter=filter,
            interface_only=interface_only, brief=brief, intent=intent,
            patch=patch, indexed=indexed, scope=scope,
        )
        return fmt.format_diff(res)

    @server.tool()
    def gita_show(entity: str, base: str = tools.DEFAULT_BASE,
                  head: str | None = tools.DEFAULT_HEAD, scope: str | None = None,
                  repo: str = "") -> str:
        """Exact line-numbered diff hunks for one entity, container, or file path."""
        res = tools.show_tool(repo or root, entity, base=base, head=head, scope=scope, indexed=True)
        return fmt.format_show(res)

    @server.tool()
    def gita_context(entity: str, scope: str | None = None, at: str | None = None,
                     history_limit: int = 4, related_limit: int = 8,
                     include_source: bool = True, include_patches: bool = True,
                     include_worktree: bool = True, max_source_lines: int = 120,
                     max_patch_lines: int = 12, budget: int = 1800,
                     repo: str = "") -> str:
        """One-shot pre-edit briefing: numbered source, worktree delta, churn risk, recent commits, and coupled siblings/tests."""
        res = tools.context_tool(
            repo or root, entity, scope=scope, at=at,
            history_limit=history_limit, related_limit=related_limit,
            include_source=include_source, include_patches=include_patches,
            include_worktree=include_worktree, max_source_lines=max_source_lines,
            max_patch_lines=max_patch_lines, budget=budget,
        )
        return fmt.format_context(res)

    @server.tool()
    def gita_impact(base: str = "HEAD", head: str | None = None,
                    scope: str | None = None, limit: int = 20,
                    min_co_changes: int = 2, min_confidence: float = 0.3,
                    budget: int = tools.DEFAULT_BUDGET, repo: str = "") -> str:
        """Historically coupled live code and tests NOT yet modified in base..head or working tree."""
        res = tools.impact_tool(
            repo or root, base=base, head=head, scope=scope, limit=limit,
            min_co_changes=min_co_changes, min_confidence=min_confidence,
            budget=budget,
        )
        return fmt.format_impact(res)

    @server.tool()
    def gita_related(entity: str, scope: str | None = None, at: str | None = None,
                     limit: int = 15, min_co_changes: int = 1,
                     min_confidence: float = 0.0,
                     budget: int = tools.DEFAULT_BUDGET, repo: str = "") -> str:
        """Top historically co-changed functions, files, and tests for one entity (survives renames)."""
        res = tools.related_tool(
            repo or root, entity, scope=scope, at=at, limit=limit,
            min_co_changes=min_co_changes, min_confidence=min_confidence,
            budget=budget,
        )
        return fmt.format_related(res)

    @server.tool()
    def gita_entity(entity: str | None = None, path: str | None = None,
                    scope: str | None = None, at: str | None = None,
                    include_source: bool = True, limit: int = 30,
                    cursor: str | None = None, budget: int = tools.DEFAULT_BUDGET,
                    repo: str = "") -> str:
        """Look up one entity's numbered source (entity=) OR list all symbols in a file (path=)."""
        res = tools.entity_tool(
            repo or root, entity=entity, path=path, scope=scope, at=at,
            include_source=include_source, limit=limit, cursor=cursor,
            budget=budget,
        )
        return fmt.format_entity(res, path=path)

    return server


def serve(repo_path: str | None = None, transport: str = "stdio") -> int:
    build_server(repo_path).run(transport=transport)
    return 0
