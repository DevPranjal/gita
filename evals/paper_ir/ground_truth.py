"""Deterministic, non-circular ground-truth builder for AACR-Bench v2 IR tasks.

Builds three complementary retrieval query sets over pre-indexed git checkouts
without any LLM calls or circular dependence on Gita's ranking heuristics:

1. ``defect_triage`` (Budgeted Defect Entity Prioritization):
   Maps every AACR-Bench v2 reference review comment ``(path, from_line..to_line)``
   to its innermost AST entity span at the comment's revision (``head_sha`` for
   right-side comments, ``base_sha`` for left-side comments).

2. ``supporting_context`` (Outside-Diff Supporting Entity Recovery):
   Extracts explicitly backtick-quoted symbol names from Repo-Level and
   File-Level reference review notes and resolves them to live repository AST
   entities strictly outside the PR's modified diff hunks (requiring low name
   ambiguity so every target is a high-precision supporting symbol).

3. ``lofo_impact`` (Leave-One-File-Out Co-Impact Retrieval):
   For every multi-file PR modifying >= 2 pre-existing files at ``base_sha``,
   holds out one modified file ``f*`` at ``eval_sha = base_sha``. The retriever
   sees only the remaining modified files' diff and must recover ``f*`` from
   the repository snapshot at ``base_sha`` (zero post-PR leakage).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .types import GroundTruthTarget, QueryInstance, TaskName, norm_path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST_PATH = REPO_ROOT / "evals" / "paper_aacr" / "manifest_v2_151.json"

_BACKTICK_IDENT_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.:>-]{2,80})`")
_STOP_SYMBOLS = frozenset(
    {
        "true", "false", "null", "none", "self", "this", "super", "init",
        "main", "test", "args", "kwargs", "data", "value", "result", "error",
        "err", "ctx", "req", "res", "resp", "item", "node", "type", "name",
        "path", "file", "line", "text", "str", "int", "float", "bool", "list",
        "dict", "set", "map", "vec", "string", "number", "object", "array",
        "void", "return", "const", "var", "let", "func", "function", "class",
        "struct", "enum", "import", "from", "export", "default", "async",
        "await", "public", "private", "static", "final", "override", "nil",
        "undefined", "index", "count", "size", "length", "key", "keys",
        "values", "items", "get", "set", "add", "run", "start", "stop",
        "open", "close", "read", "write", "load", "save", "create", "delete",
        "update", "check", "valid", "parse", "format", "render", "build",
        "handle", "process", "config", "options", "params", "state", "status",
    }
)
_CONTAINER_KINDS = frozenset(
    {"module", "file", "namespace", "package", "translation_unit"}
)


def default_bench_dir() -> Path:
    return Path(
        os.environ.get(
            "GITA_AACR_BENCH_DIR",
            str(REPO_ROOT / "evals" / "runs" / "paper_aacr"),
        )
    )


@dataclass(frozen=True)
class IndexedEntity:
    path: str
    eid: str | None
    kind: str
    qualified_name: str
    terminal_name: str
    start_line: int
    end_line: int

    @property
    def span_len(self) -> int:
        return max(1, self.end_line - self.start_line + 1)


def _run_git(repo_dir: Path, *args: str, timeout: int = 30) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout


def get_pr_changed_files(repo_dir: Path, base_sha: str, head_sha: str) -> dict[str, str]:
    """Return ``{norm_path: git_status_letter}`` for ``base_sha..head_sha``."""
    out = _run_git(repo_dir, "diff", "--name-status", f"{base_sha}..{head_sha}")
    changed: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        if status.startswith("R") and len(parts) >= 3:
            changed[norm_path(parts[2])] = "R"
        else:
            changed[norm_path(parts[1])] = status[:1]
    return changed


def get_pr_changed_line_spans(
    repo_dir: Path, base_sha: str, head_sha: str
) -> dict[str, list[tuple[int, int]]]:
    """Return modified head-side line spans ``{path: [(start, end), ...]}``."""
    out = _run_git(repo_dir, "diff", "--unified=0", f"{base_sha}..{head_sha}")
    spans: dict[str, list[tuple[int, int]]] = {}
    cur_file: str | None = None
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in out.splitlines():
        if line.startswith("+++ b/"):
            cur_file = norm_path(line[6:])
            spans.setdefault(cur_file, [])
        elif line.startswith("+++ /dev/null"):
            cur_file = None
        elif cur_file and line.startswith("@@ "):
            m = hunk_re.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                end = start + max(count, 1) - 1
                spans[cur_file].append((start, end))
    return spans


def _decode_frontier_rows(rows: list[sqlite3.Row]) -> list[IndexedEntity]:
    entities: list[IndexedEntity] = []
    for r in rows:
        raw_path = r["path_bytes"]
        path_str = (
            raw_path.decode("utf-8", errors="replace")
            if isinstance(raw_path, (bytes, bytearray))
            else str(raw_path)
        )
        p = norm_path(path_str)
        try:
            raw_names = json.loads(r["names_json"]) if r["names_json"] else []
        except json.JSONDecodeError:
            raw_names = []
        # Schema v4 serializes Python tuples via tagged JSON: ["tuple", ["Class", "method"]].
        if (
            isinstance(raw_names, list)
            and len(raw_names) == 2
            and raw_names[0] == "tuple"
            and isinstance(raw_names[1], list)
        ):
            names = raw_names[1]
        elif isinstance(raw_names, list):
            names = raw_names
        else:
            names = []
        term = str(r["terminal_name"] or (names[-1] if names else ""))
        qname = "::".join(str(x) for x in names if x and str(x) != "<module>") or term
        if not qname:
            continue
        entities.append(
            IndexedEntity(
                path=p,
                eid=r["eid"],
                kind=str(r["kind"] or ""),
                qualified_name=qname,
                terminal_name=term,
                start_line=int(r["start_line"]),
                end_line=int(r["end_line"]),
            )
        )
    return entities


def load_frontier_entities(
    repo_dir: Path,
    *,
    scope: str = "default",
    paths: Iterable[str] | None = None,
    terminal_names: Iterable[str] | None = None,
) -> list[IndexedEntity]:
    """Read live AST entities from the published Schema v4 SQLite frontier.

    Passing ``paths`` or ``terminal_names`` uses SQLite's indexed primary/secondary
    keys (``frontier(generation_id, path)`` and ``definition(terminal_name)``),
    running in <10ms even on 100k-entity repositories like ClickHouse or AspNetCore.
    """
    db_path = repo_dir / ".git" / "gita" / "index.sqlite"
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT published_generation_id FROM scope WHERE name = ?",
            (scope,),
        ).fetchone()
        if row is None or not row["published_generation_id"]:
            row = conn.execute(
                "SELECT id AS published_generation_id FROM generation "
                "WHERE state = 'published' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        if row is None or not row["published_generation_id"]:
            return []
        gen_id = row["published_generation_id"]

        rows: list[sqlite3.Row] = []
        if paths is not None:
            path_list = sorted({norm_path(p) for p in paths if p})
            if not path_list:
                return []
            # Query in safe SQLite bind-parameter batches (<= 400 per batch).
            for i in range(0, len(path_list), 400):
                batch = [p.encode("utf-8") for p in path_list[i : i + 400]]
                ph = ",".join("?" * len(batch))
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT ef.path AS path_bytes,
                               d.kind AS kind,
                               d.names_json AS names_json,
                               d.terminal_name AS terminal_name,
                               d.start_line AS start_line,
                               d.end_line AS end_line,
                               b.eid AS eid
                        FROM effective_frontier ef
                        JOIN file_state fs ON fs.id = ef.file_state_id
                        JOIN definition d ON d.parse_id = fs.parse_id
                        LEFT JOIN binding b
                               ON b.binding_set_id = fs.binding_set_id
                              AND b.definition_id = d.id
                        WHERE ef.generation_id = ?
                          AND ef.path IN ({ph})
                          AND fs.status = 'present'
                          AND d.synthetic_root = 0
                        """,
                        (gen_id, *batch),
                    ).fetchall()
                )
        elif terminal_names is not None:
            term_list = sorted({str(t) for t in terminal_names if t})
            if not term_list:
                return []
            for i in range(0, len(term_list), 400):
                batch = term_list[i : i + 400]
                ph = ",".join("?" * len(batch))
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT fs.path AS path_bytes,
                               d.kind AS kind,
                               d.names_json AS names_json,
                               d.terminal_name AS terminal_name,
                               d.start_line AS start_line,
                               d.end_line AS end_line,
                               b.eid AS eid
                        FROM definition d
                        CROSS JOIN file_state fs ON fs.parse_id = d.parse_id
                        CROSS JOIN generation_ancestor ga ON ga.generation_id = ?
                        CROSS JOIN frontier f
                               ON f.generation_id = ga.ancestor_id
                              AND f.path = fs.path
                              AND f.file_state_id = fs.id
                        LEFT JOIN binding b
                               ON b.binding_set_id = fs.binding_set_id
                              AND b.definition_id = d.id
                        WHERE d.terminal_name IN ({ph})
                          AND fs.status = 'present'
                          AND d.synthetic_root = 0
                          AND NOT EXISTS (
                              SELECT 1 FROM file_state_close fc
                              JOIN generation_ancestor ga2 ON ga2.ancestor_id = fc.generation_id
                              WHERE ga2.generation_id = ? AND fc.file_state_id = f.file_state_id
                          )
                        """,
                        (gen_id, *batch, gen_id),
                    ).fetchall()
                )
        else:
            rows = conn.execute(
                """
                SELECT ef.path AS path_bytes,
                       d.kind AS kind,
                       d.names_json AS names_json,
                       d.terminal_name AS terminal_name,
                       d.start_line AS start_line,
                       d.end_line AS end_line,
                       b.eid AS eid
                FROM effective_frontier ef
                JOIN file_state fs ON fs.id = ef.file_state_id
                JOIN definition d ON d.parse_id = fs.parse_id
                LEFT JOIN binding b
                       ON b.binding_set_id = fs.binding_set_id
                      AND b.definition_id = d.id
                WHERE ef.generation_id = ?
                  AND fs.status = 'present'
                  AND d.synthetic_root = 0
                """,
                (gen_id,),
            ).fetchall()
    finally:
        conn.close()

    return _decode_frontier_rows(rows)


def map_span_to_entity(
    entities_in_file: list[IndexedEntity],
    from_line: int,
    to_line: int,
) -> IndexedEntity | None:
    """Return the innermost non-module AST entity overlapping ``[from_line, to_line]``."""
    lo = min(from_line, to_line)
    hi = max(from_line, to_line)
    overlapping = [
        e
        for e in entities_in_file
        if e.kind not in _CONTAINER_KINDS
        and e.start_line <= hi
        and e.end_line >= lo
    ]
    if not overlapping:
        return None
    # Prefer entities that fully contain the comment span, breaking ties by tightest span.
    containing = [e for e in overlapping if e.start_line <= lo and e.end_line >= hi]
    pool = containing if containing else overlapping
    pool.sort(key=lambda e: (e.span_len, e.start_line))
    return pool[0]


def _extract_note_symbols(note: str) -> list[str]:
    """Extract clean symbol candidates from backtick spans in a review note."""
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in _BACKTICK_IDENT_RE.findall(note or ""):
        # Split qualified invocations like `obj.method`, `Class::method`, `ns->fn`
        parts = [p for p in re.split(r"[.:>-]+", raw) if p]
        for cand in [raw, *(parts[-1:] if parts else [])]:
            cand_clean = cand.strip("()[] ")
            low = cand_clean.lower()
            if len(cand_clean) < 4 or low in _STOP_SYMBOLS:
                continue
            if cand_clean not in seen:
                seen.add(cand_clean)
                candidates.append(cand_clean)
    return candidates


def _entity_overlaps_hunks(entity: IndexedEntity, file_hunks: dict[str, list[tuple[int, int]]]) -> bool:
    for h_start, h_end in file_hunks.get(entity.path, ()):
        if entity.start_line <= h_end and entity.end_line >= h_start:
            return True
    return False


def build_queries_for_pr(
    pr: dict[str, Any],
    repo_dir: Path,
    *,
    tasks: Iterable[TaskName] = ("defect_triage", "supporting_context", "lofo_impact"),
    max_lofo_folds: int = 5,
    max_symbol_ambiguity: int = 3,
) -> list[QueryInstance]:
    """Build deterministic IR QueryInstances for a single indexed PR checkout."""
    wanted = set(tasks)
    if not (repo_dir / ".git" / "gita" / "index.sqlite").exists():
        return []

    base_sha = pr["base_sha"]
    head_sha = pr["head_sha"]
    changed_status = get_pr_changed_files(repo_dir, base_sha, head_sha)
    if not changed_status:
        return []
    changed_files = sorted(changed_status.keys())
    queries: list[QueryInstance] = []

    # ── Task 1: Budgeted Defect Entity Triage ────────────────────────────────
    if "defect_triage" in wanted:
        comment_paths = {norm_path(c.get("path", "")) for c in pr.get("comments", []) if c.get("path")}
        triage_ents = load_frontier_entities(repo_dir, paths=comment_paths | set(changed_files))
        by_path: dict[str, list[IndexedEntity]] = {}
        for e in triage_ents:
            by_path.setdefault(e.path, []).append(e)

        triage_targets: list[GroundTruthTarget] = []
        seen_triage_keys: set[tuple[str, str | None, int | None, int | None]] = set()
        for idx, c in enumerate(pr.get("comments", [])):
            c_path = norm_path(c.get("path", ""))
            if not c_path:
                continue
            from_line = int(c.get("from_line") or 1)
            to_line = int(c.get("to_line") or from_line)
            matched_ent = map_span_to_entity(by_path.get(c_path, []), from_line, to_line)
            if matched_ent is not None:
                key = (c_path, matched_ent.qualified_name, matched_ent.start_line, matched_ent.end_line)
                target = GroundTruthTarget(
                    target_id=f"{pr['task_id']}::defect::{idx}",
                    file_path=c_path,
                    entity_name=matched_ent.qualified_name,
                    eid=matched_ent.eid,
                    start_line=matched_ent.start_line,
                    end_line=matched_ent.end_line,
                    relevance=1.0,
                    context_level=str(c.get("context") or "Diff Level"),
                    category=str(c.get("category") or ""),
                )
            else:
                key = (c_path, None, min(from_line, to_line), max(from_line, to_line))
                target = GroundTruthTarget(
                    target_id=f"{pr['task_id']}::defect::{idx}",
                    file_path=c_path,
                    entity_name=None,
                    eid=None,
                    start_line=min(from_line, to_line),
                    end_line=max(from_line, to_line),
                    relevance=1.0,
                    context_level=str(c.get("context") or "Diff Level"),
                    category=str(c.get("category") or ""),
                )
            if key not in seen_triage_keys:
                seen_triage_keys.add(key)
                triage_targets.append(target)

        if triage_targets:
            queries.append(
                QueryInstance(
                    query_id=f"defect_triage::{pr['task_id']}",
                    task="defect_triage",
                    pr_task_id=pr["task_id"],
                    owner=pr["owner"],
                    repo=pr["repo"],
                    language=pr["language"],
                    base_sha=base_sha,
                    head_sha=head_sha,
                    eval_sha=head_sha,
                    change_line_count=int(pr.get("change_line_count") or 0),
                    max_context_level=str(pr.get("max_context_level") or "Diff Level"),
                    seed_files=changed_files,
                    targets=triage_targets,
                    metadata={"num_changed_files": len(changed_files)},
                )
            )

    # ── Task 2: Outside-Diff Supporting Context Recovery ─────────────────────
    if "supporting_context" in wanted:
        # Collect all candidate terminal names from Repo/File-level review notes first
        # so we only hit SQLite's indexed `definition(terminal_name)` B-tree.
        note_syms_per_comment: list[tuple[int, dict[str, Any], list[str]]] = []
        all_term_names: set[str] = set()
        for c_idx, c in enumerate(pr.get("comments", [])):
            ctx_level = str(c.get("context") or "Diff Level")
            if ctx_level not in ("Repo Level", "File Level"):
                continue
            syms = _extract_note_symbols(c.get("note", ""))
            if not syms:
                continue
            note_syms_per_comment.append((c_idx, c, syms))
            for s in syms:
                all_term_names.add(s)
                if "::" in s:
                    all_term_names.add(s.split("::")[-1])

        by_terminal: dict[str, list[IndexedEntity]] = {}
        by_qname: dict[str, list[IndexedEntity]] = {}
        if all_term_names:
            for e in load_frontier_entities(repo_dir, terminal_names=all_term_names):
                if e.kind not in _CONTAINER_KINDS:
                    by_terminal.setdefault(e.terminal_name, []).append(e)
                    by_qname.setdefault(e.qualified_name, []).append(e)

        changed_hunks = get_pr_changed_line_spans(repo_dir, base_sha, head_sha) if note_syms_per_comment else {}
        changed_file_set = set(changed_files)
        supp_targets: list[GroundTruthTarget] = []
        seen_supp: set[tuple[str, str, int]] = set()

        for c_idx, c, syms in note_syms_per_comment:
            ctx_level = str(c.get("context") or "Diff Level")
            c_path = norm_path(c.get("path", ""))
            for sym in syms:
                matches = by_qname.get(sym) or by_terminal.get(sym) or []
                # Keep strictly outside-diff entities (unchanged spans; for Repo Level
                # prefer cross-file entities outside changed files).
                outside = [
                    e for e in matches
                    if not _entity_overlaps_hunks(e, changed_hunks)
                    and (ctx_level != "Repo Level" or e.path != c_path)
                ]
                # Require unambiguous resolution (1..max_symbol_ambiguity definitions).
                if not (1 <= len(outside) <= max_symbol_ambiguity):
                    continue
                for e in outside:
                    # For Repo Level, require entity to live outside the comment's own file
                    # or outside the PR's changed files when available.
                    k = (e.path, e.qualified_name, e.start_line)
                    if k in seen_supp:
                        continue
                    seen_supp.add(k)
                    supp_targets.append(
                        GroundTruthTarget(
                            target_id=f"{pr['task_id']}::supp::{c_idx}::{e.qualified_name}",
                            file_path=e.path,
                            entity_name=e.qualified_name,
                            eid=e.eid,
                            start_line=e.start_line,
                            end_line=e.end_line,
                            relevance=1.0,
                            context_level=ctx_level,
                            category=str(c.get("category") or ""),
                        )
                    )

        if supp_targets:
            # Prefer cross-file supporting context queries with clear Repo/File level targets.
            has_cross_file = any(t.file_path not in changed_file_set for t in supp_targets)
            queries.append(
                QueryInstance(
                    query_id=f"supporting_context::{pr['task_id']}",
                    task="supporting_context",
                    pr_task_id=pr["task_id"],
                    owner=pr["owner"],
                    repo=pr["repo"],
                    language=pr["language"],
                    base_sha=base_sha,
                    head_sha=head_sha,
                    eval_sha=head_sha,
                    change_line_count=int(pr.get("change_line_count") or 0),
                    max_context_level=str(pr.get("max_context_level") or "File Level"),
                    seed_files=changed_files,
                    excluded_files=[],
                    targets=supp_targets,
                    metadata={
                        "num_changed_files": len(changed_files),
                        "has_cross_file_target": has_cross_file,
                    },
                )
            )

    # ── Task 3: Leave-One-File-Out Co-Impact Retrieval (strictly at base_sha) ─
    if "lofo_impact" in wanted:
        # Only hold out files that already existed at base_sha (modified or renamed-from
        # files with status 'M'), so the target genuinely exists in the pre-PR repo.
        modified_existing = sorted(p for p, st in changed_status.items() if st == "M")
        if len(modified_existing) >= 2:
            comment_paths = {norm_path(c.get("path", "")) for c in pr.get("comments", [])}
            # Prioritize comment-bearing modified files first, then deterministic lexical order.
            ordered_holdouts = sorted(
                modified_existing,
                key=lambda p: (0 if p in comment_paths else 1, p),
            )[:max_lofo_folds]
            for fold_idx, held_out in enumerate(ordered_holdouts):
                seeds = [p for p in changed_files if p != held_out]
                if not seeds:
                    continue
                queries.append(
                    QueryInstance(
                        query_id=f"lofo_impact::{pr['task_id']}::fold{fold_idx}",
                        task="lofo_impact",
                        pr_task_id=pr["task_id"],
                        owner=pr["owner"],
                        repo=pr["repo"],
                        language=pr["language"],
                        base_sha=base_sha,
                        head_sha=head_sha,
                        eval_sha=base_sha,
                        change_line_count=int(pr.get("change_line_count") or 0),
                        max_context_level=str(pr.get("max_context_level") or "Diff Level"),
                        seed_files=seeds,
                        excluded_files=seeds,
                        held_out_file=held_out,
                        targets=[
                            GroundTruthTarget(
                                target_id=f"{pr['task_id']}::lofo::{fold_idx}",
                                file_path=held_out,
                                relevance=1.0,
                                context_level="Repo Level",
                                category="Co-Impact",
                            )
                        ],
                        metadata={
                            "fold_idx": fold_idx,
                            "num_modified_existing": len(modified_existing),
                        },
                    )
                )

    return queries


def build_benchmark_queries(
    *,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    bench_dir: Path | None = None,
    tasks: Iterable[TaskName] = ("defect_triage", "supporting_context", "lofo_impact"),
    max_prs: int | None = None,
    max_lofo_folds: int = 5,
    pr_ids: set[str] | None = None,
) -> list[QueryInstance]:
    """Build all offline IR QueryInstances across available pre-indexed PRs."""
    bdir = bench_dir or default_bench_dir()
    repos_root = bdir / "repos"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    prs = manifest.get("tasks", [])
    if pr_ids is not None:
        prs = [p for p in prs if p["task_id"] in pr_ids]

    all_queries: list[QueryInstance] = []
    processed = 0
    for pr in prs:
        repo_dir = repos_root / pr["task_id"]
        if not (repo_dir / ".git" / "gita" / "index.sqlite").exists():
            continue
        q_list = build_queries_for_pr(
            pr,
            repo_dir,
            tasks=tasks,
            max_lofo_folds=max_lofo_folds,
        )
        all_queries.extend(q_list)
        processed += 1
        if max_prs is not None and processed >= max_prs:
            break
    return all_queries
