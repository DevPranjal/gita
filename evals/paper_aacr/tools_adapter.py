"""Read-only PR review tools for AACR-Bench v2 (`git` baseline vs `git_gita` replacement).

Baseline (`git`, 9 tools):
  1. git_diff_stat
  2. git_diff
  3. read_file
  4. search_code
  5. list_files
  6. git_log
  7. git_show_commit
  8. git_blame
  9. submit_review

Treatment (`git_gita`, 10 tools):
  Replaces the 5 raw git diff/history tools (`git_diff_stat`, `git_diff`,
  `git_log`, `git_show_commit`, `git_blame`) with the 6 shipped compact
  plain-text `gita` MCP tools (`gita_diff`, `gita_show`, `gita_impact`,
  `gita_context`, `gita_related`, `gita_entity`) backed by the zero-leakage
  Schema v4 index, while keeping the exact same workspace tools (`read_file`,
  `search_code`, `list_files`, `submit_review`).
"""

from __future__ import annotations

import re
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

MAX_RAW_CHARS = 18_500
HIDDEN_BENCH_FILES = frozenset({".gita_bench_ready.json"})


def _require_indexed(result: dict[str, Any]) -> None:
    if not result.get("error") and result.get("engine") != "indexed":
        raise RuntimeError("Benchmark treatment requires the indexed engine; refusing a non-indexed result")
    for item in result.get("items") or ():
        _require_indexed(item)


def _clip(text: str, limit: int = MAX_RAW_CHARS) -> str:
    if len(text) <= limit:
        return text
    extra = len(text) - limit
    return text[:limit] + f"\n\n... [truncated {extra} characters; narrow your path, line range, or filter]"


def _safe_resolve(repo_dir: Path, rel_path: str) -> Path | None:
    clean = rel_path.replace("\\", "/").lstrip("/")
    if not clean or clean in HIDDEN_BENCH_FILES:
        return None
    parts = Path(clean).parts
    if any(p in (".git", "..") for p in parts):
        return None
    full = (repo_dir / clean).resolve()
    try:
        full.relative_to(repo_dir.resolve())
    except ValueError:
        return None
    return full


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
    submitted_comments: list[dict[str, Any]] | None = None

    def record(
        self,
        name: str,
        args: dict[str, Any],
        output: str,
        elapsed_ms: float,
        ok: bool,
        family: str,
        engine: str | None = None,
    ) -> str:
        toks = count_tokens(output)
        compact_args = {
            k: (v if not isinstance(v, str) or len(v) <= 240 else v[:240] + f"...({len(v)} chars)")
            for k, v in args.items()
        }
        self.calls.append(
            {
                "tool": name,
                "family": family,
                **({"engine": engine} if family == "gita" else {}),
                "args": compact_args,
                "ok": ok,
                "elapsed_ms": round(elapsed_ms, 1),
                "output_chars": len(output),
                "output_tokens": toks,
            }
        )
        return output


# ---- Shared base tool schemas ----


class GitDiffStatParams(BaseModel):
    path: str = Field(default="", description="Optional repo-relative path or directory filter.")


class GitDiffParams(BaseModel):
    path: str = Field(default="", description="Optional repo-relative file or directory path.")
    context_lines: int = Field(default=3, ge=0, le=10, description="Unified diff context lines.")
    offset_lines: int = Field(default=0, ge=0, description="0-based output line offset for paging large diffs.")
    max_lines: int = Field(default=400, ge=20, le=800, description="Max output lines to return.")


class ReadFileParams(BaseModel):
    path: str = Field(description="Repository-relative file path at PR HEAD.")
    start_line: int = Field(default=1, ge=1, description="1-based start line.")
    end_line: int = Field(default=200, ge=1, description="1-based end line (max 400 lines per call).")


