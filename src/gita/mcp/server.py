"""MCP server exposing gita's context layers to agents.

Thin by design: every tool delegates to `gita.mcp.tools`, which is testable
without a transport. Requires the optional `mcp` extra.
"""

from __future__ import annotations

import os
from typing import Literal

from . import tools

SERVER_INSTRUCTIONS = """\
gita gives you structural entity diffs and history instead of raw line diffs.

Start with gita_diff: by default it returns headline, changed entities, and code
hunks in one call. If `truncated` is false, all material hunks are already shown
-- do not re-call gita_diff. When `truncated` is true, inspect `omitted` / `next`
and drill only where needed with gita_show (accepts entity ID, bare name, or file
path) or gita_diff(filter=...). Pass base="HEAD", head=null to inspect uncommitted
working-tree changes. `interface_only` selects potential interface changes.

Use gita_history with entity for one function, or base/head for a commit range.
Set indexed=true for persistent lineage or recorded range events (including
reverted edits; gita_diff compares net endpoints). History includes exact-source
patches within budget unless brief=true; inspect patch_status for omissions.

For indexed lookups, use gita_index(action="status") (explicit build/verify/gc
when needed), then gita_entity (one-shot identity, state, location, and exact
committed source by name, locator, eid1_/oeid1_, or occ1_ prefix; or pass path=
to list all indexed entities in a file). Reads never build an index and exclude
uncommitted work. Report partial coverage or ambiguity instead of guessing.
There is no caller graph, semantic equivalence proof, or merge-safety verdict.
"""


def _default_repo() -> str:
    return os.environ.get("GITA_REPO", ".")


def build_server(repo_path: str | None = None):
    """Construct the MCP server. Imported lazily so the CLI works without the SDK."""
    # Absolute import: this resolves to the SDK, not to the enclosing gita.mcp.
    try:
        from mcp.server import MCPServer as _Server  # SDK 2.x
    except ImportError:  # pragma: no cover - depends on installed SDK generation
        try:
            from mcp.server.fastmcp import FastMCP as _Server  # SDK 1.x
        except ImportError as error:
            raise RuntimeError(
                "the MCP server needs the optional dependency: "
                "pip install 'gita[mcp]'"
            ) from error

    root = repo_path or _default_repo()
    server = _Server("gita", instructions=SERVER_INSTRUCTIONS)

    @server.tool()
    def gita_diff(base: str = tools.DEFAULT_BASE, head: str | None = tools.DEFAULT_HEAD,
                  budget: int = tools.DEFAULT_BUDGET, filter: str = "",
                  interface_only: bool = False, repo: str = "", brief: bool = False,
                  intent: str = "", patch: bool = False, indexed: bool = False,
                  scope: str | None = None, generation: str | None = None) -> dict:
        """Context diff between two revisions: headline, changed entities, and code hunks.

        By default includes code hunks so a single call suffices when `truncated`
        is false. When `truncated` is true, use `omitted`/`next` with `gita_show`
        or `gita_diff(filter=...)` rather than re-calling with `brief=true`.
        Pass base="HEAD", head=null for uncommitted work. indexed=true compares
        net endpoints using persistent indexed identities (and overlays dirty
        working-tree files read-only when head=null); requires a built index.
        """
        return tools.diff_tool(repo or root, base=base, head=head, budget=budget,
                               filter=filter, interface_only=interface_only, brief=brief,
                               intent=intent, patch=patch, indexed=indexed, scope=scope,
                               generation=generation)

    @server.tool()
    def gita_show(entity: str, base: str = tools.DEFAULT_BASE,
                  head: str | None = tools.DEFAULT_HEAD, repo: str = "") -> dict:
        """Exact hunks for one entity, container, or file path."""
        return tools.show_tool(repo or root, entity, base=base, head=head)

    @server.tool()
    def gita_history(entity: str | None = None, base: str | None = None,
                     head: str | None = None, indexed: bool = False,
                     scope: str | None = None, generation: str | None = None,
                     at: str | None = None, order: Literal["newest", "oldest"] | None = None,
                     limit: int = 20, cursor: str | None = None, brief: bool = False,
                     budget: int = tools.DEFAULT_BUDGET, provenance: bool = False,
                     repo: str = "") -> dict:
        """Trace one entity, or supply base/head for changes throughout a commit range.

        indexed=true uses persistent evidence; indexed ranges are oldest-first.
        For indexed entity history use at, not base/head. Reads never build an
        index. Patches are included within budget unless brief=true. Boundary
        events include unaccepted `candidates` when leads were recorded.
        """
        return tools.history_tool(repo or root, entity=entity, base=base, head=head,
                                  indexed=indexed, scope=scope, generation=generation,
                                  at=at, order=order, limit=limit, cursor=cursor,
                                  brief=brief, budget=budget, provenance=provenance)

    @server.tool()
    def gita_entity(entity: str | None = None, path: str | None = None,
                    scope: str | None = None, generation: str | None = None,
                    at: str | None = None, historical: bool = False,
                    include_source: bool = True, limit: int = 20,
                    cursor: str | None = None, budget: int = tools.DEFAULT_BUDGET,
                    provenance: bool = False, repo: str = "") -> dict:
        """One-shot entity lookup (identity, state, location, exact committed source) or file outline.

        Pass `entity` (bare name, path::name locator, eid1_/oeid1_ prefix, or
        short occ1_ prefix) to inspect one entity, or pass `path` to list all
        indexed entities in a repository-relative file.
        """
        return tools.entity_tool(repo or root, entity=entity, path=path, scope=scope,
                                 generation=generation, at=at, historical=historical,
                                 include_source=include_source, limit=limit, cursor=cursor,
                                 budget=budget, provenance=provenance)

    @server.tool()
    def gita_index(action: Literal["status", "build", "verify", "gc"] = "status",
                   scope: str | None = None, ref: str | None = None, since: str | None = None,
                   rebuild: bool = False, workers: int | None = None,
                   parse_timeout: float | None = None, generation: str | None = None,
                   source_check: bool = False, budget: int = tools.DEFAULT_BUDGET,
                   provenance: bool = False, repo: str = "") -> dict:
        """Inspect index status, verify integrity, or explicitly build/update or collect a generation.

        Build/gc write local index storage, not Git. gc requires generation.
        verify runs read-only SQLite, record, and invariant checks (pass
        source_check=True to also verify against Git blobs).
        """
        return tools.index_tool(repo or root, action=action, scope=scope, ref=ref, since=since,
                                rebuild=rebuild, workers=workers, parse_timeout=parse_timeout,
                                generation=generation, source_check=source_check, budget=budget,
                                provenance=provenance)

    return server


def serve(repo_path: str | None = None, transport: str = "stdio") -> int:
    build_server(repo_path).run(transport=transport)
    return 0
