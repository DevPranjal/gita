"""Paired Copilot SDK tool adapters for end-to-end SWE-bench Verified pass@1.

Both arms (`git` and `git_gita`) receive the exact same 10 editing, testing,
and git inspection tools operating on an isolated TaskSandbox (detached host
worktree at `base_commit` synced to an official SWE-bench Docker container):
  1. read_file
  2. edit_file
  3. create_file
  4. search_code
  5. list_files
  6. run_tests
  7. git_diff
  8. git_log
  9. git_show_commit
  10. git_blame

The `git_gita` treatment arm adds ONLY the exact 6 shipped compact plain-text
`gita` MCP tools (`gita_context`, `gita_related`, `gita_entity`, `gita_diff`,
`gita_show`, `gita_impact`) backed by the strictly leakage-free `base_commit`-
pinned Schema v4 index + live worktree overlay.
"""

from __future__ import annotations

import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from copilot import define_tool
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from gita.context import count_tokens
from gita.mcp import format as mcp_format
from gita.mcp import tools as gita_mcp

from docker_env import TaskSandbox

MAX_RAW_CHARS = 18_000


def _clip(text: str, limit: int = MAX_RAW_CHARS) -> str:
    if len(text) <= limit:
        return text
    extra = len(text) - limit
    return text[:limit] + f"\n\n... [truncated {extra} characters; narrow your path, line range, or test filter]"


def _run_git(cwd: Path, *args: str, timeout: int = 30) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, "error: git command timed out"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return False, f"error: {err or f'exit code {proc.returncode}'}"
    return True, proc.stdout


@dataclass
class ToolAuditLog:
    calls: list[dict[str, Any]] = field(default_factory=list)

    def record(
        self,
        name: str,
        args: dict[str, Any],
        output: str,
        elapsed_ms: float,
        ok: bool,
        family: str,
    ) -> str:
        toks = count_tokens(output)
        # Avoid storing giant file bodies inside audit log args
        compact_args = {
            k: (v if not isinstance(v, str) or len(v) <= 240 else v[:240] + f"...({len(v)} chars)")
            for k, v in args.items()
        }
        self.calls.append({
            "tool": name,
            "family": family,
            "args": compact_args,
            "ok": ok,
            "elapsed_ms": round(elapsed_ms, 1),
            "output_chars": len(output),
            "output_tokens": toks,
        })
        return output


# ---- Shared base tool parameter schemas ----

class ReadFileParams(BaseModel):
    path: str = Field(description="Repository-relative file path.")
    start_line: int = Field(default=1, ge=1, description="1-based start line.")
    end_line: int = Field(default=200, ge=1, description="1-based end line (max 400 lines per call).")


class EditFileParams(BaseModel):
    path: str = Field(description="Repository-relative path to an existing file to edit.")
    old_str: str = Field(description="Exact existing text to replace (must match uniquely in the file).")
    new_str: str = Field(description="Replacement text.")


class CreateFileParams(BaseModel):
    path: str = Field(description="Repository-relative path for a new file (or full overwrite of an existing file).")
    content: str = Field(description="Complete UTF-8 file contents.")


class SearchCodeParams(BaseModel):
    query: str = Field(description="Literal or regex search string (git grep over live working tree).")
    path_glob: str = Field(default="", description="Optional path prefix or glob, e.g. 'src/' or '*.py'.")
    fixed_strings: bool = Field(default=True, description="Treat query as a literal string rather than regex.")
    max_matches: int = Field(default=60, ge=1, le=150, description="Maximum matching lines to return.")


class ListFilesParams(BaseModel):
    path_prefix: str = Field(default="", description="Optional directory prefix to list under.")
    contains: str = Field(default="", description="Optional case-insensitive filename substring filter.")
    limit: int = Field(default=150, ge=1, le=400, description="Maximum paths to return.")


class RunTestsParams(BaseModel):
    command: str = Field(
        description=(
            "Shell command to run inside the repo's pre-configured test environment "
            "(e.g. 'pytest testing/test_foo.py -k bar', './tests/runtests.py app.test_mod', or 'python -c ...')."
        )
    )
    timeout_sec: int = Field(default=120, ge=5, le=240, description="Execution timeout in seconds.")


class GitDiffParams(BaseModel):
    path: str = Field(default="", description="Optional file or directory path to filter your current uncommitted diff.")
    stat_only: bool = Field(default=False, description="If true, return only --stat summary.")


