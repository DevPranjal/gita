"""Pluggable Retriever interface and core retrievers (`git_raw`, `gita`).

Every retriever implements :class:`BaseRetriever` and returns a ranked list of
:class:`RetrievedItem` objects carrying exact ``tiktoken`` token counts (from
``gita.context.count_tokens``) so all retrievers are evaluated under identical
rank-cutoff and token-budget rules.

Additional baselines for ``DevPranjal/gita#16`` (BM25, Dense/TF-IDF, Hybrid,
Static AST/Ref Graph, RepoGraph k-hop) plug cleanly into ``RETRIEVER_REGISTRY``
via :func:`register_retriever`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from gita import api as gita_api
from gita.context import count_tokens

from .ground_truth import IndexedEntity, get_pr_changed_line_spans, load_frontier_entities
from .types import QueryInstance, RetrievalOutput, RetrievedItem, norm_path

_HUNK_HDR_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_GITA_SEC_RE = re.compile(r"^---\s+\S+\s+(.+?)\s*$")
_UNMOD_REF_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.[A-Za-z0-9_+]+):(\d+)")


def _run_git(repo_dir: Path, *args: str, timeout: int = 30) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _batch_read_git_blobs(
    repo_dir: Path,
    sha: str,
    rel_paths: list[str],
    *,
    max_lines: int = 80,
) -> dict[str, list[str]]:
    """Read multiple ``sha:path`` blobs in one ``git cat-file --batch`` call."""
    if not rel_paths:
        return {}
    unique_paths = list(dict.fromkeys(rel_paths))
    query_input = "".join(f"{sha}:{p}\n" for p in unique_paths).encode("utf-8")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "cat-file", "--batch"],
            input=query_input,
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return {}
    if proc.returncode != 0:
        return {}

    buf = proc.stdout
    pos = 0
    result: dict[str, list[str]] = {}
    for p in unique_paths:
        nl = buf.find(b"\n", pos)
        if nl == -1:
            break
        header = buf[pos:nl].decode("utf-8", errors="replace").strip()
        pos = nl + 1
        if header.endswith(" missing") or " blob " not in header:
            result[p] = []
            continue
        parts = header.split()
        try:
            size = int(parts[-1])
        except (IndexError, ValueError):
            result[p] = []
            continue
        raw = buf[pos : pos + size]
        pos += size + 1  # trailing LF emitted by --batch
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        result[p] = lines[:max_lines] if max_lines > 0 else lines
    return result


def _snippet_for_span(
    lines: list[str],
    start_line: int | None,
    end_line: int | None,
    *,
    max_lines: int = 45,
) -> str:
    if not lines:
        return ""
    s = max(1, int(start_line or 1))
    e = int(end_line) if end_line is not None and end_line >= s else min(len(lines), s + max_lines - 1)
    e = min(len(lines), s + max_lines - 1, e)
    return "\n".join(lines[s - 1 : e])


def _batch_file_previews(
    repo_dir: Path,
    sha: str,
    rel_paths: list[str],
    *,
    max_lines: int = 60,
) -> dict[str, tuple[str, int]]:
    blobs = _batch_read_git_blobs(repo_dir, sha, rel_paths, max_lines=max_lines)
    out: dict[str, tuple[str, int]] = {}
    for p in rel_paths:
        lines = blobs.get(p, [])
        text = f"# {p}\n" + "\n".join(lines[:max_lines])
        out[p] = (text, max(1, count_tokens(text)))
    return out


def _parse_unified_diff_hunks(diff_text: str) -> list[RetrievedItem]:
    """Parse ``git diff`` output into ordered hunk-level ``RetrievedItem``s."""
    items: list[RetrievedItem] = []
    cur_file: str | None = None
    cur_hunk_lines: list[str] = []
    cur_start: int | None = None
    cur_end: int | None = None

    def flush() -> None:
        nonlocal cur_hunk_lines, cur_start, cur_end
        if cur_file and cur_hunk_lines:
            text = f"--- {cur_file}\n" + "\n".join(cur_hunk_lines)
            items.append(
                RetrievedItem(
                    file_path=cur_file,
                    start_line=cur_start,
                    end_line=cur_end,
                    score=float(max(1, 10000 - len(items))),
                    tokens=max(1, count_tokens(text)),
                    text=text,
                    source="git_diff_hunk",
                )
            )
        cur_hunk_lines = []
        cur_start = None
        cur_end = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            flush()
            cur_file = None
        elif line.startswith("+++ b/"):
            cur_file = norm_path(line[6:])
        elif line.startswith("+++ /dev/null"):
            cur_file = None
        elif line.startswith("@@ "):
            flush()
            m = _HUNK_HDR_RE.match(line)
            if m:
                start = int(m.group(3))
                cnt = int(m.group(4)) if m.group(4) is not None else 1
                cur_start = start
                cur_end = start + max(cnt, 1) - 1
            cur_hunk_lines = [line]
        elif cur_file and cur_hunk_lines:
            cur_hunk_lines.append(line)
    flush()
    return items


class BaseRetriever(ABC):
    """Abstract interface shared by all offline IR retrievers."""

    name: str = "base"
    description: str = ""

    @abstractmethod
    def retrieve(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int = 6000,
    ) -> RetrievalOutput:
        """Return a ranked list of retrieved items for ``query``."""


class GitRawRetriever(BaseRetriever):
    """Raw Git baseline (no AST index, no lexical/graph ranking).

    - ``defect_triage``: verbatim ``git diff --unified=3 base..head`` hunks in
      default path order.
    - ``supporting_context``: directory-sibling files and recent ``git log``
      neighbors of changed files at ``base_sha``.
    - ``lofo_impact``: raw file-level ``git log`` co-occurrence strictly at
      ``base_sha`` over the seed files' recent commit history.
    """

    name = "git_raw"
    description = "Raw git diff (path order) + raw git log file co-occurrence"

    def retrieve(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int = 6000,
    ) -> RetrievalOutput:
        t0 = time.perf_counter()
        if query.task == "defect_triage":
            items = self._defect_triage(query, repo_dir)
        elif query.task == "supporting_context":
            items = self._supporting_context(query, repo_dir)
        else:
            items = self._lofo_impact(query, repo_dir)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=elapsed_ms,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        diff_text = _run_git(repo_dir, "diff", "--unified=3", f"{query.base_sha}..{query.head_sha}")
        return _parse_unified_diff_hunks(diff_text)

    def _git_log_co_files(
        self,
        repo_dir: Path,
        at_sha: str,
        seed_files: list[str],
        exclude: set[str],
        *,
        limit: int = 30,
    ) -> list[tuple[str, float]]:
        # Strictly at `at_sha` (zero post-cutoff leakage).
        counts: Counter[str] = Counter()
        if seed_files:
            # Find commits touching seed_files up to at_sha
            shas_out = _run_git(
                repo_dir,
                "log",
                "-n",
                "40",
                "--format=%H",
                at_sha,
                "--",
                *seed_files[:20],
            )
            commit_shas = [s.strip() for s in shas_out.splitlines() if s.strip()][:25]
            if commit_shas:
                files_out = _run_git(
                    repo_dir,
                    "show",
                    "--name-only",
                    "--format=---COMMIT---",
                    *commit_shas,
                )
                cur_files: list[str] = []
                for line in files_out.splitlines():
                    if line == "---COMMIT---":
                        if 1 <= len(cur_files) <= 40:
                            for f in cur_files:
                                if f not in exclude:
                                    counts[f] += 1
                        cur_files = []
                    elif line.strip():
                        cur_files.append(norm_path(line.strip()))
                if 1 <= len(cur_files) <= 40:
                    for f in cur_files:
                        if f not in exclude:
                            counts[f] += 1

        # Pad with same-directory siblings at `at_sha` if log co-occurrence is sparse.
        ranked: list[tuple[str, float]] = [(p, float(c)) for p, c in counts.most_common(limit)]
        seen = {p for p, _ in ranked}
        if len(ranked) < limit:
            dirs = sorted({str(Path(p).parent).replace("\\", "/") for p in seed_files})
            all_tree = _run_git(repo_dir, "ls-tree", "-r", "--name-only", at_sha)
            for raw in all_tree.splitlines():
                p = norm_path(raw)
                if p in exclude or p in seen:
                    continue
                parent = str(Path(p).parent).replace("\\", "/")
                if parent in dirs:
                    ranked.append((p, 0.1))
                    seen.add(p)
                    if len(ranked) >= limit:
                        break
        return ranked[:limit]

    def _supporting_context(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        exclude = set(query.excluded_files)
        ranked_files = self._git_log_co_files(
            repo_dir, query.base_sha, query.seed_files, exclude, limit=25
        )
        previews = _batch_file_previews(
            repo_dir, query.eval_sha, [p for p, _ in ranked_files], max_lines=80
        )
        items: list[RetrievedItem] = []
        for path, score in ranked_files:
            text, toks = previews.get(path, (f"# {path}\n", 4))
            items.append(
                RetrievedItem(
                    file_path=path,
                    start_line=1,
                    end_line=80,
                    score=score,
                    tokens=toks,
                    text=text,
                    source="git_log_neighbor",
                )
            )
        return items

    def _lofo_impact(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        exclude = set(query.excluded_files)
        ranked_files = self._git_log_co_files(
            repo_dir, query.base_sha, query.seed_files, exclude, limit=30
        )
        previews = _batch_file_previews(
            repo_dir, query.base_sha, [p for p, _ in ranked_files], max_lines=60
        )
        items: list[RetrievedItem] = []
        for path, score in ranked_files:
            text, toks = previews.get(path, (f"# {path}\n", 4))
            items.append(
                RetrievedItem(
                    file_path=path,
                    start_line=1,
                    end_line=60,
                    score=score,
                    tokens=toks,
                    text=text,
                    source="git_log_cochange",
                )
            )
        return items


class GitaRetriever(BaseRetriever):
    """Gita Schema v4 indexed evolutionary retriever.

    - ``defect_triage``: Gita's indexed structural diff (``api.diff(..., indexed=True)``)
      which strips formatting/import noise and prioritizes interface and material
      behavioral AST entity changes within strict token budgets.
    - ``supporting_context``: combines Gita's indexed ``api.impact`` (historically
      coupled unchanged entities), ``unmodified refs`` surfaced by interface
      changes in ``api.diff``, and same-file unchanged AST siblings.
    - ``lofo_impact``: queries Gita's Schema v4 entity co-change ledger strictly
      at ``seq <= base_sha`` (zero PR leakage) starting from AST entities in
      ``query.seed_files``, aggregating evolutionary coupling scores per target file.
    """

    name = "gita"
    description = "Gita indexed AST structural diff + evolutionary entity coupling (Schema v4)"

    def retrieve(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int = 6000,
    ) -> RetrievalOutput:
        t0 = time.perf_counter()
        if query.task == "defect_triage":
            items = self._defect_triage(query, repo_dir, max_budget=max_budget)
        elif query.task == "supporting_context":
            items = self._supporting_context(query, repo_dir, max_budget=max_budget)
        else:
            items = self._lofo_impact(query, repo_dir)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=elapsed_ms,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int,
    ) -> list[RetrievedItem]:
        # Run Gita's indexed diff with generous budget so we get the full ranked
        # order and exact per-entity rendered token costs.
        res = gita_api.diff(
            str(repo_dir),
            base=query.base_sha,
            head=query.head_sha,
            budget=max(max_budget, 12000),
            indexed=True,
            surface="mcp",
        )
        entities = load_frontier_entities(repo_dir, paths=query.seed_files)
        ent_lookup: dict[tuple[str, str], IndexedEntity] = {}
        ent_by_path: dict[str, list[IndexedEntity]] = defaultdict(list)
        for e in entities:
            ent_lookup[(e.path, e.qualified_name)] = e
            ent_by_path[e.path].append(e)

        # Parse Gita's priority-ranked rendered sections from `res["text"]`.
        # Gita elides repeated file paths with a leading `::` (e.g. `--- added ::Class::fn`),
        # so we track `active_file` across consecutive sections.
        ranked_sections: list[tuple[str, str, str, str]] = []  # (kind, fpath, ent_part, text)
        cur_meta: tuple[str, str, str] | None = None
        cur_lines: list[str] = []
        active_file: str = ""

        def flush_sec() -> None:
            nonlocal cur_meta, cur_lines
            if cur_meta is not None and cur_lines:
                ranked_sections.append((*cur_meta, "\n".join(cur_lines)))
            cur_meta = None
            cur_lines = []

        for line in str(res.get("text") or "").splitlines():
            if line.startswith("--- "):
                parts = line.split(None, 2)
                if len(parts) == 3:
                    flush_sec()
                    sec_kind = parts[1].strip()
                    sec_target = parts[2].strip()
                    if sec_target.startswith("::"):
                        fpath = active_file
                        ent_part = sec_target[2:].strip()
                    elif "::" in sec_target:
                        p_raw, e_raw = sec_target.split("::", 1)
                        fpath = norm_path(p_raw)
                        active_file = fpath
                        ent_part = e_raw.strip()
                    else:
                        fpath = norm_path(sec_target)
                        active_file = fpath
                        ent_part = ""
                    if ent_part == "<module>":
                        ent_part = ""
                    cur_meta = (sec_kind, fpath, ent_part)
                    cur_lines = [line]
                    continue
            if cur_meta is not None:
                cur_lines.append(line)
        flush_sec()

        iface_lookup: dict[tuple[str, str], bool] = {}
        for ch in res.get("changes") or []:
            raw_id = str(ch.get("id") or "")
            if "::" in raw_id:
                pp, ep = raw_id.split("::", 1)
            else:
                pp, ep = raw_id, ""
            iface_lookup[(norm_path(pp), ep)] = bool(ch.get("interface"))

        items: list[RetrievedItem] = []
        seen: set[tuple[str, str]] = set()
        total_secs = max(len(ranked_sections), len(res.get("changes") or []), 1)

        for rank_idx, (sec_kind, fpath, ent_part, sec_text) in enumerate(ranked_sections):
            key = (fpath, ent_part)
            if not fpath or key in seen:
                continue
            seen.add(key)
            ent = ent_lookup.get((fpath, ent_part))
            if ent is None and ent_part:
                # Fallback: match by terminal symbol name within the file.
                term = ent_part.split("::")[-1]
                ent = next((e for e in ent_by_path.get(fpath, []) if e.terminal_name == term), None)
            toks = max(1, count_tokens(sec_text))
            if ent is not None:
                items.append(
                    RetrievedItem(
                        file_path=fpath,
                        entity_name=ent.qualified_name,
                        eid=ent.eid,
                        start_line=ent.start_line,
                        end_line=ent.end_line,
                        score=float(total_secs - rank_idx) + (5.0 if iface_lookup.get(key) else 0.0),
                        tokens=toks,
                        text=sec_text,
                        source="gita_indexed_diff",
                    )
                )
            else:
                # Extract exact line span(s) from @@ hunk headers inside sec_text
                # (for <module> / top-level / added-file sections).
                hunk_blocks: list[tuple[int, int, list[str]]] = []
                cur_hb: tuple[int, int, list[str]] | None = None
                sec_lines = sec_text.splitlines()
                hdr_line = sec_lines[0] if sec_lines else ""
                for sl in sec_lines[1:]:
                    hm = _HUNK_HDR_RE.match(sl)
                    if hm:
                        if cur_hb is not None:
                            hunk_blocks.append(cur_hb)
                        hs = int(hm.group(3))
                        hc = int(hm.group(4)) if hm.group(4) is not None else 1
                        cur_hb = (hs, hs + max(hc, 1) - 1, [hdr_line, sl])
                    elif cur_hb is not None:
                        cur_hb[2].append(sl)
                if cur_hb is not None:
                    hunk_blocks.append(cur_hb)

                if hunk_blocks:
                    base_score = float(total_secs - rank_idx) + (5.0 if iface_lookup.get(key) else 0.0)
                    for h_i, (hs, he, hlines) in enumerate(hunk_blocks):
                        htext = "\n".join(hlines)
                        items.append(
                            RetrievedItem(
                                file_path=fpath,
                                entity_name=ent_part or None,
                                eid=None,
                                start_line=hs,
                                end_line=he,
                                score=base_score - h_i * 0.001,
                                tokens=max(1, count_tokens(htext)),
                                text=htext,
                                source="gita_indexed_diff",
                            )
                        )
                else:
                    # Added or summary-only file section without explicit @@ headers:
                    # parse line numbers from prefixed lines or use module line count.
                    n_body = max(1, len(sec_lines) - 1)
                    s_guess = 1 if sec_kind in ("added", "new") else None
                    e_guess = n_body if s_guess is not None else None
                    items.append(
                        RetrievedItem(
                            file_path=fpath,
                            entity_name=ent_part or None,
                            eid=None,
                            start_line=s_guess,
                            end_line=e_guess,
                            score=float(total_secs - rank_idx) + (5.0 if iface_lookup.get(key) else 0.0),
                            tokens=toks,
                            text=sec_text,
                            source="gita_indexed_diff",
                        )
                    )

        # Append any remaining changes omitted from `text` due to budget truncation.
        for ch in res.get("changes") or []:
            raw_id = str(ch.get("id") or "")
            if "::" in raw_id:
                pp, ep = raw_id.split("::", 1)
            else:
                pp, ep = raw_id, ""
            fpath = norm_path(pp)
            if ep == "<module>":
                ep = ""
            key = (fpath, ep)
            if not fpath or key in seen:
                continue
            seen.add(key)
            ent = ent_lookup.get((fpath, ep))
            sec_text = f"--- {ch.get('kind', 'changed')} {raw_id}"
            items.append(
                RetrievedItem(
                    file_path=fpath,
                    entity_name=ent.qualified_name if ent else (ep or None),
                    eid=ent.eid if ent else None,
                    start_line=ent.start_line if ent else None,
                    end_line=ent.end_line if ent else None,
                    score=0.5 if ch.get("interface") else 0.1,
                    tokens=max(1, count_tokens(sec_text)),
                    text=sec_text,
                    source="gita_indexed_diff_summary",
                )
            )

        # Fallback if a PR only touched non-AST files not emitted in `changes`.
        if not items:
            diff_text = _run_git(repo_dir, "diff", "--unified=3", f"{query.base_sha}..{query.head_sha}")
            return _parse_unified_diff_hunks(diff_text)
        return items

    def _fast_cochange_entities(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        limit: int = 20,
    ) -> list[tuple[str, str | None, str, int | None, int | None, float]]:
        """Fast indexed Schema v4 entity co-change lookup strictly at ``seq <= base_seq``."""
        db_path = repo_dir / ".git" / "gita" / "index.sqlite"
        if not db_path.exists():
            return []
        seed_set = set(query.seed_files)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            gen_row = conn.execute(
                "SELECT published_generation_id FROM scope WHERE name = 'default'"
            ).fetchone()
            if not gen_row or not gen_row["published_generation_id"]:
                return []
            gen_id = gen_row["published_generation_id"]

            base_bytes = bytes.fromhex(query.base_sha)
            seq_row = conn.execute(
                "SELECT sequence FROM effective_membership WHERE generation_id = ? AND commit_digest = ?",
                (gen_id, base_bytes),
            ).fetchone()
            if seq_row is not None:
                base_seq = int(seq_row["sequence"])
            else:
                ancestors = set(
                    _run_git(repo_dir, "rev-list", "--max-count=300", query.base_sha).splitlines()
                )
                mem_rows = conn.execute(
                    "SELECT sequence, commit_digest FROM effective_membership "
                    "WHERE generation_id = ? ORDER BY sequence DESC",
                    (gen_id,),
                ).fetchall()
                base_seq = next(
                    (int(r["sequence"]) for r in mem_rows if r["commit_digest"].hex() in ancestors),
                    -1,
                )
                if base_seq < 0:
                    return []

            seed_ents = load_frontier_entities(repo_dir, paths=seed_set)
            seed_eids = {e.eid for e in seed_ents if e.eid}
            if not seed_eids:
                return []

            seed_list = sorted(seed_eids)[:250]
            ph = ",".join("?" for _ in seed_list)
            seq_hits = conn.execute(
                f"""
                SELECT DISTINCT ge.sequence
                FROM event e
                CROSS JOIN generation_event ge ON ge.event_id = e.id
                CROSS JOIN generation_ancestor ga
                       ON ga.ancestor_id = ge.generation_id
                      AND ga.generation_id = ?
                WHERE e.eid IN ({ph})
                  AND e.material = 1
                  AND ge.sequence <= ?
                """,
                (gen_id, *seed_list, base_seq),
            ).fetchall()
            touched_seqs = [int(r["sequence"]) for r in seq_hits]
            if not touched_seqs:
                return []

            sph = ",".join("?" for _ in touched_seqs)
            commit_events = conn.execute(
                f"""
                SELECT ge.sequence, e.eid
                FROM generation_ancestor ga
                CROSS JOIN generation_event ge
                       ON ge.generation_id = ga.ancestor_id
                      AND ge.sequence IN ({sph})
                CROSS JOIN event e ON e.id = ge.event_id
                WHERE ga.generation_id = ?
                  AND e.material = 1
                """,
                (*touched_seqs, gen_id),
            ).fetchall()
            by_seq: dict[int, set[str]] = defaultdict(set)
            for r in commit_events:
                by_seq[int(r["sequence"])].add(r["eid"])

            eid_scores: dict[str, float] = defaultdict(float)
            for seq, eids in by_seq.items():
                if not (2 <= len(eids) <= 45):
                    continue
                overlap = len(eids & seed_eids)
                recency = 1.0 / (1.0 + max(0, base_seq - seq) / 15.0)
                w = (overlap / len(eids)) * (1.0 + recency)
                for eid in eids:
                    if eid not in seed_eids:
                        eid_scores[eid] += w

            if not eid_scores:
                return []
            top_eids = [eid for eid, _ in sorted(eid_scores.items(), key=lambda kv: -kv[1])[: limit * 3]]
            cph = ",".join("?" for _ in top_eids)
            rows = conn.execute(
                f"""
                SELECT b.eid, fs.path AS path_bytes, d.names_json, d.terminal_name,
                       d.start_line, d.end_line
                FROM binding b
                CROSS JOIN file_state fs ON fs.binding_set_id = b.binding_set_id
                CROSS JOIN generation_ancestor ga ON ga.generation_id = ?
                CROSS JOIN frontier f
                       ON f.generation_id = ga.ancestor_id
                      AND f.path = fs.path
                      AND f.file_state_id = fs.id
                JOIN definition d ON d.id = b.definition_id
                WHERE b.eid IN ({cph})
                  AND fs.status = 'present'
                  AND d.synthetic_root = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM file_state_close fc
                      JOIN generation_ancestor ga2 ON ga2.ancestor_id = fc.generation_id
                      WHERE ga2.generation_id = ? AND fc.file_state_id = f.file_state_id
                  )
                """,
                (gen_id, *top_eids, gen_id),
            ).fetchall()

            results: list[tuple[str, str | None, str, int | None, int | None, float]] = []
            seen_eids: set[str] = set()
            for r in rows:
                eid = r["eid"]
                if eid in seen_eids:
                    continue
                seen_eids.add(eid)
                raw_p = r["path_bytes"]
                p = norm_path(raw_p.decode("utf-8", errors="replace") if isinstance(raw_p, (bytes, bytearray)) else str(raw_p))
                try:
                    raw_names = json.loads(r["names_json"]) if r["names_json"] else []
                except json.JSONDecodeError:
                    raw_names = []
                if isinstance(raw_names, list) and len(raw_names) == 2 and raw_names[0] == "tuple" and isinstance(raw_names[1], list):
                    names = raw_names[1]
                elif isinstance(raw_names, list):
                    names = raw_names
                else:
                    names = []
                qname = "::".join(str(x) for x in names if x and str(x) != "<module>") or str(r["terminal_name"] or "") or None
                results.append((p, qname, eid, int(r["start_line"]), int(r["end_line"]), float(eid_scores[eid])))
            results.sort(key=lambda x: -x[5])
            return results[:limit]
        finally:
            conn.close()

    def _supporting_context(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int,
    ) -> list[RetrievedItem]:
        changed_hunks = get_pr_changed_line_spans(repo_dir, query.base_sha, query.head_sha)
        raw_cands: list[tuple[str, str | None, str | None, int | None, int | None, float, str]] = []
        seen_keys: set[tuple[str, str | None, int | None]] = set()

        def add_cand(
            path: str,
            qname: str | None,
            eid: str | None,
            sline: int | None,
            eline: int | None,
            score: float,
            source: str,
        ) -> None:
            p = norm_path(path)
            k = (p, qname, sline)
            if not p or k in seen_keys:
                return
            seen_keys.add(k)
            raw_cands.append((p, qname, eid, sline, eline, score, source))

        # 1) Unmodified reference sites surfaced by Gita's interface-change diff.
        diff_res = gita_api.diff(
            str(repo_dir),
            base=query.base_sha,
            head=query.head_sha,
            budget=4000,
            indexed=True,
            surface="mcp",
        )
        unmod_hits: list[tuple[str, int]] = []
        for line in str(diff_res.get("text") or "").splitlines():
            if line.startswith("unmodified refs"):
                for ref_path, ref_line_str in _UNMOD_REF_RE.findall(line):
                    unmod_hits.append((norm_path(ref_path), int(ref_line_str)))

        needed_paths = set(query.seed_files) | {p for p, _ in unmod_hits}
        entities = load_frontier_entities(repo_dir, paths=needed_paths)
        by_path: dict[str, list[IndexedEntity]] = defaultdict(list)
        for e in entities:
            by_path[e.path].append(e)

        for rp, rline in unmod_hits:
            ent = next(
                (
                    e
                    for e in sorted(by_path.get(rp, []), key=lambda x: x.span_len)
                    if e.start_line <= rline <= e.end_line
                ),
                None,
            )
            if ent:
                add_cand(rp, ent.qualified_name, ent.eid, ent.start_line, ent.end_line, 100.0, "gita_unmod_ref")
            else:
                add_cand(rp, None, None, max(1, rline - 10), rline + 15, 95.0, "gita_unmod_ref")

        # 2) Gita's indexed evolutionary co-change impact (unchanged coupled entities, strictly <= base_seq).
        for p, qname, eid, sline, eline, cscore in self._fast_cochange_entities(query, repo_dir, limit=20):
            add_cand(p, qname, eid, sline, eline, 50.0 + cscore * 10.0, "gita_impact")

        # 3) Same-file unchanged AST siblings closest to changed hunks (essential for File-Level notes).
        sibling_cands: list[tuple[float, IndexedEntity]] = []
        for fpath in query.seed_files:
            hunks = changed_hunks.get(fpath, [])
            if not hunks:
                continue
            for e in by_path.get(fpath, []):
                if any(e.start_line <= he and e.end_line >= hs for hs, he in hunks):
                    continue
                dist = min(min(abs(e.start_line - hs), abs(e.end_line - he)) for hs, he in hunks)
                sibling_cands.append((30.0 / (1.0 + dist / 40.0), e))
        sibling_cands.sort(key=lambda x: -x[0])
        for sc, e in sibling_cands[:20]:
            add_cand(e.path, e.qualified_name, e.eid, e.start_line, e.end_line, sc, "gita_file_sibling")

        raw_cands.sort(key=lambda c: -c[5])
        raw_cands = raw_cands[:40]
        blobs = _batch_read_git_blobs(
            repo_dir, query.eval_sha, [c[0] for c in raw_cands], max_lines=0
        )
        items: list[RetrievedItem] = []
        for p, qname, eid, sline, eline, score, source in raw_cands:
            snippet = _snippet_for_span(blobs.get(p, []), sline, eline, max_lines=35)
            header = f"# {p}::{qname or ''} (L{sline or 1}-{eline or sline or 1})\n"
            text = header + snippet
            items.append(
                RetrievedItem(
                    file_path=p,
                    entity_name=qname,
                    eid=eid,
                    start_line=sline,
                    end_line=eline,
                    score=score,
                    tokens=max(1, count_tokens(text)),
                    text=text,
                    source=source,
                )
            )
        return items

    def _lofo_impact(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        """Query Gita's Schema v4 entity co-change ledger strictly at ``seq <= base_sha``."""
        db_path = repo_dir / ".git" / "gita" / "index.sqlite"
        if not db_path.exists():
            return []

        exclude = set(query.excluded_files)
        seed_set = set(query.seed_files)

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            gen_row = conn.execute(
                "SELECT published_generation_id FROM scope WHERE name = 'default'"
            ).fetchone()
            if not gen_row or not gen_row["published_generation_id"]:
                return []
            gen_id = gen_row["published_generation_id"]

            # Strictly resolve the highest indexed sequence that is an ancestor
            # of base_sha so ZERO post-base_sha PR commits are ever read.
            base_bytes = bytes.fromhex(query.base_sha)
            seq_row = conn.execute(
                """
                SELECT sequence FROM effective_membership
                WHERE generation_id = ? AND commit_digest = ?
                """,
                (gen_id, base_bytes),
            ).fetchone()
            if seq_row is not None:
                base_seq = int(seq_row["sequence"])
            else:
                ancestors = set(
                    _run_git(repo_dir, "rev-list", "--max-count=300", query.base_sha).splitlines()
                )
                mem_rows = conn.execute(
                    """
                    SELECT sequence, commit_digest FROM effective_membership
                    WHERE generation_id = ? ORDER BY sequence DESC
                    """,
                    (gen_id,),
                ).fetchall()
                base_seq = next(
                    (int(r["sequence"]) for r in mem_rows if r["commit_digest"].hex() in ancestors),
                    -1,
                )
                if base_seq < 0:
                    return []

            # Collect live file_state rows AT base_seq (from_seq <= base_seq < to_seq).
            fs_rows = conn.execute(
                """
                SELECT path, parse_id, binding_set_id
                FROM effective_file_state
                WHERE generation_id = ?
                  AND status = 'present'
                  AND from_seq <= ?
                  AND (to_seq IS NULL OR to_seq > ?)
                """,
                (gen_id, base_seq, base_seq),
            ).fetchall()

            live_files: set[str] = set()
            eid_to_path: dict[str, str] = {}
            seed_eids: set[str] = set()

            bs_to_path: dict[str, str] = {}
            seed_fs_info: list[tuple[str, str, str]] = []
            for r in fs_rows:
                raw_p = r["path"]
                p = norm_path(raw_p.decode("utf-8", errors="replace") if isinstance(raw_p, (bytes, bytearray)) else str(raw_p))
                live_files.add(p)
                if r["binding_set_id"]:
                    bs_to_path[r["binding_set_id"]] = p
                    if p in seed_set and r["parse_id"]:
                        seed_fs_info.append((p, r["parse_id"], r["binding_set_id"]))

            # Prefer AST entities overlapping the seed files' base-side diff hunks
            # (entity-level coupling) and fall back to all live entities in seed_files.
            if seed_fs_info:
                seed_base_hunks: dict[str, list[tuple[int, int]]] = defaultdict(list)
                seed_diff = _run_git(
                    repo_dir, "diff", "--unified=0", f"{query.base_sha}..{query.head_sha}", "--", *query.seed_files[:30]
                )
                cur_sf: str | None = None
                for dl in seed_diff.splitlines():
                    if dl.startswith("--- a/"):
                        cur_sf = norm_path(dl[6:])
                    elif cur_sf and dl.startswith("@@ "):
                        hm = _HUNK_HDR_RE.match(dl)
                        if hm:
                            st = int(hm.group(1))
                            cnt = int(hm.group(2)) if hm.group(2) is not None else 1
                            seed_base_hunks[cur_sf].append((st, st + max(cnt, 1) - 1))

                hunk_seed_eids: set[str] = set()
                all_seed_eids: set[str] = set()
                for p, parse_id, bs_id in seed_fs_info:
                    hunks = seed_base_hunks.get(p, [])
                    for r in conn.execute(
                        """
                        SELECT b.eid, d.start_line, d.end_line, d.synthetic_root
                        FROM binding b
                        JOIN definition d ON d.id = b.definition_id
                        WHERE b.binding_set_id = ? AND d.parse_id = ?
                        """,
                        (bs_id, parse_id),
                    ):
                        eid = r["eid"]
                        eid_to_path[eid] = p
                        if r["synthetic_root"]:
                            continue
                        all_seed_eids.add(eid)
                        if hunks and any(r["start_line"] <= he and r["end_line"] >= hs for hs, he in hunks):
                            hunk_seed_eids.add(eid)
                seed_eids = hunk_seed_eids if hunk_seed_eids else all_seed_eids

            file_scores: dict[str, float] = defaultdict(float)

            if seed_eids:
                # Find pre-PR commits (sequence <= base_seq) that touched seed EIDs,
                # driving from event_history(eid) -> generation_event_event(event_id).
                seed_list = sorted(seed_eids)[:250]
                ph = ",".join("?" for _ in seed_list)
                seq_hits = conn.execute(
                    f"""
                    SELECT DISTINCT ge.sequence
                    FROM event e
                    CROSS JOIN generation_event ge ON ge.event_id = e.id
                    CROSS JOIN generation_ancestor ga
                           ON ga.ancestor_id = ge.generation_id
                          AND ga.generation_id = ?
                    WHERE e.eid IN ({ph})
                      AND e.material = 1
                      AND ge.sequence <= ?
                    """,
                    (gen_id, *seed_list, base_seq),
                ).fetchall()
                touched_seqs = [int(r["sequence"]) for r in seq_hits]

                if touched_seqs:
                    # Drive from generation_ancestor -> generation_event(generation_id, sequence) PK.
                    sph = ",".join("?" for _ in touched_seqs)
                    commit_events = conn.execute(
                        f"""
                        SELECT ge.sequence, e.eid
                        FROM generation_ancestor ga
                        CROSS JOIN generation_event ge
                               ON ge.generation_id = ga.ancestor_id
                              AND ge.sequence IN ({sph})
                        CROSS JOIN event e ON e.id = ge.event_id
                        WHERE ga.generation_id = ?
                          AND e.material = 1
                        """,
                        (*touched_seqs, gen_id),
                    ).fetchall()
                    by_seq: dict[int, set[str]] = defaultdict(set)
                    for r in commit_events:
                        by_seq[int(r["sequence"])].add(r["eid"])

                    cand_eids: set[str] = set()
                    valid_seqs: list[tuple[int, set[str]]] = []
                    for seq, eids in by_seq.items():
                        if 2 <= len(eids) <= 45:
                            valid_seqs.append((seq, eids))
                            cand_eids.update(eids - seed_eids)

                    # Resolve candidate EIDs to live paths at base_seq.
                    if cand_eids:
                        cand_list = sorted(cand_eids)
                        for i in range(0, len(cand_list), 500):
                            chunk = cand_list[i : i + 500]
                            cph = ",".join("?" for _ in chunk)
                            for r in conn.execute(
                                f"SELECT binding_set_id, eid FROM binding WHERE eid IN ({cph})",
                                chunk,
                            ):
                                bs_id = r["binding_set_id"]
                                if bs_id in bs_to_path:
                                    eid_to_path[r["eid"]] = bs_to_path[bs_id]

                        for seq, eids in valid_seqs:
                            overlap = len(eids & seed_eids)
                            recency = 1.0 / (1.0 + max(0, base_seq - seq) / 15.0)
                            weight = (overlap / len(eids)) * (1.0 + recency)
                            for eid in eids:
                                if eid in seed_eids:
                                    continue
                                target_path = eid_to_path.get(eid)
                                if target_path and target_path not in exclude and target_path in live_files:
                                    file_scores[target_path] += weight

            # Soft tie-break / fallback for files in same directory at base_seq.
            seed_dirs = {str(Path(p).parent).replace("\\", "/") for p in query.seed_files}
            for p in sorted(live_files):
                if p in exclude:
                    continue
                parent = str(Path(p).parent).replace("\\", "/")
                if parent in seed_dirs:
                    file_scores[p] += 0.05
        finally:
            conn.close()

        ranked = sorted(file_scores.items(), key=lambda kv: (-kv[1], kv[0]))[:30]
        previews = _batch_file_previews(
            repo_dir, query.base_sha, [p for p, _ in ranked], max_lines=60
        )
        items: list[RetrievedItem] = []
        for path, score in ranked:
            text, toks = previews.get(path, (f"# {path}\n", 4))
            items.append(
                RetrievedItem(
                    file_path=path,
                    start_line=1,
                    end_line=60,
                    score=round(score, 6),
                    tokens=toks,
                    text=text,
                    source="gita_lofo_cochange",
                )
            )
        return items


RETRIEVER_REGISTRY: dict[str, type[BaseRetriever]] = {
    GitRawRetriever.name: GitRawRetriever,
    GitaRetriever.name: GitaRetriever,
}


def register_retriever(cls: type[BaseRetriever]) -> type[BaseRetriever]:
    """Register a BaseRetriever implementation for CLI/programmatic selection."""
    RETRIEVER_REGISTRY[cls.name] = cls
    return cls


def get_retriever(name: str) -> BaseRetriever:
    if name not in RETRIEVER_REGISTRY:
        available = ", ".join(sorted(RETRIEVER_REGISTRY))
        raise ValueError(f"Unknown retriever {name!r}. Available: {available}")
    return RETRIEVER_REGISTRY[name]()
