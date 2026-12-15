"""Pluggable offline IR baselines for ``DevPranjal/gita#16``.

Implements the six non-Gita offline retrieval arms required to isolate whether
Gita's gains come from evolutionary AST retrieval rather than lexical matching,
dense subspace similarity, static AST parsing, static dependency traversal,
file-level git history, or non-evolutionary hybrid fusion:

1. ``bm25``         — Code-aware Okapi BM25 (k1=1.5, b=0.75) at pinned ``eval_sha``.
2. ``dense``        — Subtoken TF-IDF + Truncated SVD (LSA) cosine retrieval at ``eval_sha``.
3. ``ast_static``   — Tree-sitter snapshot AST entity matching/diffing (NO history).
4. ``dep_graph``    — Static symbol-reference / import k-hop ego-graph (RepoGraph-style, NO history).
5. ``history_file`` — File-level git history (recency- & size-weighted co-change + churn, NO AST EIDs).
6. ``hybrid``       — Combined non-evolutionary Reciprocal Rank Fusion (k=60) over
                      ``bm25`` + ``dense`` + ``dep_graph``.

Zero-leakage invariant:
- On ``supporting_context`` and ``lofo_impact``, EVERY git read and AST parse is
  strictly pinned to ``query.eval_sha == query.base_sha``.
- Non-history arms (``bm25``, ``dense``, ``ast_static``, ``dep_graph``, ``hybrid``)
  never invoke ``git log`` and never read ``.git/gita/index.sqlite``.
- ``history_file`` never parses ASTs and never reads ``.git/gita/index.sqlite``.
"""

from __future__ import annotations

import math
import re
import subprocess
import sys
import time
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import svds

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from gita.context import count_tokens
from gita.entities.extractor import extract as extract_ast_entities
from gita.entities.model import Entity, EntityKind

from .ground_truth import _STOP_SYMBOLS, get_pr_changed_line_spans
from .retriever import (
    BaseRetriever,
    _batch_read_git_blobs,
    _parse_unified_diff_hunks,
    _run_git,
    _snippet_for_span,
    register_retriever,
)
from .types import QueryInstance, RetrievalOutput, RetrievedItem, norm_path

