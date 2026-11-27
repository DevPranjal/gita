"""MCP server exposing gita's context layers to agents.

Thin by design: every tool delegates to `gita.mcp.tools`, which is testable
without a transport. Requires the optional `mcp` extra.
"""

from __future__ import annotations

import os
from typing import Any, Literal

from . import tools

SERVER_INSTRUCTIONS = """\
gita gives you context diffs instead of line diffs.

Start with gita_diff: by default it returns headline, changed entities, and code
hunks in one call. If `truncated` is false, all material hunks are already shown
-- do not re-call gita_diff (or switch to brief=true).
When `truncated` is true, inspect `omitted` / `next` and drill only where needed:
  gita_expand   children of a rolled-up container ("Parent (+4 nested)") or all
                changed entities in a file path
  gita_show     exact hunks for one entity (accepts entity ID, bare name, or file path)

gita_diff takes `filter` to restrict to entities or paths matching a term, and
`interface_only` to show just the changes that can break a caller. Pass
base="HEAD", head=null to any of gita_diff / gita_expand / gita_show to inspect
uncommitted working-tree changes. Both filters are exact; gita does not guess.

Use gita_history with entity for one function, or base/head for a commit range.
Set indexed=true for persistent lineage or recorded range events. History
includes exact-source patches within budget; brief=true skips source reads.
Inspect each event's patch_status: omitted_budget retains retrievable source
references; unavailable marks missing or non-UTF-8 source, never an empty edit.
Range events in gita_history include intermediate changes (including reverted
edits); gita_diff compares net endpoints (with indexed=true using persistent
indexed identities).

The indexed workflow is gita_index(action="status"), an explicit build if needed,
then gita_context (flagship one-shot pre-edit briefing: identity, source, live
working-tree delta, churn/oscillation risk, recent material history, and top
historically coupled siblings & tests in one <3,000-token call), gita_hotspots
(highest-churn, oscillatory, and risky entities across the repo), gita_entity
(identity, state and exact committed source), gita_history, gita_related
(historically co-changed entities/tests across files and languages), or
gita_impact (coupled live entities NOT yet edited in your working tree or PR
range). gita_id, gita_state, gita_source and gita_entities remain available for
targeted queries. gita_source, gita_entity, and gita_context accept short occ1_
prefixes as well as names/locators/EID prefixes. Indexed responses default to
compact envelopes; pass provenance=true for full cryptographic audit metadata.
Reads never build an index and exclude uncommitted work (except gita_diff with
indexed=true, head=null, gita_impact with head=null, and gita_context with
include_worktree=true, which overlay dirty working-tree files read-only). Keep
returned scopes, generations, occurrences and cursors together. Report partial
coverage or ambiguity instead of treating it as proof of absence. Use
budget/limit and continuation cursors; gita_source never silently truncates
source, while gita_context trims patches/source explicitly in its budget field.
gita_index build/gc mutate only the local index; action="verify" (with optional
source_check=true) audits integrity read-only. gita_related, gita_impact,
gita_hotspots, and gita_context report historical co-change and churn evidence
(not a static call graph); there is no caller graph, semantic equivalence proof,
or merge-safety verdict.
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
        is false. When `truncated` is true, use `omitted`/`next` with `gita_show`,
        `gita_expand`, or `gita_diff(filter=...)` rather than re-calling with
        `brief=true`. `filter` restricts to entities or paths matching a term;
        `interface_only` shows potential interface changes, not proven breakage.
        Pass base="HEAD", head=null for uncommitted work. indexed=true compares
        net endpoints using persistent indexed identities (and overlays
        dirty/untracked working-tree files read-only when head=null); requires a
        built index.
        """
        return tools.diff_tool(repo or root, base=base, head=head, budget=budget,
                               filter=filter, interface_only=interface_only, brief=brief,
                               intent=intent, patch=patch, indexed=indexed, scope=scope,
                               generation=generation)

    @server.tool()
    def gita_expand(entity: str, base: str = tools.DEFAULT_BASE,
                    head: str | None = tools.DEFAULT_HEAD,
                    budget: int = tools.DEFAULT_BUDGET, repo: str = "", intent: str = "") -> dict:
        """List changed descendants of a rolled-up container or changed entities in a file."""
        return tools.expand_tool(repo or root, entity, base=base, head=head,
                                 budget=budget, intent=intent)

    @server.tool()
    def gita_show(entity: str, base: str = tools.DEFAULT_BASE,
                  head: str | None = tools.DEFAULT_HEAD, repo: str = "") -> dict:
        """Exact hunks for one entity (accepts entity ID, bare name, or file path)."""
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
        For indexed entity history use at, not base/head. Keep returned cursor,
        scope and pinned range together. Reads never build an index.
        Patches are included within budget unless brief=true. patch_status
        reports omitted patches while source/destination references remain usable.
        Boundary events include unaccepted `candidates` when similarity or
        ambiguity leads were recorded.
        """
        return tools.history_tool(repo or root, entity=entity, base=base, head=head,
                                  indexed=indexed, scope=scope, generation=generation,
                                  at=at, order=order, limit=limit, cursor=cursor,
                                  brief=brief, budget=budget, provenance=provenance)

    @server.tool()
    def gita_id(entity: str, scope: str | None = None, generation: str | None = None,
                at: str | None = None, historical: bool = False, limit: int = 20,
                cursor: str | None = None, budget: int = tools.DEFAULT_BUDGET,
                provenance: bool = False, repo: str = "") -> dict:
        """Resolve a persistent entity identity; ambiguity returns candidates, never a guess."""
        return tools.id_tool(repo or root, entity, scope=scope, generation=generation, at=at,
                             historical=historical, limit=limit, cursor=cursor, budget=budget,
                             provenance=provenance)

    @server.tool()
    def gita_entity(entity: str, scope: str | None = None, generation: str | None = None,
                    at: str | None = None, historical: bool = False,
                    include_source: bool = True, limit: int = 20,
                    budget: int = tools.DEFAULT_BUDGET, provenance: bool = False,
                    repo: str = "") -> dict:
        """One-shot identity, lifecycle state, location, and exact committed source.

        Accepts a bare name, path::name locator, eid1_/oeid1_ prefix, or short
        occ1_ occurrence prefix. Returns candidates on ambiguity without guessing.
        """
        return tools.entity_tool(repo or root, entity, scope=scope, generation=generation,
                                 at=at, historical=historical, include_source=include_source,
                                 limit=limit, budget=budget, provenance=provenance)

    @server.tool()
    def gita_related(entity: str, scope: str | None = None, generation: str | None = None,
                     at: str | None = None, limit: int = 15, min_co_changes: int = 1,
                     min_confidence: float = 0.0, max_commit_entities: int = 50,
                     include_removed: bool = False, budget: int = tools.DEFAULT_BUDGET,
                     provenance: bool = False, repo: str = "") -> dict:
        """Top historically co-changed entities and tests for one resolved entity.

        Mined from the indexed entity event log (historical co-change, not a
        static call graph). Works across files and languages, skips bulk
        reformat commits, and resolves current names across renames.
        """
        return tools.related_tool(
            repo or root, entity, scope=scope, generation=generation, at=at,
            limit=limit, min_co_changes=min_co_changes,
            min_confidence=min_confidence, max_commit_entities=max_commit_entities,
            include_removed=include_removed, budget=budget, provenance=provenance,
        )

    @server.tool()
    def gita_impact(base: str = "HEAD", head: str | None = None,
                    scope: str | None = None, generation: str | None = None,
                    limit: int = 20, min_co_changes: int = 2,
                    min_confidence: float = 0.3, max_commit_entities: int = 50,
                    budget: int = tools.DEFAULT_BUDGET, provenance: bool = False,
                    repo: str = "") -> dict:
        """Historically coupled live entities NOT yet modified in base..head or worktree.

        Defaults to base="HEAD", head=null to inspect uncommitted working-tree
        edits; pass base and head (or base="main...HEAD") for a committed range.
        Reports historical co-change evidence with supporting commits (not a
        static call graph).
        """
        return tools.impact_tool(
            repo or root, base=base, head=head, scope=scope,
            generation=generation, limit=limit, min_co_changes=min_co_changes,
            min_confidence=min_confidence, max_commit_entities=max_commit_entities,
            budget=budget, provenance=provenance,
        )

    @server.tool()
    def gita_index(action: Literal["status", "build", "verify", "gc"] = "status",
                   scope: str | None = None, ref: str | None = None, since: str | None = None,
                   rebuild: bool = False, workers: int | None = None,
                   parse_timeout: float | None = None, generation: str | None = None,
                   source_check: bool = False, budget: int = tools.DEFAULT_BUDGET,
                   provenance: bool = False, repo: str = "") -> dict:
        """Inspect index status, verify integrity, or explicitly build/update or collect a generation.

        Build/gc write local index storage, not Git. gc requires generation.
        verify runs read-only SQLite, canonical payload/digest, and relational
        invariant checks (pass source_check=True to also verify against Git).
        """
        return tools.index_tool(repo or root, action=action, scope=scope, ref=ref, since=since,
                                rebuild=rebuild, workers=workers, parse_timeout=parse_timeout,
                                generation=generation, source_check=source_check, budget=budget,
                                provenance=provenance)

    @server.tool()
    def gita_state(eid: str, at: str | None = None, scope: str = "default",
                   generation: str | None = None, budget: int = tools.DEFAULT_BUDGET,
                   provenance: bool = False, repo: str = "") -> dict:
        """Get present/removed/absent/unknown state and source occurrence for a full EID."""
        return tools.state_tool(repo or root, eid, at=at, scope=scope,
                                generation=generation, budget=budget, provenance=provenance)

    @server.tool()
    def gita_source(occurrence: dict[str, Any] | str, at: str | None = None,
                    scope: str = "default", generation: str | None = None,
                    budget: int = tools.DEFAULT_BUDGET, provenance: bool = False,
                    repo: str = "") -> dict:
        """Get exact committed source from an occurrence object or short occ1_ prefix.

        Content is UTF-8 or base64 with explicit encoding; budget overflow is an
        error, never silently truncated source. Reuse the occurrence's scope.
        """
        return tools.source_tool(repo or root, occurrence, at=at, scope=scope,
                                 generation=generation, budget=budget, provenance=provenance)

    @server.tool()
    def gita_hotspots(scope: str | None = None, generation: str | None = None,
                      at: str | None = None, since: str | None = None,
                      limit: int = 20, path_filter: str | None = None,
                      category: str | None = None, include_removed: bool = False,
                      max_commit_entities: int = 50,
                      budget: int = tools.DEFAULT_BUDGET,
                      provenance: bool = False, repo: str = "") -> dict:
        """Rank repository entities by churn, recency, signature instability, and oscillations."""
        return tools.hotspots_tool(
            repo or root, scope=scope, generation=generation, at=at, since=since,
            limit=limit, path_filter=path_filter, category=category,
            include_removed=include_removed, max_commit_entities=max_commit_entities,
            budget=budget, provenance=provenance,
        )

    @server.tool()
    def gita_context(entity: str, scope: str | None = None,
                     generation: str | None = None, at: str | None = None,
                     history_limit: int = 5, related_limit: int = 8,
                     include_source: bool = True, include_patches: bool = True,
                     include_worktree: bool = True, max_source_lines: int = 160,
                     max_patch_lines: int = 30, max_commit_entities: int = 50,
                     budget: int = 3000, provenance: bool = False,
                     repo: str = "") -> dict:
        """Flagship one-shot pre-edit briefing for an entity (< 3,000 tokens default).

        Combines identity + source + live worktree delta + churn/oscillation risk
        + recent material history + top coupled siblings & tests in one call.
        """
        return tools.context_tool(
            repo or root, entity, scope=scope, generation=generation, at=at,
            history_limit=history_limit, related_limit=related_limit,
            include_source=include_source, include_patches=include_patches,
            include_worktree=include_worktree, max_source_lines=max_source_lines,
            max_patch_lines=max_patch_lines, max_commit_entities=max_commit_entities,
            budget=budget, provenance=provenance,
        )

    @server.tool()
    def gita_entities(path: str, at: str | None = None, scope: str = "default",
                      generation: str | None = None, limit: int = 20,
                      cursor: str | None = None, budget: int = tools.DEFAULT_BUDGET,
                      provenance: bool = False, repo: str = "") -> dict:
        """List indexed entities in a repository-relative file, with pinned pagination."""
        return tools.entities_tool(repo or root, path, at=at, scope=scope,
                                   generation=generation, limit=limit, cursor=cursor,
                                   budget=budget, provenance=provenance)

    return server


def serve(repo_path: str | None = None, transport: str = "stdio") -> int:
    build_server(repo_path).run(transport=transport)
    return 0