class GitLogParams(BaseModel):
    path: str = Field(default="", description="Optional file or directory path to filter history.")
    grep: str = Field(default="", description="Optional commit message search string.")
    limit: int = Field(default=15, ge=1, le=50, description="Maximum commits to return.")
    stat: bool = Field(default=True, description="Include changed file stats per commit.")
    follow: bool = Field(default=False, description="Follow file renames (requires path).")


class GitShowCommitParams(BaseModel):
    commit: str = Field(description="Commit SHA (at or before the base snapshot) to inspect.")
    path: str = Field(default="", description="Optional path filter.")
    stat_only: bool = Field(default=False, description="If true, return commit message and --stat only.")


class GitBlameParams(BaseModel):
    path: str = Field(description="Repository-relative file path.")
    start_line: int = Field(default=1, ge=1, description="1-based start line.")
    end_line: int = Field(default=80, ge=1, description="1-based end line.")


# ---- Shipped 6-tool compact gita MCP parameter schemas ----

class GitaContextParams(BaseModel):
    entity: str = Field(description="Entity name or locator, e.g. 'path/to/file.py::func' or bare symbol name.")
    history_limit: int = Field(default=4, ge=1, le=12, description="Number of recent material commits to include.")
    related_limit: int = Field(default=8, ge=1, le=16, description="Number of historically co-changed siblings/tests.")
    budget: int = Field(default=1800, ge=500, le=4500, description="Token budget.")


class GitaRelatedParams(BaseModel):
    entity: str = Field(description="Entity name or locator.")
    limit: int = Field(default=12, ge=1, le=25, description="Maximum co-changed entities/tests to return.")


class GitaEntityParams(BaseModel):
    entity: str = Field(default="", description="Entity name or 'path::symbol' to inspect its line-numbered source.")
    path: str = Field(default="", description="Repository-relative file path to list all indexed symbols with line spans.")
    limit: int = Field(default=60, ge=1, le=200, description="Maximum symbols when listing by path.")


class GitaDiffParams(BaseModel):
    filter: str = Field(default="", description="Optional file path or symbol substring filter.")
    interface_only: bool = Field(default=False, description="Only show changes affecting signatures or public interfaces.")
    brief: bool = Field(default=False, description="Return compact entity summary without full code hunks.")
    intent: str = Field(default="", description="Optional focus terms to rank relevant entities first.")
    budget: int = Field(default=2400, ge=400, le=6000, description="Approximate token budget for the response.")


class GitaShowParams(BaseModel):
    entity: str = Field(description="Entity name or locator from your uncommitted changes, e.g. 'path/to/file.py::func'.")


class GitaImpactParams(BaseModel):
    limit: int = Field(default=15, ge=1, le=30, description="Maximum coupled unmodified entities/tests to return.")
    min_co_changes: int = Field(default=2, ge=1, le=10, description="Minimum historical co-changes.")
    min_confidence: float = Field(default=0.25, ge=0.0, le=1.0, description="Minimum co-change confidence.")


def _format_gita(payload: dict[str, Any], formatter) -> tuple[bool, str]:
    ok = not bool(payload.get("error"))
    return ok, _clip(formatter(payload))