_CODE_EXTENSIONS = frozenset(
    {
        ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".go", ".rs", ".cs", ".java", ".c", ".h", ".cc", ".cpp", ".cxx",
        ".hpp", ".hh", ".hxx", ".php", ".rb", ".kt", ".kts", ".swift", ".scala",
    }
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|\d+")
_BUGFIX_RE = re.compile(r"\b(fix|fixed|fixes|bug|crash|error|revert|race|leak|hotfix|patch|panic|npe)\b", re.I)
_IMPORT_RE = re.compile(
    r"(?:^\s*(?:from|import|using|include|#include|require|use)\s+[\"'<]?([A-Za-z0-9_./:-]+))",
    re.M,
)

_CONTAINER_KINDS = frozenset(
    {
        EntityKind.MODULE,
        EntityKind.NAMESPACE,
    }
)


def code_tokenize(text: str) -> list[str]:
    """Split code/paths/prose into normalized full identifiers + camel/snake subtokens."""
    tokens: list[str] = []
    for raw in _IDENT_RE.findall(text):
        low = raw.lower()
        if len(low) >= 2 and low not in _STOP_SYMBOLS:
            tokens.append(low)
        # Split snake_case and camelCase
        for part in raw.split("_"):
            if not part:
                continue
            subs = _CAMEL_RE.findall(part)
            if len(subs) > 1 or (len(subs) == 1 and subs[0].lower() != low):
                for s in subs:
                    sl = s.lower()
                    if len(sl) >= 2 and sl not in _STOP_SYMBOLS:
                        tokens.append(sl)
    return tokens


def path_tokenize(path: str) -> list[str]:
    """Tokenize a repository file path into directory/stem/subtokens."""
    cleaned = norm_path(path).replace("/", " ").replace(".", " ").replace("-", " ")
    return code_tokenize(cleaned)


def _is_code_file(path: str) -> bool:
    return Path(path).suffix.lower() in _CODE_EXTENSIONS


# ---------------------------------------------------------------------------
# Pure numpy/scipy Okapi BM25 & Truncated-SVD (LSA) Dense Scorers
# ---------------------------------------------------------------------------

def score_bm25(
    query_tokens: Sequence[str],
    doc_tokens: Sequence[Sequence[str]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    """Compute Okapi BM25 scores for ``doc_tokens`` against ``query_tokens``."""
    n_docs = len(doc_tokens)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs

    q_counts = Counter(query_tokens)
    q_terms = set(q_counts.keys())
    doc_lens = [len(d) for d in doc_tokens]
    avgdl = sum(doc_lens) / max(1, n_docs)
    if avgdl <= 0.0:
        return [0.0] * n_docs

    df: Counter[str] = Counter()
    doc_tfs: list[dict[str, int]] = []
    for d in doc_tokens:
        tf: dict[str, int] = {}
        for t in d:
            if t in q_terms:
                tf[t] = tf.get(t, 0) + 1
        for t in tf:
            df[t] += 1
        doc_tfs.append(tf)

    idf: dict[str, float] = {
        t: math.log(1.0 + (n_docs - df[t] + 0.5) / (df[t] + 0.5))
        for t in q_terms
        if df[t] > 0
    }

    scores: list[float] = []
    for tf, dl in zip(doc_tfs, doc_lens):
        s = 0.0
        denom_base = k1 * (1.0 - b + b * (dl / avgdl))
        for t, freq in tf.items():
            t_idf = idf.get(t)
            if t_idf is None:
                continue
            q_w = 1.0 + math.log(1.0 + q_counts[t])
            s += q_w * t_idf * ((freq * (k1 + 1.0)) / (freq + denom_base))
        scores.append(s)
    return scores


def score_dense_lsa(
    query_tokens: Sequence[str],
    doc_tokens: Sequence[Sequence[str]],
    *,
    n_components: int = 64,
    max_vocab: int = 8000,
) -> list[float]:
    """Compute TF-IDF + Truncated SVD (LSA) dense cosine similarity scores."""
    n_docs = len(doc_tokens)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs

    df: Counter[str] = Counter()
    for d in doc_tokens:
        for t in set(d):
            df[t] += 1

    # Keep query terms + top-frequency corpus terms up to max_vocab
    q_set = set(query_tokens)
    vocab_terms = [t for t, _ in df.most_common(max_vocab)]
    vocab_set = set(vocab_terms)
    for qt in q_set:
        if qt in df and qt not in vocab_set:
            vocab_terms.append(qt)
            vocab_set.add(qt)
    if not vocab_terms:
        return [0.0] * n_docs

    vocab = {t: i for i, t in enumerate(vocab_terms)}
    n_vocab = len(vocab)
    idf = np.array(
        [math.log((1.0 + n_docs) / (1.0 + df[t])) + 1.0 for t in vocab_terms],
        dtype=np.float64,
    )

    rows: list[int] = []
    cols: list[int] = []
    vals: list[float] = []
    for doc_idx, d in enumerate(doc_tokens):
        counts = Counter(t for t in d if t in vocab)
        if not counts:
            continue
        for t, c in counts.items():
            ci = vocab[t]
            rows.append(doc_idx)
            cols.append(ci)
            vals.append((1.0 + math.log(c)) * idf[ci])

    if not vals:
        return [0.0] * n_docs

    X = sparse.csr_matrix((vals, (rows, cols)), shape=(n_docs, n_vocab), dtype=np.float64)
    # L2-normalize TF-IDF rows before SVD
    row_norms = np.sqrt(np.asarray(X.multiply(X).sum(axis=1)).ravel())
    row_norms[row_norms == 0.0] = 1.0
    X = sparse.diags(1.0 / row_norms) @ X

    q_vec = np.zeros(n_vocab, dtype=np.float64)
    for t, c in Counter(query_tokens).items():
        ci = vocab.get(t)
        if ci is not None:
            q_vec[ci] = (1.0 + math.log(c)) * idf[ci]
    q_norm = float(np.linalg.norm(q_vec))
    if q_norm == 0.0:
        return [0.0] * n_docs
    q_vec /= q_norm

    max_k = min(n_components, n_docs - 1, n_vocab - 1)
    if max_k < 2:
        # Degenerate tiny corpus: exact TF-IDF cosine
        sims = np.asarray(X @ q_vec).ravel()
        return [float(x) for x in sims]

    try:
        if n_docs <= 70 and n_vocab <= 600:
            dense_X = X.toarray()
            u, s, vt = np.linalg.svd(dense_X, full_matrices=False)
            k = min(max_k, len(s))
            u, s, vt = u[:, :k], s[:k], vt[:k, :]
        else:
            u, s, vt = svds(X, k=max_k)
        # Project documents and query into latent space
        doc_emb = u * s[np.newaxis, :]
        q_emb = vt @ q_vec
        q_emb_norm = float(np.linalg.norm(q_emb))
        if q_emb_norm == 0.0:
            sims = np.asarray(X @ q_vec).ravel()
            return [float(x) for x in sims]
        q_emb /= q_emb_norm
        d_norms = np.linalg.norm(doc_emb, axis=1)
        d_norms[d_norms == 0.0] = 1.0
        doc_emb /= d_norms[:, np.newaxis]
        sims = doc_emb @ q_emb
        return [float(x) for x in sims]
    except Exception:
        sims = np.asarray(X @ q_vec).ravel()
        return [float(x) for x in sims]


# ---------------------------------------------------------------------------
# Per-(repo_dir, eval_sha) bounded LRU cache for fast zero-leakage snapshots
# ---------------------------------------------------------------------------

@dataclass
class _RepoCacheEntry:
    code_files: list[str]
    path_tokens: list[list[str]] | None = None
    blobs: dict[str, list[str]] = field(default_factory=dict)
    ast_entities: dict[str, list[Entity]] = field(default_factory=dict)
    grep_cache: dict[tuple[str, ...], list[str]] = field(default_factory=dict)
    static_pool_cache: dict[tuple[tuple[str, ...], tuple[str, ...], int], tuple[list[str], list[str]]] = field(default_factory=dict)


class _SnapshotCache:
    """Small bounded LRU cache (3 repos) shared across baselines on the same PR."""

    def __init__(self, max_repos: int = 4) -> None:
        self._max = max_repos
        self._entries: OrderedDict[tuple[str, str], _RepoCacheEntry] = OrderedDict()
        self._diff_cache: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._subj_cache: OrderedDict[tuple[str, str, str], str] = OrderedDict()

    def get(self, repo_dir: Path, eval_sha: str) -> _RepoCacheEntry:
        key = (str(repo_dir), eval_sha)
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
            return entry
        all_paths = _run_git(repo_dir, "ls-tree", "-r", "--name-only", eval_sha).splitlines()
        code_files = [norm_path(p) for p in all_paths if p.strip() and _is_code_file(p)]
        entry = _RepoCacheEntry(code_files=code_files)
        self._entries[key] = entry
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)
        return entry

    def get_path_tokens(self, repo_dir: Path, eval_sha: str) -> list[list[str]]:
        entry = self.get(repo_dir, eval_sha)
        if entry.path_tokens is None:
            # Fast lowercase split on separators for 25k-file repos
            entry.path_tokens = [
                [
                    tok
                    for tok in re.split(r"[/._\-]+", p.lower())
                    if len(tok) >= 2 and tok not in _STOP_SYMBOLS
                ]
                for p in entry.code_files
            ]
        return entry.path_tokens

    def get_blobs(
        self,
        repo_dir: Path,
        eval_sha: str,
        paths: Sequence[str],
        *,
        max_lines: int = 220,
    ) -> dict[str, list[str]]:
        entry = self.get(repo_dir, eval_sha)
        missing = [p for p in dict.fromkeys(paths) if p not in entry.blobs]
        if missing:
            fetched = _batch_read_git_blobs(repo_dir, eval_sha, missing, max_lines=max_lines)
            entry.blobs.update(fetched)
        return {p: entry.blobs.get(p, []) for p in paths}

    def get_ast_entities(
        self,
        repo_dir: Path,
        eval_sha: str,
        paths: Sequence[str],
        *,
        max_lines: int = 220,
    ) -> dict[str, list[Entity]]:
        entry = self.get(repo_dir, eval_sha)
        blobs = self.get_blobs(repo_dir, eval_sha, paths, max_lines=max_lines)
        for p in paths:
            if p in entry.ast_entities:
                continue
            lines = blobs.get(p, [])
            if not lines:
                entry.ast_entities[p] = []
                continue
            try:
                raw = ("\n".join(lines) + "\n").encode("utf-8", errors="replace")
                tree = extract_ast_entities(raw, p)
                ents = [
                    e
                    for e in tree.entities.values()
                    if e.kind not in _CONTAINER_KINDS and not e.synthetic and e.name != "<module>"
                ]
                entry.ast_entities[p] = ents
            except Exception:
                entry.ast_entities[p] = []
        return {p: entry.ast_entities.get(p, []) for p in paths}

    def get_grep(
        self,
        repo_dir: Path,
        eval_sha: str,
        terms: Sequence[str],
        *,
        limit: int = 180,
    ) -> list[str]:
        entry = self.get(repo_dir, eval_sha)
        key = tuple(t for t in terms if t and len(t) >= 4)[:12]
        if not key:
            return []
        if key not in entry.grep_cache:
            entry.grep_cache[key] = _git_grep_files_at_sha(repo_dir, eval_sha, key, limit=limit)
        return entry.grep_cache[key]

    def get_diff(self, repo_dir: Path, base_sha: str, head_sha: str) -> str:
        key = (str(repo_dir), base_sha, head_sha)
        val = self._diff_cache.get(key)
        if val is not None:
            self._diff_cache.move_to_end(key)
            return val
        val = _run_git(repo_dir, "diff", "--unified=3", f"{base_sha}..{head_sha}")
        self._diff_cache[key] = val
        while len(self._diff_cache) > 8:
            self._diff_cache.popitem(last=False)
        return val

    def get_pr_subject(self, repo_dir: Path, base_sha: str, head_sha: str) -> str:
        key = (str(repo_dir), base_sha, head_sha)
        val = self._subj_cache.get(key)
        if val is not None:
            self._subj_cache.move_to_end(key)
            return val
        val = _run_git(repo_dir, "log", "-n", "10", "--format=%s", f"{base_sha}..{head_sha}")
        self._subj_cache[key] = val
        while len(self._subj_cache) > 8:
            self._subj_cache.popitem(last=False)
        return val


_SNAPSHOT_CACHE = _SnapshotCache(max_repos=4)


def _seed_diff_text(query: QueryInstance, repo_dir: Path, *, max_chars: int = 12000) -> str:
    """Return the unified diff restricted strictly to ``query.seed_files`` (never held-out files)."""
    seed_set = set(query.seed_files)
    if not seed_set:
        return ""
    full_diff = _SNAPSHOT_CACHE.get_diff(repo_dir, query.base_sha, query.head_sha)
    out_lines: list[str] = []
    keep = False
    total = 0
    for line in full_diff.splitlines():
        if line.startswith("diff --git "):
            keep = False
            parts = line.split()
            if len(parts) >= 4:
                bpath = norm_path(parts[3][2:] if parts[3].startswith("b/") else parts[3])
                keep = bpath in seed_set
        if keep:
            out_lines.append(line)
            total += len(line) + 1
            if total >= max_chars:
                break
    return "\n".join(out_lines)


def _extract_seed_identifiers(
    seed_blobs: dict[str, list[str]],
    seed_entities: dict[str, list[Entity]],
    extra_text: str,
    *,
    max_grep_terms: int = 16,
) -> list[str]:
    """Select distinctive identifier terms from seed files/entities for fast static grep."""
    counts: Counter[str] = Counter()
    # Prioritize defined AST symbol names and imported stems
    for ents in seed_entities.values():
        for e in ents:
            if len(e.name) >= 4 and e.name.lower() not in _STOP_SYMBOLS:
                counts[e.name] += 5
    for lines in seed_blobs.values():
        src = "\n".join(lines[:180])
        for m in _IMPORT_RE.findall(src):
            leaf = m.replace("\\", "/").split("/")[-1].split(".")[-1].split("::")[-1]
            if len(leaf) >= 4 and leaf.lower() not in _STOP_SYMBOLS:
                counts[leaf] += 4
        for ident in _IDENT_RE.findall(src):
            if len(ident) >= 5 and ident.lower() not in _STOP_SYMBOLS:
                counts[ident] += 1
    for ident in _IDENT_RE.findall(extra_text):
        if len(ident) >= 4 and ident.lower() not in _STOP_SYMBOLS:
            counts[ident] += 4
    return [term for term, _ in counts.most_common(max_grep_terms)]


def _git_grep_files_at_sha(
    repo_dir: Path,
    eval_sha: str,
    terms: Sequence[str],
    *,
    limit: int = 200,
) -> list[str]:
    """Run one fast fixed-string OR ``git grep -l -I -F`` over the entire tree at ``eval_sha``."""
    clean = [t for t in terms if t and len(t) >= 4][:14]
    if not clean:
        return []
    args = ["git", "-C", str(repo_dir), "grep", "-l", "-I", "-F"]
    for t in clean:
        args.extend(["-e", t])
    args.append(eval_sha)
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return []
    if proc.returncode not in (0, 1):
        return []
    prefix = f"{eval_sha}:"
    out: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith(prefix):
            p = norm_path(line[len(prefix) :])
            if _is_code_file(p):
                out.append(p)
                if len(out) >= limit:
                    break
    return out


def _select_static_candidate_pool(
    query: QueryInstance,
    repo_dir: Path,
    *,
    max_candidates: int = 350,
    full_repo_threshold: int = 500,
) -> tuple[list[str], list[str], dict[str, list[str]], dict[str, list[Entity]]]:
    """Build a strictly static (zero-history) candidate pool at ``query.eval_sha``.

    Returns ``(candidate_paths, query_tokens, all_blobs, seed_entities)``.
    """
    eval_sha = query.eval_sha
    entry = _SNAPSHOT_CACHE.get(repo_dir, eval_sha)
    exclude = set(query.excluded_files)
    seed_files = [p for p in query.seed_files if p]

    seed_blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, eval_sha, seed_files, max_lines=200)
    seed_ents = _SNAPSHOT_CACHE.get_ast_entities(repo_dir, eval_sha, seed_files, max_lines=200)

    pool_key = (tuple(seed_files), tuple(sorted(exclude)), max_candidates)
    cached_pool = entry.static_pool_cache.get(pool_key)
    if cached_pool is not None:
        candidates, q_tokens = cached_pool
        cand_blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, eval_sha, candidates, max_lines=160)
        all_blobs = dict(seed_blobs)
        all_blobs.update(cand_blobs)
        return candidates, q_tokens, all_blobs, seed_ents

    seed_diff = _seed_diff_text(query, repo_dir, max_chars=8000)

    # Build query tokens strictly from seed files at eval_sha + seed-file diff (zero held-out info)
    q_tokens: list[str] = code_tokenize(seed_diff)[:300]
    for sf in seed_files:
        q_tokens.extend(path_tokenize(sf))
        for e in seed_ents.get(sf, []):
            q_tokens.extend(code_tokenize(e.qualname))
        lines = seed_blobs.get(sf, [])
        if lines:
            q_tokens.extend(code_tokenize("\n".join(lines[:120]))[:250])

    eligible = [p for p in entry.code_files if p not in exclude]
    if len(eligible) <= full_repo_threshold:
        candidates = eligible
    else:
        seen: set[str] = set()
        candidates = []

        def add_path(p: str) -> None:
            if p not in exclude and p not in seen and len(candidates) < max_candidates:
                seen.add(p)
                candidates.append(p)

        # 1. Whole-repo static grep at eval_sha for distinctive seed identifiers
        grep_terms = _extract_seed_identifiers(seed_blobs, seed_ents, seed_diff)
        for p in _SNAPSHOT_CACHE.get_grep(repo_dir, eval_sha, grep_terms, limit=180):
            add_path(p)

        # 2. Same-directory & parent-directory siblings of seed files
        seed_dirs = {str(Path(sf).parent).replace("\\", "/") for sf in seed_files}
        parent_dirs = {str(Path(d).parent).replace("\\", "/") for d in seed_dirs if d not in (".", "")}
        for p in eligible:
            d = str(Path(p).parent).replace("\\", "/")
            if d in seed_dirs:
                add_path(p)
        for p in eligible:
            d = str(Path(p).parent).replace("\\", "/")
            if d in parent_dirs and len(candidates) < max_candidates - 60:
                add_path(p)

        # 3. Fast path-token overlap over ALL tracked files at eval_sha (cached path tokens)
        if len(candidates) < max_candidates:
            all_ptoks = _SNAPSHOT_CACHE.get_path_tokens(repo_dir, eval_sha)
            p_qset = {
                tok
                for sf in seed_files
                for tok in re.split(r"[/._\-]+", sf.lower())
                if len(tok) >= 2 and tok not in _STOP_SYMBOLS
            }
            if p_qset:
                scored_rem: list[tuple[int, str]] = []
                for p, ptoks in zip(entry.code_files, all_ptoks):
                    if p in exclude or p in seen:
                        continue
                    ov = sum(1 for t in ptoks if t in p_qset)
                    if ov > 0:
                        scored_rem.append((ov, p))
                scored_rem.sort(key=lambda kv: (-kv[0], kv[1]))
                for _, p in scored_rem:
                    if len(candidates) >= max_candidates:
                        break
                    add_path(p)

    entry.static_pool_cache[pool_key] = (candidates, q_tokens)
    cand_blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, eval_sha, candidates, max_lines=160)
    all_blobs = dict(seed_blobs)
    all_blobs.update(cand_blobs)
    return candidates, q_tokens, all_blobs, seed_ents