class SearchCodeParams(BaseModel):
    pattern: str = Field(description="Regex or literal search pattern.")
    path: str = Field(default="", description="Optional subdirectory or file path to restrict search.")
    glob: str = Field(default="", description="Optional file glob (e.g. '*.py', '*.ts').")
    max_results: int = Field(default=40, ge=1, le=120, description="Maximum matching lines.")


class ListFilesParams(BaseModel):
    path: str = Field(default="", description="Optional directory path inside repo.")
    glob: str = Field(default="", description="Optional substring or glob filter on filenames.")
    limit: int = Field(default=120, ge=1, le=400, description="Max file paths to list.")


class GitLogParams(BaseModel):
    path: str = Field(default="", description="Optional file or directory path.")
    max_count: int = Field(default=15, ge=1, le=50, description="Max commits to show.")


class GitShowCommitParams(BaseModel):
    rev: str = Field(description="Commit SHA or ref (within PR history).")
    stat_only: bool = Field(default=False, description="If true, return commit message + diffstat only.")


class GitBlameParams(BaseModel):
    path: str = Field(description="Repository-relative file path.")
    start_line: int = Field(default=1, ge=1, description="1-based start line.")
    end_line: int = Field(default=80, ge=1, description="1-based end line (max 150 lines).")


class ReviewCommentInput(BaseModel):
    path: str = Field(description="Repository-relative file path (forward slashes, e.g. 'src/foo.py').")
    from_line: int = Field(ge=1, description="1-based starting line number in the PR head file (or diff line for deleted code).")
    to_line: int = Field(ge=1, description="1-based ending line number (>= from_line).")
    category: str = Field(
        default="Code Defect",
        description="One of: 'Code Defect', 'Security Vulnerability', 'Performance', 'Maintainability and Readability'.",
    )
    comment: str = Field(
        description="Clear, specific, actionable review comment explaining the concrete issue, why it fails or regresses, and how to fix it."
    )


class SubmitReviewParams(BaseModel):
    comments: list[ReviewCommentInput] = Field(
        description="Final deduplicated list of high-value review comments for this PR."
    )


# ---- Shipped 6-tool compact gita MCP schemas ----


class GitaDiffParams(BaseModel):
    base: str = Field(default="", description="Optional base revision (defaults to PR base SHA). Use '<sha>~1' with head='<sha>' to inspect a historical commit.")
    head: str = Field(default="", description="Optional head revision (defaults to PR head SHA).")
    filter: str = Field(default="", description="Narrow to entities or paths containing this substring.")
    interface_only: bool = Field(default=False, description="Show only interface/signature/visibility changes.")
    brief: bool = Field(default=False, description="Show entity summary without hunks.")
    intent: str = Field(default="", description="Optional focus query for ranking hunks.")
    budget: int = Field(default=4000, ge=500, le=4500, description="Token budget (max 4500; use filter or gita_show to drill into omitted entities).")


class GitaShowParams(BaseModel):
    entity: str = Field(description="Entity id (path::Symbol or bare symbol) or file path from gita_diff.")


class GitaImpactParams(BaseModel):
    limit: int = Field(default=20, ge=1, le=50, description="Max unmodified coupled targets.")
    min_co_changes: int = Field(default=2, ge=1, le=10, description="Minimum historical co-change count.")
    min_confidence: float = Field(default=0.25, ge=0.0, le=1.0, description="Minimum co-change confidence.")
    budget: int = Field(default=3500, ge=500, le=8000, description="Token budget.")


class GitaContextParams(BaseModel):
    entity: str = Field(description="Symbol id (e.g. 'path/file.py::Class::method' or unique symbol name).")
    history_limit: int = Field(default=4, ge=1, le=12, description="Max recent commits.")
    related_limit: int = Field(default=8, ge=1, le=20, description="Max co-changed siblings/tests.")
    include_source: bool = Field(default=True, description="Include 1-based line-numbered source.")
    include_patches: bool = Field(default=True, description="Include recent commit patches.")
    max_source_lines: int = Field(default=140, ge=20, le=300, description="Max source lines.")
    budget: int = Field(default=2000, ge=400, le=6000, description="Token budget.")