def build_tools(
    *,
    arm: str,
    sandbox: TaskSandbox,
    base_commit: str,
    scope: str | None,
    audit: ToolAuditLog,
    max_tool_calls: int = 80,
) -> tuple[list[Any], list[str]]:
    """Construct the exact Copilot SDK tool list and allowed-tool-names list."""
    wt = sandbox.worktree_dir
    wt_str = str(wt)
    tools: list[Any] = []

    def _budget_exceeded(tool_name: str, args: dict[str, Any], family: str) -> str | None:
        if len(audit.calls) >= max_tool_calls:
            msg = (
                f"error: tool call limit ({max_tool_calls}) reached; "
                "stop exploring and provide your final summary now."
            )
            return audit.record(tool_name, args, msg, 0.0, False, family)
        return None

    # ---- 1. Shared base tools (identical across git and git_gita arms) ----

    @define_tool(description="Read a line range from a file in the live working tree with 1-based line numbers.")
    def read_file(params: ReadFileParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("read_file", params.model_dump(), "base"):
            return hit
        try:
            text = sandbox.read_file_text(params.path)
        except Exception as exc:
            return audit.record("read_file", params.model_dump(), f"error: {exc}", (time.perf_counter() - t0) * 1000, False, "base")
        lines = text.splitlines()
        total = len(lines)
        start = max(1, params.start_line)
        end = min(total, max(start, min(params.end_line, start + 399)))
        body = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
        header = f"# {params.path.strip().lstrip('./')} (lines {start}-{end} of {total})\n"
        return audit.record("read_file", params.model_dump(), _clip(header + body), (time.perf_counter() - t0) * 1000, True, "base")
    tools.append(read_file)

    @define_tool(description="Apply an exact unique string replacement edit to an existing file. Include enough surrounding lines in old_str so it matches exactly once.")
    def edit_file(params: EditFileParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("edit_file", params.model_dump(), "base"):
            return hit
        try:
            text = sandbox.read_file_text(params.path).replace("\r\n", "\n")
        except Exception as exc:
            return audit.record("edit_file", params.model_dump(), f"error: {exc}", (time.perf_counter() - t0) * 1000, False, "base")
        old_norm = params.old_str.replace("\r\n", "\n")
        new_norm = params.new_str.replace("\r\n", "\n")
        if not old_norm:
            return audit.record("edit_file", params.model_dump(), "error: old_str must be non-empty", (time.perf_counter() - t0) * 1000, False, "base")
        count = text.count(old_norm)
        if count == 0:
            return audit.record("edit_file", params.model_dump(), f"error: old_str not found in {params.path}", (time.perf_counter() - t0) * 1000, False, "base")
        if count > 1:
            return audit.record("edit_file", params.model_dump(), f"error: old_str matched {count} times in {params.path}; include more surrounding context", (time.perf_counter() - t0) * 1000, False, "base")
        updated = text.replace(old_norm, new_norm, 1)
        try:
            sandbox.write_file(params.path, updated)
        except Exception as exc:
            return audit.record("edit_file", params.model_dump(), f"error: {exc}", (time.perf_counter() - t0) * 1000, False, "base")
        msg = f"ok: updated {params.path} ({len(old_norm.splitlines())} -> {len(new_norm.splitlines())} lines)"
        return audit.record("edit_file", params.model_dump(), msg, (time.perf_counter() - t0) * 1000, True, "base")
    tools.append(edit_file)

    @define_tool(description="Create a new file or replace the entire contents of a file inside the repository.")
    def create_file(params: CreateFileParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("create_file", params.model_dump(), "base"):
            return hit
        try:
            sandbox.write_file(params.path, params.content)
        except Exception as exc:
            return audit.record("create_file", params.model_dump(), f"error: {exc}", (time.perf_counter() - t0) * 1000, False, "base")
        msg = f"ok: wrote {params.path} ({len(params.content.splitlines())} lines)"
        return audit.record("create_file", params.model_dump(), msg, (time.perf_counter() - t0) * 1000, True, "base")
    tools.append(create_file)

    @define_tool(description="Search code across the live working tree using git grep.")
    def search_code(params: SearchCodeParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("search_code", params.model_dump(), "base"):
            return hit
        cmd = ["grep", "-n", "-I", "--untracked"]
        if params.fixed_strings:
            cmd.append("-F")
        cmd.extend(["-e", params.query])
        if params.path_glob.strip():
            cmd.extend(["--", params.path_glob.strip()])
        ok, out = _run_git(wt, *cmd)
        if not ok and "exit code 1" in out:
            return audit.record("search_code", params.model_dump(), "(no matches)", (time.perf_counter() - t0) * 1000, True, "base")
        if ok:
            lines = out.splitlines()
            shown = lines[:params.max_matches]
            suffix = f"\n... ({len(lines) - len(shown)} more matches omitted)" if len(lines) > len(shown) else ""
            out = "\n".join(shown) + suffix
        return audit.record("search_code", params.model_dump(), _clip(out), (time.perf_counter() - t0) * 1000, ok, "base")
    tools.append(search_code)

    @define_tool(description="List file paths in the repository working tree, optionally filtered by directory prefix or substring.")
    def list_files(params: ListFilesParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("list_files", params.model_dump(), "base"):
            return hit
        cmd = ["ls-files", "--cached", "--others", "--exclude-standard"]
        if params.path_prefix.strip():
            cmd.extend(["--", params.path_prefix.strip()])
        ok, out = _run_git(wt, *cmd)
        if ok:
            paths = sorted(set(p for p in out.splitlines() if p))
            if params.contains.strip():
                needle = params.contains.strip().lower()
                paths = [p for p in paths if needle in p.lower()]
            shown = paths[:params.limit]
            suffix = f"\n... ({len(paths) - len(shown)} more files omitted)" if len(paths) > len(shown) else ""
            out = "\n".join(shown) + suffix if shown else "(no matching files)"
        return audit.record("list_files", params.model_dump(), _clip(out), (time.perf_counter() - t0) * 1000, ok, "base")
    tools.append(list_files)

    @define_tool(description="Run targeted tests or reproduction commands inside the repository's pre-configured test container.")
    def run_tests(params: RunTestsParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("run_tests", params.model_dump(), "base"):
            return hit
        rc, out, timed_out = sandbox.run_in_container(params.command, timeout_sec=params.timeout_sec)
        status_hdr = f"exit_code={rc}" + (" (TIMED OUT)" if timed_out else "")
        body = f"{status_hdr}\n{out.strip()}" if out.strip() else status_hdr
        return audit.record("run_tests", params.model_dump(), _clip(body), (time.perf_counter() - t0) * 1000, (rc == 0 and not timed_out), "base")
    tools.append(run_tests)

    @define_tool(description="Show your current uncommitted git diff against the base commit.")
    def git_diff(params: GitDiffParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("git_diff", params.model_dump(), "git"):
            return hit
        cmd = ["-c", "core.fileMode=false", "diff", "HEAD"]
        if params.stat_only:
            cmd.append("--stat")
        if params.path.strip():
            cmd.extend(["--", params.path.strip()])
        ok, out = _run_git(wt, *cmd)
        if ok and not out.strip():
            out = "(no uncommitted changes)"
        return audit.record("git_diff", params.model_dump(), _clip(out), (time.perf_counter() - t0) * 1000, ok, "git")
    tools.append(git_diff)

    @define_tool(description="Show recent git commit history up to the base snapshot, optionally filtered by path or commit message.")
    def git_log(params: GitLogParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("git_log", params.model_dump(), "git"):
            return hit
        cmd = ["log", base_commit, f"-n{params.limit}", "--date=short", "--format=%h %ad %s"]
        if params.stat:
            cmd.append("--stat")
        if params.grep.strip():
            cmd.append(f"--grep={params.grep.strip()}")
        if params.follow and params.path.strip():
            cmd.append("--follow")
        if params.path.strip():
            cmd.extend(["--", params.path.strip()])
        ok, out = _run_git(wt, *cmd)
        if ok and not out.strip():
            out = "(no matching commits)"
        return audit.record("git_log", params.model_dump(), _clip(out), (time.perf_counter() - t0) * 1000, ok, "git")
    tools.append(git_log)

    @define_tool(description="Inspect a historical commit at or before the base snapshot (git show).")
    def git_show_commit(params: GitShowCommitParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("git_show_commit", params.model_dump(), "git"):
            return hit
        ok_anc, _ = _run_git(wt, "merge-base", "--is-ancestor", params.commit.strip(), base_commit)
        if not ok_anc:
            msg = f"error: commit '{params.commit}' is not an ancestor of base snapshot {base_commit[:10]}"
            return audit.record("git_show_commit", params.model_dump(), msg, (time.perf_counter() - t0) * 1000, False, "git")
        cmd = ["show", "--stat" if params.stat_only else "--patch", params.commit.strip()]
        if params.path.strip():
            cmd.extend(["--", params.path.strip()])
        ok, out = _run_git(wt, *cmd)
        return audit.record("git_show_commit", params.model_dump(), _clip(out), (time.perf_counter() - t0) * 1000, ok, "git")
    tools.append(git_show_commit)

    @define_tool(description="Show git blame annotations for a line range of a file at the base snapshot.")
    def git_blame(params: GitBlameParams) -> str:
        t0 = time.perf_counter()
        if hit := _budget_exceeded("git_blame", params.model_dump(), "git"):
            return hit
        end = min(params.end_line, params.start_line + 120)
        ok, out = _run_git(wt, "blame", "-L", f"{params.start_line},{end}", base_commit, "--", params.path.strip())
        return audit.record("git_blame", params.model_dump(), _clip(out), (time.perf_counter() - t0) * 1000, ok, "git")
    tools.append(git_blame)

    # ---- 2. Shipped 6-tool compact plain-text gita MCP surface (treatment arm only) ----
    if arm == "git_gita":
        assert scope is not None, "scope is required for git_gita arm"

        @define_tool(description="One-shot pre-edit briefing for an entity: line-numbered source, recent commits, churn risk, and historically co-changed siblings/tests.")
        def gita_context(params: GitaContextParams) -> str:
            t0 = time.perf_counter()
            if hit := _budget_exceeded("gita_context", params.model_dump(), "gita"):
                return hit
            res = gita_mcp.context_tool(
                wt_str,
                params.entity,
                scope=scope,
                at=base_commit,
                history_limit=params.history_limit,
                related_limit=params.related_limit,
                max_source_lines=120,
                max_patch_lines=12,
                include_source=True,
                include_patches=True,
                include_worktree=True,
                budget=params.budget,
            )
            ok, text = _format_gita(res, mcp_format.format_context)
            return audit.record("gita_context", params.model_dump(), text, (time.perf_counter() - t0) * 1000, ok, "gita")
        tools.append(gita_context)

        @define_tool(description="Find historically co-changed functions, sibling files, and tests for an entity (mined from commit history, survives renames).")
        def gita_related(params: GitaRelatedParams) -> str:
            t0 = time.perf_counter()
            if hit := _budget_exceeded("gita_related", params.model_dump(), "gita"):
                return hit
            res = gita_mcp.related_tool(
                wt_str,
                params.entity,
                scope=scope,
                at=base_commit,
                limit=params.limit,
            )
            ok, text = _format_gita(res, mcp_format.format_related)
            return audit.record("gita_related", params.model_dump(), text, (time.perf_counter() - t0) * 1000, ok, "gita")
        tools.append(gita_related)

        @define_tool(description="Look up one entity's line-numbered source (entity='path::symbol' or name), or outline all indexed symbols in a file with line spans (path='file.py').")
        def gita_entity(params: GitaEntityParams) -> str:
            t0 = time.perf_counter()
            if hit := _budget_exceeded("gita_entity", params.model_dump(), "gita"):
                return hit
            res = gita_mcp.entity_tool(
                wt_str,
                params.entity.strip() or None,
                path=params.path.strip().lstrip("./") or None,
                scope=scope,
                at=base_commit,
                include_source=True,
                limit=params.limit,
            )
            ok, text = _format_gita(res, mcp_format.format_entity)
            return audit.record("gita_entity", params.model_dump(), text, (time.perf_counter() - t0) * 1000, ok, "gita")
        tools.append(gita_entity)

        @define_tool(description="Compact entity-level diff of your uncommitted edits against base commit with 1-based line numbers and interface-change flags.")
        def gita_diff(params: GitaDiffParams) -> str:
            t0 = time.perf_counter()
            if hit := _budget_exceeded("gita_diff", params.model_dump(), "gita"):
                return hit
            res = gita_mcp.diff_tool(
                wt_str,
                base=base_commit,
                head=None,
                budget=params.budget,
                filter=params.filter,
                interface_only=params.interface_only,
                brief=params.brief,
                intent=params.intent,
                indexed=True,
            )
            ok, text = _format_gita(res, mcp_format.format_diff)
            return audit.record("gita_diff", params.model_dump(), text, (time.perf_counter() - t0) * 1000, ok, "gita")
        tools.append(gita_diff)

        @define_tool(description="Show exact 1-based line-numbered hunks for one changed entity in your uncommitted edits.")
        def gita_show(params: GitaShowParams) -> str:
            t0 = time.perf_counter()
            if hit := _budget_exceeded("gita_show", params.model_dump(), "gita"):
                return hit
            res = gita_mcp.show_tool(
                wt_str,
                params.entity,
                base=base_commit,
                head=None,
                indexed=True,
            )
            ok, text = _format_gita(res, mcp_format.format_show)
            return audit.record("gita_show", params.model_dump(), text, (time.perf_counter() - t0) * 1000, ok, "gita")
        tools.append(gita_show)

        @define_tool(description="Find historically coupled files, functions, or tests NOT YET modified by your current uncommitted patch (pre-edit coupling check).")
        def gita_impact(params: GitaImpactParams) -> str:
            t0 = time.perf_counter()
            if hit := _budget_exceeded("gita_impact", params.model_dump(), "gita"):
                return hit
            res = gita_mcp.impact_tool(
                wt_str,
                base="HEAD",
                head=None,
                scope=scope,
                limit=params.limit,
                min_co_changes=params.min_co_changes,
                min_confidence=params.min_confidence,
            )
            ok, text = _format_gita(res, mcp_format.format_impact)
            return audit.record("gita_impact", params.model_dump(), text, (time.perf_counter() - t0) * 1000, ok, "gita")
        tools.append(gita_impact)

    tool_names = [t.name for t in tools]
    return tools, tool_names