def _make_file_items(
    ranked_paths: Sequence[tuple[str, float]],
    blobs: dict[str, list[str]],
    *,
    source: str,
    max_lines: int = 60,
    limit: int = 30,
) -> list[RetrievedItem]:
    items: list[RetrievedItem] = []
    for path, sc in ranked_paths[:limit]:
        lines = blobs.get(path, [])
        snippet = f"# {path}\n" + "\n".join(lines[:max_lines])
        items.append(
            RetrievedItem(
                file_path=path,
                start_line=1,
                end_line=max(1, min(len(lines), max_lines)) if lines else max_lines,
                score=float(sc),
                tokens=max(1, count_tokens(snippet)),
                text=snippet,
                source=source,
            )
        )
    return items


def _defect_query_tokens(
    query: QueryInstance, repo_dir: Path, hunks: Sequence[RetrievedItem]
) -> list[str]:
    pr_subj = _SNAPSHOT_CACHE.get_pr_subject(repo_dir, query.base_sha, query.head_sha)
    toks = code_tokenize(pr_subj)
    for sf in query.seed_files:
        toks.extend(path_tokenize(sf))
    for h in hunks:
        first_line = h.text.splitlines()[1] if len(h.text.splitlines()) > 1 else ""
        # Pull function/class header context after closing `@@`
        if "@@" in first_line:
            tail = first_line.split("@@")[-1].strip()
            toks.extend(code_tokenize(tail))
    return toks