class GitaRelatedParams(BaseModel):
    entity: str = Field(description="Entity id or unique symbol name.")
    limit: int = Field(default=15, ge=1, le=40, description="Max co-changed partners.")
    min_co_changes: int = Field(default=1, ge=1, le=10, description="Minimum co-change count.")
    min_confidence: float = Field(default=0.0, ge=0.0, le=1.0, description="Minimum confidence.")


class GitaEntityParams(BaseModel):
    entity: str | None = Field(default=None, description="Single entity id to look up numbered source.")
    entities: list[str] | None = Field(default=None, description="Optional list of up to 5 entity ids to fetch numbered source in one call.")
    path: str | None = Field(default=None, description="Repo-relative file path to list all symbols with line ranges.")
    include_source: bool = Field(default=True, description="Include numbered source when entity/entities is set.")
    limit: int = Field(default=40, ge=1, le=100, description="Max entities when listing a file.")


def build_tools(
    *,
    arm: str,
    repo_dir: Path,
    base_sha: str,
    head_sha: str,
    audit: ToolAuditLog,
    max_tool_calls: int = 45,
) -> tuple[list[Any], list[str]]:
    """Build Copilot SDK tools for `git` or `git_gita` PR review arm."""
    repo_str = str(repo_dir)

    def _budget_exceeded(tool_name: str) -> str | None:
        if tool_name == "submit_review":
            return None
        non_submit = sum(1 for c in audit.calls if c["tool"] != "submit_review")
        if non_submit >= max_tool_calls:
            return (
                f"Tool-call budget ({max_tool_calls}) reached. "
                "Call `submit_review` now with your final high-value review comments."
            )
        return None

    @define_tool(
        name="git_diff_stat",
        description="Show file-level diffstat (`git diff --stat`) for this PR (base..head).",
    )
    def git_diff_stat(params: GitDiffStatParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("git_diff_stat"):
            return audit.record("git_diff_stat", params.model_dump(), msg, 0.0, False, "git")
        args = ["diff", "--stat", f"{base_sha}..{head_sha}"]
        if params.path.strip():
            args.extend(["--", params.path.strip()])
        ok, out = _run_git(repo_dir, *args)
        out = _clip(out or "(empty diff)")
        return audit.record("git_diff_stat", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "git")

    @define_tool(
        name="git_diff",
        description="Show raw unified diff (`git diff`) for this PR (base..head), optionally narrowed to one file or paginated.",
    )
    def git_diff(params: GitDiffParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("git_diff"):
            return audit.record("git_diff", params.model_dump(), msg, 0.0, False, "git")
        args = ["diff", f"-U{params.context_lines}", f"{base_sha}..{head_sha}"]
        if params.path.strip():
            args.extend(["--", params.path.strip()])
        ok, out = _run_git(repo_dir, *args, timeout=45)
        if ok:
            lines = out.splitlines()
            total = len(lines)
            start = min(params.offset_lines, total)
            end = min(start + params.max_lines, total)
            chunk = "\n".join(lines[start:end])
            if arm == "git_numbered":
                chunk = mcp_format.annotate_patch_lines(chunk)
            if end < total:
                chunk += f"\n\n... [showing lines {start + 1}-{end} of {total}; call git_diff(offset_lines={end}) or filter by path]"
            out = _clip(chunk or "(empty diff)")
        return audit.record("git_diff", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "git")

    @define_tool(
        name="read_file",
        description="Read a repository file at PR HEAD with 1-based line numbers.",
    )
    def read_file(params: ReadFileParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("read_file"):
            return audit.record("read_file", params.model_dump(), msg, 0.0, False, "read")
        target = _safe_resolve(repo_dir, params.path)
        if target is None or not target.is_file():
            out = f"error: file not found or disallowed: {params.path}"
            return audit.record("read_file", params.model_dump(), out, (time.perf_counter() - t0) * 1000, False, "read")
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            out = f"error: could not read {params.path}: {exc}"
            return audit.record("read_file", params.model_dump(), out, (time.perf_counter() - t0) * 1000, False, "read")
        lines = text.splitlines()
        total = len(lines)
        start = max(1, min(params.start_line, max(1, total)))
        end = min(total, max(start, min(params.end_line, start + 399)))
        numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        header = f"file: {params.path} (L{start}-L{end} of {total})\n"
        out = _clip(header + "\n".join(numbered))
        return audit.record("read_file", params.model_dump(), out, (time.perf_counter() - t0) * 1000, True, "read")

    @define_tool(
        name="search_code",
        description="Search repository source files at PR HEAD using git grep (regex supported).",
    )
    def search_code(params: SearchCodeParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("search_code"):
            return audit.record("search_code", params.model_dump(), msg, 0.0, False, "search")
        args = ["grep", "-n", "-E", "-I", "--max-count", "20", "-e", params.pattern]
        pathspec: list[str] = []
        if params.path.strip():
            pathspec.append(params.path.strip())
        if params.glob.strip():
            g = params.glob.strip()
            pathspec.append(f":(glob){g}" if not g.startswith(":(") else g)
        if pathspec:
            args.append("--")
            args.extend(pathspec)
        ok, out = _run_git(repo_dir, *args, timeout=30)
        if not ok and "exit code 1" in out:
            ok, out = True, "(no matches)"
        elif ok:
            lines = out.splitlines()
            if len(lines) > params.max_results:
                out = "\n".join(lines[: params.max_results]) + f"\n... [{len(lines) - params.max_results} more matches omitted]"
            out = _clip(out or "(no matches)")
        return audit.record("search_code", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "search")

    @define_tool(
        name="list_files",
        description="List tracked files in the repository at PR HEAD.",
    )
    def list_files(params: ListFilesParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("list_files"):
            return audit.record("list_files", params.model_dump(), msg, 0.0, False, "search")
        args = ["ls-files"]
        if params.path.strip():
            args.extend(["--", params.path.strip()])
        ok, out = _run_git(repo_dir, *args)
        if ok:
            files = [f for f in out.splitlines() if f and f not in HIDDEN_BENCH_FILES]
            if params.glob.strip():
                pat = params.glob.strip().lower()
                if "*" in pat or "?" in pat:
                    import fnmatch

                    files = [f for f in files if fnmatch.fnmatch(f.lower(), pat) or fnmatch.fnmatch(Path(f).name.lower(), pat)]
                else:
                    files = [f for f in files if pat in f.lower()]
            total = len(files)
            shown = files[: params.limit]
            out = "\n".join(shown)
            if total > len(shown):
                out += f"\n... [{total - len(shown)} more files]"
            out = _clip(out or "(no matching files)")
        return audit.record("list_files", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "search")

    @define_tool(
        name="git_log",
        description="Show recent commit history up to PR HEAD (optionally for a path).",
    )
    def git_log(params: GitLogParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("git_log"):
            return audit.record("git_log", params.model_dump(), msg, 0.0, False, "git_history")
        args = [
            "log",
            f"-n{params.max_count}",
            "--format=%h %ad %s",
            "--date=short",
            head_sha,
        ]
        if params.path.strip():
            args.extend(["--", params.path.strip()])
        ok, out = _run_git(repo_dir, *args)
        out = _clip(out or "(no commits)")
        return audit.record("git_log", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "git_history")

    @define_tool(
        name="git_show_commit",
        description="Inspect a specific historical commit (message, files changed, and optionally patch).",
    )
    def git_show_commit(params: GitShowCommitParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("git_show_commit"):
            return audit.record("git_show_commit", params.model_dump(), msg, 0.0, False, "git_history")
        args = ["show", "--stat" if params.stat_only else "--stat", params.rev]
        if not params.stat_only:
            args = ["show", "--stat", "-p", params.rev]
        ok, out = _run_git(repo_dir, *args)
        out = _clip(out)
        return audit.record("git_show_commit", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "git_history")

    @define_tool(
        name="git_blame",
        description="Show git blame annotations for a line range of a file at PR HEAD.",
    )
    def git_blame(params: GitBlameParams) -> str:
        t0 = time.perf_counter()
        if msg := _budget_exceeded("git_blame"):
            return audit.record("git_blame", params.model_dump(), msg, 0.0, False, "git_history")
        end = min(params.end_line, params.start_line + 149)
        ok, out = _run_git(repo_dir, "blame", "-s", f"-L{params.start_line},{end}", head_sha, "--", params.path)
        out = _clip(out)
        return audit.record("git_blame", params.model_dump(), out, (time.perf_counter() - t0) * 1000, ok, "git_history")

    @define_tool(
        name="submit_review",
        description="Submit your final, deduplicated list of high-value PR review comments. Call this once when your review is complete.",
    )
    def submit_review(params: SubmitReviewParams) -> str:
        t0 = time.perf_counter()
        cleaned: list[dict[str, Any]] = []
        for c in params.comments:
            p = c.path.strip().replace("\\", "/").lstrip("./")
            if not p or not c.comment.strip():
                continue
            fl = max(1, int(c.from_line))
            tl = max(fl, int(c.to_line))
            cleaned.append(
                {
                    "path": p,
                    "from_line": fl,
                    "to_line": tl,
                    "category": c.category.strip() or "Code Defect",
                    "note": c.comment.strip(),
                }
            )
        audit.submitted_comments = cleaned
        out = f"Recorded {len(cleaned)} review comment(s). You may now reply briefly to conclude."
        return audit.record("submit_review", {"count": len(cleaned)}, out, (time.perf_counter() - t0) * 1000, True, "submit")

    tools: list[Any] = [
        git_diff_stat,
        git_diff,
        read_file,
        search_code,
        list_files,
        git_log,
        git_show_commit,
        git_blame,
        submit_review,
    ]
    tool_names = [
        "git_diff_stat",
        "git_diff",
        "read_file",
        "search_code",
        "list_files",
        "git_log",
        "git_show_commit",
        "git_blame",
        "submit_review",
    ]

    if arm == "git_gita":

        @define_tool(
            name="gita_diff",
            description="Entity-level semantic diff for this PR (or any historical base..head commit): strips formatting noise, flags interface/signature changes and unmodified external callers, and returns 1-based head line-numbered hunks.",
        )
        def gita_diff(params: GitaDiffParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_diff"):
                return audit.record("gita_diff", params.model_dump(), msg, 0.0, False, "gita")
            eff_base = params.base.strip() or base_sha
            eff_head = params.head.strip() or head_sha
            try:
                res = gita_mcp.diff_tool(
                    repo_str,
                    base=eff_base,
                    head=eff_head,
                    budget=params.budget,
                    filter=params.filter,
                    interface_only=params.interface_only,
                    brief=params.brief,
                    intent=params.intent,
                    indexed=True,
                )
                _require_indexed(res)
                out = _clip(mcp_format.format_diff(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record("gita_diff", params.model_dump(), out, (time.perf_counter() - t0) * 1000,
                                ok, "gita", engine="indexed" if ok else None)

        @define_tool(
            name="gita_show",
            description="Exact 1-based line-numbered diff hunks for one entity, class, or file path in this PR.",
        )
        def gita_show(params: GitaShowParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_show"):
                return audit.record("gita_show", params.model_dump(), msg, 0.0, False, "gita")
            try:
                res = gita_mcp.show_tool(repo_str, params.entity, base=base_sha, head=head_sha, indexed=True)
                _require_indexed(res)
                out = _clip(mcp_format.format_show(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record("gita_show", params.model_dump(), out, (time.perf_counter() - t0) * 1000,
                                ok, "gita", engine="indexed" if ok else None)

        @define_tool(
            name="gita_impact",
            description="Find historically coupled live code and tests NOT modified in this PR (cross-file / repo-level blast radius).",
        )
        def gita_impact(params: GitaImpactParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_impact"):
                return audit.record("gita_impact", params.model_dump(), msg, 0.0, False, "gita")
            try:
                res = gita_mcp.impact_tool(
                    repo_str,
                    base=base_sha,
                    head=head_sha,
                    limit=params.limit,
                    min_co_changes=params.min_co_changes,
                    min_confidence=params.min_confidence,
                    budget=params.budget,
                )
                _require_indexed(res)
                out = _clip(mcp_format.format_impact(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record("gita_impact", params.model_dump(), out, (time.perf_counter() - t0) * 1000,
                                ok, "gita", engine="indexed" if ok else None)

        @define_tool(
            name="gita_context",
            description="One-shot symbol briefing: 1-based line-numbered source, churn risk, recent commits, and historically coupled siblings/tests.",
        )
        def gita_context(params: GitaContextParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_context"):
                return audit.record("gita_context", params.model_dump(), msg, 0.0, False, "gita")
            try:
                res = gita_mcp.context_tool(
                    repo_str,
                    params.entity,
                    at=head_sha,
                    history_limit=params.history_limit,
                    related_limit=params.related_limit,
                    include_source=params.include_source,
                    include_patches=params.include_patches,
                    include_worktree=False,
                    max_source_lines=params.max_source_lines,
                    budget=params.budget,
                )
                _require_indexed(res)
                out = _clip(mcp_format.format_context(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record("gita_context", params.model_dump(), out, (time.perf_counter() - t0) * 1000,
                                ok, "gita", engine="indexed" if ok else None)

        @define_tool(
            name="gita_related",
            description="Top historically co-changed functions, files, and tests for one symbol (survives renames).",
        )
        def gita_related(params: GitaRelatedParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_related"):
                return audit.record("gita_related", params.model_dump(), msg, 0.0, False, "gita")
            try:
                res = gita_mcp.related_tool(
                    repo_str,
                    params.entity,
                    at=head_sha,
                    limit=params.limit,
                    min_co_changes=params.min_co_changes,
                    min_confidence=params.min_confidence,
                )
                _require_indexed(res)
                out = _clip(mcp_format.format_related(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record("gita_related", params.model_dump(), out, (time.perf_counter() - t0) * 1000,
                                ok, "gita", engine="indexed" if ok else None)

        @define_tool(
            name="gita_entity",
            description="Fast 1-based numbered source lookup for one or more symbols (entity= or entities=[...]) OR full symbol outline with line spans for a file (path=).",
        )
        def gita_entity(params: GitaEntityParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_entity"):
                return audit.record("gita_entity", params.model_dump(), msg, 0.0, False, "gita")
            try:
                if params.entities:
                    res = gita_mcp.entity_tool(
                        repo_str,
                        entities=params.entities[:5],
                        at=head_sha,
                        include_source=params.include_source,
                        limit=params.limit,
                    )
                    _require_indexed(res)
                    out = _clip(mcp_format.format_entity(res, path=None))
                    items = res.get("items") if isinstance(res, dict) else None
                    ok = not bool(isinstance(res, dict) and res.get("error")) and (
                        not items or any(not (isinstance(x, dict) and x.get("error")) for x in items)
                    )
                else:
                    res = gita_mcp.entity_tool(
                        repo_str,
                        entity=params.entity,
                        path=params.path,
                        at=head_sha,
                        include_source=params.include_source,
                        limit=params.limit,
                    )
                    _require_indexed(res)
                    out = _clip(mcp_format.format_entity(res, path=params.path))
                    ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record("gita_entity", params.model_dump(), out, (time.perf_counter() - t0) * 1000,
                                ok, "gita", engine="indexed" if ok else None)

        # Replacement tool surface: gita replaces raw git diff & history tools (10 tools vs 9 baseline)
        tools = [
            gita_diff,
            gita_show,
            gita_impact,
            gita_context,
            gita_related,
            gita_entity,
            read_file,
            search_code,
            list_files,
            submit_review,
        ]
        tool_names = [
            "gita_diff",
            "gita_show",
            "gita_impact",
            "gita_context",
            "gita_related",
            "gita_entity",
            "read_file",
            "search_code",
            "list_files",
            "submit_review",
        ]
    elif arm == "gita_patch_only":

        @define_tool(
            name="gita_diff",
            description="Entity-scoped, noise-filtered semantic diff hunks for this PR with 1-based head line numbers (no headline/caller/commit summary).",
        )
        def gita_diff_patch_only(params: GitaDiffParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_diff"):
                return audit.record("gita_diff", params.model_dump(), msg, 0.0, False, "gita")
            eff_base = params.base.strip() or base_sha
            eff_head = params.head.strip() or head_sha
            try:
                res = gita_mcp.diff_tool(
                    repo_str,
                    base=eff_base,
                    head=eff_head,
                    budget=params.budget,
                    filter=params.filter,
                    interface_only=params.interface_only,
                    brief=False,
                    intent=params.intent,
                    patch=True,
                    indexed=True,
                )
                _require_indexed(res)
                out = _clip(mcp_format.format_diff(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record(
                "gita_diff",
                params.model_dump(),
                out,
                (time.perf_counter() - t0) * 1000,
                ok,
                "gita",
                engine="indexed" if ok else None,
            )

        @define_tool(
            name="gita_show",
            description="Exact 1-based line-numbered diff hunks for one entity, class, or file path in this PR.",
        )
        def gita_show_patch_only(params: GitaShowParams) -> str:
            t0 = time.perf_counter()
            if msg := _budget_exceeded("gita_show"):
                return audit.record("gita_show", params.model_dump(), msg, 0.0, False, "gita")
            try:
                res = gita_mcp.show_tool(repo_str, params.entity, base=base_sha, head=head_sha, indexed=True)
                _require_indexed(res)
                out = _clip(mcp_format.format_show(res))
                ok = not bool(isinstance(res, dict) and res.get("error"))
            except Exception as exc:
                out, ok = f"error: {exc}", False
            return audit.record(
                "gita_show",
                params.model_dump(),
                out,
                (time.perf_counter() - t0) * 1000,
                ok,
                "gita",
                engine="indexed" if ok else None,
            )

        tools = [
            gita_diff_patch_only,
            gita_show_patch_only,
            read_file,
            search_code,
            list_files,
            submit_review,
        ]
        tool_names = [
            "gita_diff",
            "gita_show",
            "read_file",
            "search_code",
            "list_files",
            "submit_review",
        ]

    return tools, tool_names


def extract_fallback_comments(response_text: str) -> list[dict[str, Any]]:
    """Fallback parser if an agent finishes with JSON in text instead of calling submit_review."""
    if not response_text:
        return []
    blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)```", response_text)
    candidates = blocks + [response_text]
    import json

    for cand in candidates:
        cand = cand.strip()
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        items = obj.get("comments") if isinstance(obj, dict) else (obj if isinstance(obj, list) else None)
        if not isinstance(items, list):
            continue
        cleaned: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or item.get("file") or "").strip().replace("\\", "/").lstrip("./")
            note = str(item.get("note") or item.get("comment") or "").strip()
            if not path or not note:
                continue
            fl = int(item.get("from_line") or item.get("line") or 1)
            tl = int(item.get("to_line") or fl)
            cleaned.append(
                {
                    "path": path,
                    "from_line": max(1, fl),
                    "to_line": max(max(1, fl), tl),
                    "category": str(item.get("category") or "Code Defect"),
                    "note": note,
                }
            )
        if cleaned:
            return cleaned
    return []