# ---------------------------------------------------------------------------
# Baseline 2: BM25 (Lexical)
# ---------------------------------------------------------------------------

class BM25Retriever(BaseRetriever):
    """Code-aware Okapi BM25 retriever (k1=1.5, b=0.75) strictly at ``eval_sha``."""

    name = "bm25"
    description = "Code-tokenized Okapi BM25 (k1=1.5, b=0.75) at pinned snapshot (no history)"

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
        else:
            items = self._repo_search(query, repo_dir)
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        diff_text = _SNAPSHOT_CACHE.get_diff(repo_dir, query.base_sha, query.head_sha)
        hunks = _parse_unified_diff_hunks(diff_text)
        if not hunks:
            return []
        q_toks = _defect_query_tokens(query, repo_dir, hunks)
        d_toks = [code_tokenize(h.text) + path_tokenize(h.file_path) for h in hunks]
        scores = score_bm25(q_toks, d_toks)
        order = sorted(range(len(hunks)), key=lambda i: (-scores[i], i))
        return [
            RetrievedItem(
                file_path=hunks[i].file_path,
                entity_name=hunks[i].entity_name,
                start_line=hunks[i].start_line,
                end_line=hunks[i].end_line,
                score=float(scores[i]),
                tokens=hunks[i].tokens,
                text=hunks[i].text,
                source="bm25_hunk",
            )
            for i in order
        ]

    def _repo_search(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        candidates, q_toks, blobs, _ = _select_static_candidate_pool(query, repo_dir)
        if not candidates:
            return []
        doc_toks = [
            path_tokenize(p) * 2 + code_tokenize("\n".join(blobs.get(p, [])[:160]))
            for p in candidates
        ]
        scores = score_bm25(q_toks, doc_toks)
        ranked = sorted(zip(candidates, scores), key=lambda kv: (-kv[1], kv[0]))
        max_lines = 80 if query.task == "supporting_context" else 60
        return _make_file_items(ranked, blobs, source="bm25_file", max_lines=max_lines, limit=30)


# ---------------------------------------------------------------------------
# Baseline 3: Dense (Subtoken TF-IDF + Truncated SVD / LSA Cosine)
# ---------------------------------------------------------------------------

class DenseLSARetriever(BaseRetriever):
    """Dense latent-subspace (TF-IDF + Truncated SVD) cosine retriever at ``eval_sha``."""

    name = "dense"
    description = "Dense subtoken TF-IDF + Truncated SVD (LSA) cosine retrieval at pinned snapshot"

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
        else:
            items = self._repo_search(query, repo_dir)
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        diff_text = _SNAPSHOT_CACHE.get_diff(repo_dir, query.base_sha, query.head_sha)
        hunks = _parse_unified_diff_hunks(diff_text)
        if not hunks:
            return []
        q_toks = _defect_query_tokens(query, repo_dir, hunks)
        d_toks = [code_tokenize(h.text) + path_tokenize(h.file_path) for h in hunks]
        scores = score_dense_lsa(q_toks, d_toks)
        order = sorted(range(len(hunks)), key=lambda i: (-scores[i], i))
        return [
            RetrievedItem(
                file_path=hunks[i].file_path,
                entity_name=hunks[i].entity_name,
                start_line=hunks[i].start_line,
                end_line=hunks[i].end_line,
                score=float(scores[i]),
                tokens=hunks[i].tokens,
                text=hunks[i].text,
                source="dense_lsa_hunk",
            )
            for i in order
        ]

    def _repo_search(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        candidates, q_toks, blobs, _ = _select_static_candidate_pool(query, repo_dir)
        if not candidates:
            return []
        doc_toks = [
            path_tokenize(p) * 2 + code_tokenize("\n".join(blobs.get(p, [])[:160]))
            for p in candidates
        ]
        scores = score_dense_lsa(q_toks, doc_toks)
        ranked = sorted(zip(candidates, scores), key=lambda kv: (-kv[1], kv[0]))
        max_lines = 80 if query.task == "supporting_context" else 60
        return _make_file_items(ranked, blobs, source="dense_lsa_file", max_lines=max_lines, limit=30)


# ---------------------------------------------------------------------------
# Baseline 4: Static AST Retrieval (Tree-sitter snapshot, NO history, NO graph)
# ---------------------------------------------------------------------------

class StaticASTRetriever(BaseRetriever):
    """Static Tree-sitter AST snapshot retriever (no git history, no call graph)."""

    name = "ast_static"
    description = "Tree-sitter snapshot AST entities & static structural diff (no history)"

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
        else:
            items = self._repo_search(query, repo_dir)
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        changed_spans = get_pr_changed_line_spans(repo_dir, query.base_sha, query.head_sha)
        changed_files = list(changed_spans.keys())
        if not changed_files:
            return []
        head_blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, query.head_sha, changed_files, max_lines=600)
        head_ents = _SNAPSHOT_CACHE.get_ast_entities(repo_dir, query.head_sha, changed_files, max_lines=600)
        base_ents = _SNAPSHOT_CACHE.get_ast_entities(repo_dir, query.base_sha, changed_files, max_lines=600)

        scored: list[tuple[float, RetrievedItem]] = []
        covered_files: set[str] = set()
        for fpath, spans in changed_spans.items():
            b_map = {e.qualname: e for e in base_ents.get(fpath, [])}
            lines = head_blobs.get(fpath, [])
            for e in head_ents.get(fpath, []):
                # Keep only AST entities overlapping modified head lines
                if not any(e.start_line <= he and hs <= e.end_line for hs, he in spans):
                    continue
                b_ent = b_map.get(e.qualname)
                if b_ent is not None and b_ent.content_hash == e.content_hash:
                    # Cosmetic-only AST change (whitespace/comments): skip
                    continue
                sig_changed = b_ent is None or b_ent.signature_hash != e.signature_hash
                is_leaf = not e.is_container
                # Pure static structural priority (signature delta > leaf fn/method > container)
                sc = (4.0 if sig_changed else 2.0) + (1.5 if is_leaf else 0.0) + min(1.0, e.line_count / 80.0)
                snippet = f"--- {e.kind.value} {fpath}::{e.qualname}\n" + _snippet_for_span(
                    lines, e.start_line, e.end_line, max_lines=45
                )
                scored.append(
                    (
                        sc,
                        RetrievedItem(
                            file_path=fpath,
                            entity_name=e.qualname,
                            start_line=e.start_line,
                            end_line=e.end_line,
                            score=sc,
                            tokens=max(1, count_tokens(snippet)),
                            text=snippet,
                            source="ast_static_entity",
                        ),
                    )
                )
                covered_files.add(fpath)

        # Fallback hunks for non-AST or module-only files so recall isn't artificially dropped
        diff_text = _SNAPSHOT_CACHE.get_diff(repo_dir, query.base_sha, query.head_sha)
        for h in _parse_unified_diff_hunks(diff_text):
            if h.file_path not in covered_files:
                scored.append(
                    (
                        0.5,
                        RetrievedItem(
                            file_path=h.file_path,
                            start_line=h.start_line,
                            end_line=h.end_line,
                            score=0.5,
                            tokens=h.tokens,
                            text=h.text,
                            source="ast_static_fallback_hunk",
                        ),
                    )
                )

        scored.sort(key=lambda pair: (-pair[0], pair[1].file_path, pair[1].start_line or 0))
        return [it for _, it in scored]

    def _repo_search(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        candidates, _, blobs, seed_ents = _select_static_candidate_pool(
            query, repo_dir, max_candidates=240
        )
        if not candidates:
            return []
        cand_ents = _SNAPSHOT_CACHE.get_ast_entities(
            repo_dir, query.eval_sha, candidates, max_lines=160
        )

        # Seed AST symbol names & subtokens (pure static definition matching)
        seed_names: set[str] = set()
        seed_subtoks: set[str] = set()
        for sf in query.seed_files:
            seed_subtoks.update(path_tokenize(sf))
            for e in seed_ents.get(sf, []):
                seed_names.add(e.name.lower())
                seed_subtoks.update(code_tokenize(e.qualname))
        seed_diff = _seed_diff_text(query, repo_dir, max_chars=6000)
        seed_subtoks.update(code_tokenize(seed_diff)[:120])

        # Score candidate AST entities directly by symbol/signature overlap
        scored_items: list[tuple[float, RetrievedItem]] = []
        best_file_score: dict[str, float] = {}
        for fpath in candidates:
            ents = cand_ents.get(fpath, [])
            lines = blobs.get(fpath, [])
            p_toks = set(path_tokenize(fpath))
            for e in ents:
                e_low = e.name.lower()
                e_subtoks = set(code_tokenize(e.qualname)) | set(code_tokenize(e.signature))
                exact = 4.0 if e_low in seed_names else 0.0
                inter = len(e_subtoks & seed_subtoks)
                union = len(e_subtoks | seed_subtoks)
                jacc = (inter / union) if union else 0.0
                p_bonus = 0.4 * len(p_toks & seed_subtoks) / max(1, len(p_toks))
                sc = exact + 3.0 * jacc + p_bonus
                if sc <= 0.0:
                    continue
                if sc > best_file_score.get(fpath, 0.0):
                    best_file_score[fpath] = sc
                if query.task == "supporting_context":
                    snippet = f"--- {e.kind.value} {fpath}::{e.qualname}\n" + _snippet_for_span(
                        lines, e.start_line, e.end_line, max_lines=40
                    )
                    scored_items.append(
                        (
                            sc,
                            RetrievedItem(
                                file_path=fpath,
                                entity_name=e.qualname,
                                start_line=e.start_line,
                                end_line=e.end_line,
                                score=sc,
                                tokens=max(1, count_tokens(snippet)),
                                text=snippet,
                                source="ast_static_symbol",
                            ),
                        )
                    )

        if query.task == "supporting_context" and scored_items:
            scored_items.sort(key=lambda pair: (-pair[0], pair[1].file_path, pair[1].start_line or 0))
            return [it for _, it in scored_items[:30]]

        ranked_files = sorted(best_file_score.items(), key=lambda kv: (-kv[1], kv[0]))
        return _make_file_items(ranked_files, blobs, source="ast_static_file", max_lines=60, limit=30)


# ---------------------------------------------------------------------------
# Baseline 5: Static Dependency-Graph k-Hop Traversal (RepoGraph-style)
# ---------------------------------------------------------------------------

def _build_static_dep_graph(
    files: Sequence[str],
    blobs: dict[str, list[str]],
    ent_map: dict[str, list[Entity]],
    *,
    max_symbol_df: int = 12,
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Build a static file-level symbol-definition / reference / import graph.

    Returns ``(adj, in_degree)`` where ``adj[u][v]`` is the static coupling
    weight between files ``u`` and ``v`` (undirected for k-hop diffusion,
    tracking directed reference in-degree separately for defect centrality).
    """
    # Map distinctive AST symbol names & module path stems -> defining files
    sym_to_files: dict[str, set[str]] = defaultdict(set)
    stem_to_files: dict[str, set[str]] = defaultdict(set)
    for f in files:
        stem = Path(f).stem.lower()
        if len(stem) >= 4 and stem not in _STOP_SYMBOLS:
            stem_to_files[stem].add(f)
        for e in ent_map.get(f, []):
            low = e.name.lower()
            if len(low) >= 4 and low not in _STOP_SYMBOLS:
                sym_to_files[low].add(f)

    # Filter ubiquitous symbols (df > max_symbol_df) to suppress false edges
    rare_syms = {s: fs for s, fs in sym_to_files.items() if 1 <= len(fs) <= max_symbol_df}
    rare_stems = {s: fs for s, fs in stem_to_files.items() if 1 <= len(fs) <= 8}

    adj: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    in_deg: dict[str, float] = defaultdict(float)

    for src_file in files:
        lines = blobs.get(src_file, [])
        if not lines:
            continue
        text = "\n".join(lines[:180])
        # 1. Explicit import edges (strong weight)
        for imp in _IMPORT_RE.findall(text):
            leaf = imp.replace("\\", "/").split("/")[-1].split(".")[-1].split("::")[-1].lower()
            targets = rare_stems.get(leaf)
            if targets:
                w = 3.0 / math.sqrt(len(targets))
                for dst in targets:
                    if dst != src_file:
                        adj[src_file][dst] += w
                        adj[dst][src_file] += w * 0.75
                        in_deg[dst] += w

        # 2. Identifier reference edges to rare AST symbol definitions
        idents = {tok.lower() for tok in _IDENT_RE.findall(text) if len(tok) >= 4}
        for ident in idents:
            targets = rare_syms.get(ident)
            if not targets:
                continue
            w = 1.0 / math.sqrt(len(targets))
            for dst in targets:
                if dst != src_file:
                    adj[src_file][dst] += w
                    adj[dst][src_file] += w * 0.6
                    in_deg[dst] += w

    return adj, in_deg


class StaticDepGraphRetriever(BaseRetriever):
    """RepoGraph-style static symbol/import k-hop dependency graph retriever (NO history)."""

    name = "dep_graph"
    description = "Static AST symbol-reference & import 2-hop ego-graph traversal (no history)"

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
        else:
            items = self._repo_search(query, repo_dir)
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        changed_spans = get_pr_changed_line_spans(repo_dir, query.base_sha, query.head_sha)
        changed_files = list(changed_spans.keys())
        if not changed_files:
            return []
        # Gather 1-hop static neighbor files at head_sha to measure caller in-degree
        head_blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, query.head_sha, changed_files, max_lines=300)
        head_ents = _SNAPSHOT_CACHE.get_ast_entities(repo_dir, query.head_sha, changed_files, max_lines=300)
        pr_subj = _SNAPSHOT_CACHE.get_pr_subject(repo_dir, query.base_sha, query.head_sha)
        grep_terms = _extract_seed_identifiers(head_blobs, head_ents, pr_subj, max_grep_terms=12)
        neighbor_files = _SNAPSHOT_CACHE.get_grep(repo_dir, query.head_sha, grep_terms, limit=100)
        graph_files = list(dict.fromkeys([*changed_files, *neighbor_files]))
        all_blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, query.head_sha, graph_files, max_lines=180)
        all_ents = _SNAPSHOT_CACHE.get_ast_entities(repo_dir, query.head_sha, graph_files, max_lines=180)

        # Count distinct external files referencing each changed entity's symbol name
        ext_ident_sets = {
            f: {t.lower() for t in _IDENT_RE.findall("\n".join(all_blobs.get(f, [])[:180]))}
            for f in graph_files
        }
        _, in_deg = _build_static_dep_graph(graph_files, all_blobs, all_ents)

        scored: list[tuple[float, RetrievedItem]] = []
        covered_files: set[str] = set()
        for fpath, spans in changed_spans.items():
            lines = head_blobs.get(fpath, [])
            for e in head_ents.get(fpath, []):
                if not any(e.start_line <= he and hs <= e.end_line for hs, he in spans):
                    continue
                low = e.name.lower()
                ref_files = sum(
                    1 for of, idset in ext_ident_sets.items() if of != fpath and low in idset
                )
                sc = 2.0 * math.log1p(ref_files) + 0.5 * math.log1p(in_deg.get(fpath, 0.0)) + (
                    0.5 if not e.is_container else 0.0
                )
                snippet = f"--- {e.kind.value} {fpath}::{e.qualname} (refs={ref_files})\n" + _snippet_for_span(
                    lines, e.start_line, e.end_line, max_lines=45
                )
                scored.append(
                    (
                        sc,
                        RetrievedItem(
                            file_path=fpath,
                            entity_name=e.qualname,
                            start_line=e.start_line,
                            end_line=e.end_line,
                            score=sc,
                            tokens=max(1, count_tokens(snippet)),
                            text=snippet,
                            source="dep_graph_entity",
                        ),
                    )
                )
                covered_files.add(fpath)

        diff_text = _SNAPSHOT_CACHE.get_diff(repo_dir, query.base_sha, query.head_sha)
        for h in _parse_unified_diff_hunks(diff_text):
            if h.file_path not in covered_files:
                sc = 0.25 + 0.25 * math.log1p(in_deg.get(h.file_path, 0.0))
                scored.append(
                    (
                        sc,
                        RetrievedItem(
                            file_path=h.file_path,
                            start_line=h.start_line,
                            end_line=h.end_line,
                            score=sc,
                            tokens=h.tokens,
                            text=h.text,
                            source="dep_graph_fallback_hunk",
                        ),
                    )
                )

        scored.sort(key=lambda pair: (-pair[0], pair[1].file_path, pair[1].start_line or 0))
        return [it for _, it in scored]

    def _repo_search(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        candidates, _, blobs, seed_ents = _select_static_candidate_pool(
            query, repo_dir, max_candidates=240
        )
        if not candidates:
            return []
        seed_files = [p for p in query.seed_files if p]
        all_files = list(dict.fromkeys([*seed_files, *candidates]))
        cand_ents = _SNAPSHOT_CACHE.get_ast_entities(
            repo_dir, query.eval_sha, candidates, max_lines=160
        )
        ent_map = dict(seed_ents)
        ent_map.update(cand_ents)

        adj, _ = _build_static_dep_graph(all_files, blobs, ent_map)

        # 2-hop Personalized PageRank / degree-normalized random walk from seed files
        scores: dict[str, float] = defaultdict(float)
        hop1: dict[str, float] = defaultdict(float)
        for sf in seed_files:
            nbrs = adj.get(sf)
            if not nbrs:
                continue
            deg = sum(nbrs.values())
            if deg <= 0.0:
                continue
            for v, w in nbrs.items():
                p = w / deg
                hop1[v] += p
                scores[v] += 1.0 * p

        # Second hop (damped by 0.45)
        for u, mass in hop1.items():
            nbrs = adj.get(u)
            if not nbrs:
                continue
            deg = sum(nbrs.values())
            if deg <= 0.0:
                continue
            for v, w in nbrs.items():
                scores[v] += 0.45 * mass * (w / deg)

        exclude = set(query.excluded_files)
        ranked = sorted(
            [(p, scores.get(p, 0.0)) for p in candidates if p not in exclude and scores.get(p, 0.0) > 0.0],
            key=lambda kv: (-kv[1], kv[0]),
        )
        max_lines = 80 if query.task == "supporting_context" else 60
        return _make_file_items(ranked, blobs, source="dep_graph_2hop", max_lines=max_lines, limit=30)


# ---------------------------------------------------------------------------
# Baseline 6: File-Level History-Aware Retrieval (NO persistent AST EIDs)
# ---------------------------------------------------------------------------

class FileHistoryRetriever(BaseRetriever):
    """File-level git history baseline (recency/size-weighted co-change + bug churn, NO AST EIDs)."""

    name = "history_file"
    description = "File-level git history (recency- & size-weighted co-change + bug churn, no AST EIDs)"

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
        else:
            items = self._repo_search(query, repo_dir)
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=items,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            total_tokens=sum(it.tokens for it in items),
        )

    def _defect_triage(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        diff_text = _SNAPSHOT_CACHE.get_diff(repo_dir, query.base_sha, query.head_sha)
        hunks = _parse_unified_diff_hunks(diff_text)
        if not hunks:
            return []
        changed_files = list(dict.fromkeys(h.file_path for h in hunks))
        # Strictly at base_sha: recency-weighted file churn + bugfix commit score
        log_out = _run_git(
            repo_dir,
            "log",
            "-n",
            "200",
            "--format=---C---%s",
            "--name-only",
            query.base_sha,
            "--",
            *changed_files[:30],
        )
        file_score: dict[str, float] = defaultdict(float)
        commit_idx = -1
        is_bugfix = False
        for line in log_out.splitlines():
            if line.startswith("---C---"):
                commit_idx += 1
                is_bugfix = bool(_BUGFIX_RE.search(line[7:]))
            elif line.strip():
                p = norm_path(line.strip())
                decay = 0.96 ** commit_idx
                file_score[p] += decay * (2.5 if is_bugfix else 1.0)

        order = sorted(
            range(len(hunks)),
            key=lambda i: (-file_score.get(hunks[i].file_path, 0.0), i),
        )
        return [
            RetrievedItem(
                file_path=hunks[i].file_path,
                start_line=hunks[i].start_line,
                end_line=hunks[i].end_line,
                score=float(file_score.get(hunks[i].file_path, 0.0)),
                tokens=hunks[i].tokens,
                text=hunks[i].text,
                source="history_file_churn",
            )
            for i in order
        ]

    def _repo_search(self, query: QueryInstance, repo_dir: Path) -> list[RetrievedItem]:
        exclude = set(query.excluded_files)
        seed_files = [p for p in query.seed_files if p]
        at_sha = query.eval_sha  # Strictly base_sha!
        scores: dict[str, float] = defaultdict(float)
        q_toks = set(t for sf in seed_files for t in path_tokenize(sf))

        if seed_files:
            # Step 1: commit SHAs touching seed_files strictly at <= base_sha
            shas_out = _run_git(
                repo_dir,
                "log",
                "-n",
                "120",
                "--format=%H",
                at_sha,
                "--",
                *seed_files[:25],
            )
            commit_shas = [s.strip() for s in shas_out.splitlines() if s.strip()][:80]
            commits: list[tuple[str, list[str]]] = []
            if commit_shas:
                # Step 2: ALL files touched in those commits (strictly <= base_sha)
                show_out = _run_git(
                    repo_dir,
                    "show",
                    "--name-only",
                    "--format=---C---%H\t%s",
                    *commit_shas,
                )
                cur_msg = ""
                cur_files: list[str] = []
                for line in show_out.splitlines():
                    if line.startswith("---C---"):
                        if cur_files:
                            commits.append((cur_msg, cur_files))
                        parts = line[7:].split("\t", 1)
                        cur_msg = parts[1] if len(parts) > 1 else ""
                        cur_files = []
                    elif line.strip():
                        cur_files.append(norm_path(line.strip()))
                if cur_files:
                    commits.append((cur_msg, cur_files))

            seed_set = set(seed_files)
            for rank_idx, (msg, cfiles) in enumerate(commits):
                if not (2 <= len(cfiles) <= 50):
                    continue
                n_seed_hit = sum(1 for f in cfiles if f in seed_set)
                if n_seed_hit == 0:
                    continue
                decay = 0.97 ** rank_idx
                size_norm = 1.0 / math.sqrt(len(cfiles))
                msg_toks = set(code_tokenize(msg))
                msg_boost = 1.0 + 0.5 * len(msg_toks & q_toks) / max(1, len(q_toks)) if q_toks else 1.0
                w = decay * size_norm * (1.0 + 0.3 * (n_seed_hit - 1)) * msg_boost
                for f in cfiles:
                    if f not in exclude:
                        scores[f] += w

        # Filter to files that actually exist at at_sha
        entry = _SNAPSHOT_CACHE.get(repo_dir, at_sha)
        live_set = set(entry.code_files)
        ranked = sorted(
            [(p, sc) for p, sc in scores.items() if p in live_set and p not in exclude],
            key=lambda kv: (-kv[1], kv[0]),
        )[:30]
        blobs = _SNAPSHOT_CACHE.get_blobs(repo_dir, at_sha, [p for p, _ in ranked], max_lines=80)
        max_lines = 80 if query.task == "supporting_context" else 60
        return _make_file_items(ranked, blobs, source="history_file_cochange", max_lines=max_lines, limit=30)


# ---------------------------------------------------------------------------
# Baseline 7: Hybrid Non-Evolutionary Retrieval (RRF over BM25 + Dense + DepGraph)
# ---------------------------------------------------------------------------

def rrf_fuse(
    ranked_lists: Sequence[Sequence[RetrievedItem]],
    *,
    k: int = 60,
    key_mode: str = "span",
) -> list[RetrievedItem]:
    """Reciprocal Rank Fusion (k=60) over multiple ranked item lists."""
    rrf_scores: dict[tuple[Any, ...], float] = defaultdict(float)
    best_item: dict[tuple[Any, ...], RetrievedItem] = {}

    for rlist in ranked_lists:
        seen_in_list: set[tuple[Any, ...]] = set()
        rank = 0
        for it in rlist:
            key = (
                (it.file_path, it.start_line, it.end_line)
                if key_mode == "span"
                else (it.file_path,)
            )
            if key in seen_in_list:
                continue
            seen_in_list.add(key)
            rank += 1
            rrf_scores[key] += 1.0 / (k + rank)
            if key not in best_item or it.tokens < best_item[key].tokens:
                best_item[key] = it

    ordered_keys = sorted(rrf_scores.keys(), key=lambda ky: (-rrf_scores[ky], ky[0]))
    fused: list[RetrievedItem] = []
    for ky in ordered_keys:
        base = best_item[ky]
        fused.append(
            RetrievedItem(
                file_path=base.file_path,
                entity_name=base.entity_name,
                eid=base.eid,
                start_line=base.start_line,
                end_line=base.end_line,
                score=float(rrf_scores[ky]),
                tokens=base.tokens,
                text=base.text,
                source="hybrid_rrf",
            )
        )
    return fused


class HybridRRFRetriever(BaseRetriever):
    """Combined non-evolutionary baseline: RRF (k=60) over BM25 + Dense + Static Dep-Graph."""

    name = "hybrid"
    description = "Non-evolutionary Hybrid RRF (k=60) over bm25 + dense + dep_graph"

    def __init__(self) -> None:
        self._bm25 = BM25Retriever()
        self._dense = DenseLSARetriever()
        self._dep = StaticDepGraphRetriever()

    def retrieve(
        self,
        query: QueryInstance,
        repo_dir: Path,
        *,
        max_budget: int = 6000,
    ) -> RetrievalOutput:
        t0 = time.perf_counter()
        out_bm25 = self._bm25.retrieve(query, repo_dir, max_budget=max_budget)
        out_dense = self._dense.retrieve(query, repo_dir, max_budget=max_budget)
        out_dep = self._dep.retrieve(query, repo_dir, max_budget=max_budget)

        key_mode = "span" if query.task == "defect_triage" else "file"
        fused = rrf_fuse([out_bm25.items, out_dense.items, out_dep.items], k=60, key_mode=key_mode)
        if query.task != "defect_triage":
            fused = fused[:30]
        return RetrievalOutput(
            retriever=self.name,
            query_id=query.query_id,
            task=query.task,
            items=fused,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            total_tokens=sum(it.tokens for it in fused),
        )


def register_all_baselines() -> None:
    """Register all six Sprint 1 offline IR baselines in ``RETRIEVER_REGISTRY``."""
    for cls in (
        BM25Retriever,
        DenseLSARetriever,
        StaticASTRetriever,
        StaticDepGraphRetriever,
        FileHistoryRetriever,
        HybridRRFRetriever,
    ):
        register_retriever(cls)


register_all_baselines()
