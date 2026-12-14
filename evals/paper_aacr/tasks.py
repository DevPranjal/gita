"""AACR-Bench v2 stratified manifest builder, zero-leakage git fetcher, and Schema v4 indexer."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
AACR_V2_DATASET = Path(
    os.environ.get(
        "GITA_AACR_DATASET",
        str(REPO_ROOT / "evals" / "runs" / "aacr-bench" / "dataset" / "v2" / "positive_samples.json"),
    )
)
BENCH_ROOT = Path(
    os.environ.get(
        "GITA_AACR_BENCH_DIR",
        str(REPO_ROOT / "evals" / "runs" / "paper_aacr"),
    )
)
REPOS_ROOT = BENCH_ROOT / "repos"
DEFAULT_MANIFEST = Path(__file__).parent / "manifest_v2_40.json"
FULL_MANIFEST = Path(__file__).parent / "manifest_v2_151.json"

# All 10 AACR-Bench v2 languages now have native Tree-sitter AST support in Gita.
NATIVE_AST_LANGUAGES = frozenset(
    {"Python", "TypeScript", "Go", "C++", "JavaScript", "C#", "Rust", "Java", "C", "PHP"}
)

# Max PRs per repository so no single repository dominates the benchmark.
MAX_PER_REPO = 3
DEFAULT_SEED = 202604
DEFAULT_HISTORY_DEPTH = 80
MAX_HISTORY_DEPTH = 200


@dataclass
class PRTask:
    task_id: str
    owner: str
    repo: str
    pr_number: int
    pr_url: str
    language: str
    pr_category: str
    source_commit: str
    target_commit: str
    base_sha: str  # Exact merge-base (resolved via GitHub API or local git)
    head_sha: str  # Always target_commit (PR head)
    change_line_count: int
    max_context_level: str  # "Repo Level" | "File Level" | "Diff Level"
    context_counts: dict[str, int]
    category_counts: dict[str, int]
    num_comments: int
    comment_files: list[str]
    comments: list[dict[str, Any]]
    is_smoke: bool = False


def parse_pr_url(url: str) -> tuple[str, str, int]:
    m = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)/?$", url.strip())
    if not m:
        raise ValueError(f"Unrecognized GitHub PR URL: {url}")
    return m.group(1), m.group(2), int(m.group(3))


def _max_context_level(comments: list[dict[str, Any]]) -> str:
    levels = {c.get("context", "") for c in comments}
    if "Repo Level" in levels:
        return "Repo Level"
    if "File Level" in levels:
        return "File Level"
    return "Diff Level"


def resolve_merge_base_github(
    owner: str, repo: str, source_commit: str, target_commit: str
) -> str | None:
    """Resolve exact 3-dot merge-base SHA via GitHub Compare API (`gh api`)."""
    endpoint = f"repos/{owner}/{repo}/compare/{source_commit}...{target_commit}"
    try:
        cp = subprocess.run(
            ["gh", "api", endpoint, "--jq", ".merge_base_commit.sha"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if cp.returncode == 0:
            sha = cp.stdout.strip()
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
    except Exception:
        pass
    return None


def build_stratified_manifest(
    dataset_path: Path = AACR_V2_DATASET,
    target_n: int = 40,
    seed: int = DEFAULT_SEED,
    out_path: Path = DEFAULT_MANIFEST,
    resolve_merge_bases: bool = True,
) -> dict[str, Any]:
    """Deterministically select a stratified, non-cherry-picked AACR-Bench v2 manifest.

    Stratification policy (zero cherry-picking, fixed seed):
    - Eligible pool: AACR-Bench v2 PRs in Gita's native AST languages
      (``manifest_v2_40.json`` was frozen on the initial 7 languages; use
      ``build_full_manifest`` / ``manifest_v2_151.json`` for all 10 languages
      including Java, C, and PHP) with 1 <= comments <= 25 and
      change_line_count <= 2500 (so diffs fit realistic single-PR review scope).
    - Target composition for target_n=40:
        * 24 Repo Level PRs (PRs containing >=1 Repo Level comment)
        * 10 File Level PRs (max context == File Level)
        *  6 Diff Level PRs (max context == Diff Level)
    - Round-robin across eligible native languages within each stratum (shuffled by seed),
      enforcing <= MAX_PER_REPO PRs per repository so languages and diverse repos
      are represented fairly.
    - Smoke subset (3 PRs): deterministically picks the first 3 Repo Level PRs from
      3 distinct languages (Python, TypeScript, Go) with moderate diff size (<= 800 lines)
      and >= 2 reference comments.
    """
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    rng = random.Random(seed)

    pool: list[dict[str, Any]] = []
    for rec in raw:
        lang = rec.get("project_main_language", "")
        if lang not in NATIVE_AST_LANGUAGES:
            continue
        comments = [c for c in (rec.get("comments") or []) if (c.get("note") or "").strip()]
        if not comments:
            continue
        lines = int(rec.get("change_line_count") or 0)
        if lines <= 0 or lines > 2500:
            continue
        owner, repo, pr_num = parse_pr_url(rec["githubPrUrl"])
        pool.append(
            {
                "rec": rec,
                "owner": owner,
                "repo": repo,
                "repo_key": f"{owner}/{repo}",
                "pr_number": pr_num,
                "task_id": f"{owner}__{repo}__{pr_num}",
                "language": lang,
                "max_context": _max_context_level(comments),
                "comments": comments,
                "lines": lines,
            }
        )

    # Sort deterministically before shuffling so order is platform-independent
    pool.sort(key=lambda x: x["task_id"])

    quotas = {
        "Repo Level": round(target_n * 0.60),
        "File Level": round(target_n * 0.25),
        "Diff Level": target_n - round(target_n * 0.60) - round(target_n * 0.25),
    }

    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    repo_counts: Counter[str] = Counter()

    def _pick_from_stratum(level: str, quota: int) -> None:
        by_lang: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in pool:
            if item["max_context"] == level and item["task_id"] not in selected_ids:
                by_lang[item["language"]].append(item)
        langs = sorted(by_lang.keys())
        for lang in langs:
            rng.shuffle(by_lang[lang])
        rng.shuffle(langs)

        picked = 0
        progress = True
        while picked < quota and progress:
            progress = False
            for lang in langs:
                if picked >= quota:
                    break
                bucket = by_lang[lang]
                while bucket:
                    cand = bucket.pop(0)
                    if repo_counts[cand["repo_key"]] >= MAX_PER_REPO:
                        continue
                    selected.append(cand)
                    selected_ids.add(cand["task_id"])
                    repo_counts[cand["repo_key"]] += 1
                    picked += 1
                    progress = True
                    break

    for level in ("Repo Level", "File Level", "Diff Level"):
        _pick_from_stratum(level, quotas[level])

    # Top up if any stratum had fewer eligible PRs than quota
    if len(selected) < target_n:
        remaining = [x for x in pool if x["task_id"] not in selected_ids]
        rng.shuffle(remaining)
        for cand in remaining:
            if len(selected) >= target_n:
                break
            if repo_counts[cand["repo_key"]] >= MAX_PER_REPO:
                continue
            selected.append(cand)
            selected_ids.add(cand["task_id"])
            repo_counts[cand["repo_key"]] += 1

    # Shuffle final evaluation order (interleaving Repo/File/Diff & languages)
    # so pilot (n=10) and midpoint (n=20) are representative stratified slices!
    rng.shuffle(selected)

    # Pick deterministic 3-PR smoke set: 1 Python, 1 TypeScript, 1 Go, all Repo Level,
    # <= 800 changed lines, >= 2 comments — move them to indices 0, 1, 2 so smoke
    # results seamlessly carry into the full run without duplicate work.
    smoke_langs = ["Python", "TypeScript", "Go"]
    smoke_items: list[dict[str, Any]] = []
    for slang in smoke_langs:
        for cand in selected:
            if (
                cand["language"] == slang
                and cand["max_context"] == "Repo Level"
                and cand["lines"] <= 800
                and len(cand["comments"]) >= 2
                and cand not in smoke_items
            ):
                smoke_items.append(cand)
                break
    smoke_ids = {x["task_id"] for x in smoke_items}
    ordered = smoke_items + [x for x in selected if x["task_id"] not in smoke_ids]

    tasks: list[PRTask] = []
    for cand in ordered:
        rec = cand["rec"]
        owner, repo, pr_num = cand["owner"], cand["repo"], cand["pr_number"]
        src_sha = rec["source_commit"]
        tgt_sha = rec["target_commit"]
        base_sha = src_sha
        if resolve_merge_bases:
            mb = resolve_merge_base_github(owner, repo, src_sha, tgt_sha)
            if mb:
                base_sha = mb

        ctx_counts = dict(Counter(c.get("context", "Unknown") for c in cand["comments"]))
        cat_counts = dict(Counter(c.get("category", "Unknown") for c in cand["comments"]))
        files = sorted({str(c.get("path", "")).lstrip("./").replace("\\", "/") for c in cand["comments"] if c.get("path")})

        tasks.append(
            PRTask(
                task_id=cand["task_id"],
                owner=owner,
                repo=repo,
                pr_number=pr_num,
                pr_url=rec["githubPrUrl"],
                language=cand["language"],
                pr_category=rec.get("category", ""),
                source_commit=src_sha,
                target_commit=tgt_sha,
                base_sha=base_sha,
                head_sha=tgt_sha,
                change_line_count=cand["lines"],
                max_context_level=cand["max_context"],
                context_counts=ctx_counts,
                category_counts=cat_counts,
                num_comments=len(cand["comments"]),
                comment_files=files,
                comments=cand["comments"],
                is_smoke=cand["task_id"] in smoke_ids,
            )
        )

    manifest = {
        "schema": "aacr_v2_paired_manifest_v1",
        "dataset": str(dataset_path),
        "seed": seed,
        "count": len(tasks),
        "smoke_task_ids": [t.task_id for t in tasks if t.is_smoke],
        "summary": {
            "languages": dict(Counter(t.language for t in tasks)),
            "max_context_levels": dict(Counter(t.max_context_level for t in tasks)),
            "unique_repos": len({f"{t.owner}/{t.repo}" for t in tasks}),
            "total_reference_comments": sum(t.num_comments for t in tasks),
            "comment_contexts": dict(
                Counter(c.get("context", "Unknown") for t in tasks for c in t.comments)
            ),
            "comment_categories": dict(
                Counter(c.get("category", "Unknown") for t in tasks for c in t.comments)
            ),
        },
        "tasks": [asdict(t) for t in tasks],
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def build_full_manifest(
    dataset_path: Path = AACR_V2_DATASET,
    base_manifest_path: Path = DEFAULT_MANIFEST,
    out_path: Path = FULL_MANIFEST,
    resolve_merge_bases: bool = True,
) -> dict[str, Any]:
    """Build deterministic manifest covering all 151 AACR-Bench v2 PRs across all 10 languages.

    Preserves the 40 entries from ``base_manifest_path`` first (keeping their
    exact resolved ``base_sha`` and smoke flags), then appends all remaining
    PRs in deterministic ``task_id`` order.
    """
    from concurrent.futures import ThreadPoolExecutor

    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    existing_tasks: list[dict[str, Any]] = []
    existing_by_id: dict[str, dict[str, Any]] = {}
    if base_manifest_path.exists():
        base_manifest = json.loads(base_manifest_path.read_text(encoding="utf-8"))
        existing_tasks = list(base_manifest.get("tasks") or [])
        existing_by_id = {t["task_id"]: t for t in existing_tasks}

    pending: list[dict[str, Any]] = []
    for rec in raw:
        comments = [c for c in (rec.get("comments") or []) if (c.get("note") or "").strip()]
        if not comments:
            continue
        owner, repo, pr_num = parse_pr_url(rec["githubPrUrl"])
        task_id = f"{owner}__{repo}__{pr_num}"
        if task_id in existing_by_id:
            continue
        pending.append({
            "rec": rec,
            "owner": owner,
            "repo": repo,
            "pr_number": pr_num,
            "task_id": task_id,
            "language": rec.get("project_main_language", ""),
            "max_context": _max_context_level(comments),
            "comments": comments,
            "lines": int(rec.get("change_line_count") or 0),
        })

    pending.sort(key=lambda x: x["task_id"])

    def _to_task(cand: dict[str, Any]) -> dict[str, Any]:
        rec = cand["rec"]
        owner, repo, pr_num = cand["owner"], cand["repo"], cand["pr_number"]
        src_sha = rec["source_commit"]
        tgt_sha = rec["target_commit"]
        base_sha = src_sha
        if resolve_merge_bases:
            mb = resolve_merge_base_github(owner, repo, src_sha, tgt_sha)
            if mb:
                base_sha = mb
        ctx_counts = dict(Counter(c.get("context", "Unknown") for c in cand["comments"]))
        cat_counts = dict(Counter(c.get("category", "Unknown") for c in cand["comments"]))
        files = sorted({
            str(c.get("path", "")).lstrip("./").replace("\\", "/")
            for c in cand["comments"] if c.get("path")
        })
        return asdict(PRTask(
            task_id=cand["task_id"],
            owner=owner,
            repo=repo,
            pr_number=pr_num,
            pr_url=rec["githubPrUrl"],
            language=cand["language"],
            pr_category=rec.get("category", ""),
            source_commit=src_sha,
            target_commit=tgt_sha,
            base_sha=base_sha,
            head_sha=tgt_sha,
            change_line_count=cand["lines"],
            max_context_level=cand["max_context"],
            context_counts=ctx_counts,
            category_counts=cat_counts,
            num_comments=len(cand["comments"]),
            comment_files=files,
            comments=cand["comments"],
            is_smoke=False,
        ))

    if resolve_merge_bases and pending:
        with ThreadPoolExecutor(max_workers=8) as pool:
            new_tasks = list(pool.map(_to_task, pending))
    else:
        new_tasks = [_to_task(c) for c in pending]

    all_tasks = existing_tasks + new_tasks
    manifest = {
        "schema": "aacr_v2_full_manifest_v1",
        "dataset": str(dataset_path),
        "count": len(all_tasks),
        "smoke_task_ids": [t["task_id"] for t in all_tasks if t.get("is_smoke")],
        "summary": {
            "languages": dict(Counter(t["language"] for t in all_tasks)),
            "max_context_levels": dict(Counter(t["max_context_level"] for t in all_tasks)),
            "unique_repos": len({f"{t['owner']}/{t['repo']}" for t in all_tasks}),
            "total_reference_comments": sum(t["num_comments"] for t in all_tasks),
            "comment_contexts": dict(
                Counter(c.get("context", "Unknown") for t in all_tasks for c in t["comments"])
            ),
            "comment_categories": dict(
                Counter(c.get("category", "Unknown") for t in all_tasks for c in t["comments"])
            ),
        },
        "tasks": all_tasks,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _git(repo_dir: Path, *args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=check,
    )


def _indexed_review_provenance(repo_dir: Path, base_sha: str, head_sha: str) -> dict[str, Any]:
    from gita.index.compare import compare as indexed_compare
    from gita.index.query import QueryError, open_index
    from gita.vcs.git import CommittedRepo

    try:
        with CommittedRepo(repo_dir, fast_objects=True) as repository:
            with open_index(repository) as session:
                _, head_sequence = session._at(head_sha)
                generation = session.generation
                try:
                    _, base_sequence = session._at(base_sha)
                except QueryError:
                    base_sequence = None
            _, coverage = indexed_compare(repository, base_sha, head_sha)
            unparsed = coverage.get("unparsed_changed_files") or []
            return {
                "engine": "indexed",
                "generation": generation,
                "comparison_mode": coverage.get("comparison_mode", "endpoint_diff"),
                "base_sequence": base_sequence,
                "head_sequence": head_sequence,
                "unparsed_changed_files": len(unparsed),
            }
    except QueryError as error:
        raise RuntimeError(
            f"Indexed review coverage failed ({error.code}) for {base_sha}..{head_sha}: {error}. "
            "Indexed head coverage and ancestor-bounded comparison evidence are required; "
            "a derived comparison is not permitted."
        ) from error


def prepare_pr_repo(
    task: dict[str, Any],
    repos_root: Path = REPOS_ROOT,
    history_depth: int = DEFAULT_HISTORY_DEPTH,
    workers: int = 8,
    index: bool = True,
    force_reindex: bool = False,
    index_timeout_sec: int = 900,
) -> dict[str, Any]:
    """Fetch PR repo with strict zero-leakage history up to head_sha and build Schema v4 gita index.

    Zero-leakage invariant:
    - Only commits reachable from `head_sha` (the PR tip) are fetched and present.
    - No remote tracking branches (`refs/remotes/*`) or tags exist.
    - `base_sha` is verified to be an ancestor of `head_sha` (if not in initial depth,
      shallow history is deepened until `base_sha` is an ancestor, up to MAX_HISTORY_DEPTH).
    - Checked out cleanly at `head_sha` with LF line endings and zero dirty files.
    """
    if type(index_timeout_sec) is not int or index_timeout_sec <= 0:
        raise ValueError("index_timeout_sec must be a positive integer")
    task_id = task["task_id"]
    owner = task["owner"]
    repo = task["repo"]
    base_sha = task["base_sha"]
    head_sha = task["head_sha"]

    repo_dir = repos_root / task_id
    ready_marker = repo_dir / ".gita_bench_ready.json"

    if ready_marker.exists() and not force_reindex:
        meta = json.loads(ready_marker.read_text(encoding="utf-8"))
        if (
            meta.get("head_sha") == head_sha
            and meta.get("base_sha") == base_sha
            and (not index or (repo_dir / ".git" / "gita" / "index.sqlite").exists())
        ):
            if index:
                meta["indexed_review"] = _indexed_review_provenance(repo_dir, base_sha, head_sha)
            meta["repo_dir"] = str(repo_dir)
            meta["cached"] = True
            return meta

    t0 = time.perf_counter()
    url = f"https://github.com/{owner}/{repo}.git"

    if not (repo_dir / ".git").exists():
        repo_dir.mkdir(parents=True, exist_ok=True)
        _git(repo_dir, "init", "--quiet")
        _git(repo_dir, "config", "core.autocrlf", "false")
        _git(repo_dir, "config", "core.eol", "lf")
        _git(repo_dir, "config", "core.longpaths", "true")
        _git(repo_dir, "remote", "add", "origin", url)

    def _has_commit(sha: str) -> bool:
        return _git(repo_dir, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def _is_ancestor(anc: str, desc: str) -> bool:
        cp = _git(repo_dir, "merge-base", "--is-ancestor", anc, desc, check=False)
        return cp.returncode == 0

    # Fetch ONLY head_sha with bounded history (zero future commits!).
    # Skip redundant network fetch when head_sha is already cached locally with base_sha in its ancestry.
    depth = history_depth
    if not (_has_commit(head_sha) and _is_ancestor(base_sha, head_sha)):
        _git(repo_dir, "fetch", "--quiet", "--no-tags", f"--depth={depth}", "origin", head_sha, timeout=300)
    co = _git(repo_dir, "checkout", "--quiet", "--detach", "-f", head_sha, check=False)
    if co.returncode != 0:
        # Windows NTFS rejects filenames with trailing spaces or reserved chars (e.g.
        # juspay/hyperswitch postman collection). Fall back to cone sparse-checkout
        # including every top-level directory except the offending one(s) plus
        # core.protectNTFS=false so Git allows excluded paths in .git/index while
        # never writing them to the NTFS working tree.
        stderr = co.stderr or ""
        bad_roots: set[str] = set()
        for line in stderr.splitlines():
            m = re.search(r"invalid path '([^']+)'", line)
            if m:
                bad_path = m.group(1)
                top = bad_path.split("/", 1)[0]
                if top:
                    bad_roots.add(top)
        if not bad_roots:
            raise RuntimeError(f"git checkout failed in {task_id}: {stderr[-500:]}")
        tree_entries = _git(repo_dir, "ls-tree", head_sha).stdout.splitlines()
        good_dirs: list[str] = []
        for entry in tree_entries:
            parts = entry.split("\t", 1)
            if len(parts) != 2:
                continue
            meta_cols, name = parts[0].split(), parts[1].strip()
            if len(meta_cols) >= 2 and meta_cols[1] == "tree" and name not in bad_roots:
                good_dirs.append(name)
        _git(repo_dir, "config", "core.protectNTFS", "false")
        _git(repo_dir, "sparse-checkout", "init", "--cone")
        _git(repo_dir, "sparse-checkout", "set", *good_dirs)
        _git(repo_dir, "checkout", "--quiet", "--detach", "-f", head_sha)

    while not _is_ancestor(base_sha, head_sha) and depth < MAX_HISTORY_DEPTH:
        depth = min(MAX_HISTORY_DEPTH, depth + 60)
        _git(repo_dir, "fetch", "--quiet", "--no-tags", f"--depth={depth}", "origin", head_sha, timeout=300)

    # If still not an ancestor (e.g., source_commit was ahead of PR branch and GitHub API failed),
    # fetch source_commit shallowly only to compute merge-base, then immediately drop any ref to it.
    effective_base = base_sha
    if not _is_ancestor(effective_base, head_sha):
        cp_check = _git(repo_dir, "cat-file", "-e", f"{effective_base}^{{commit}}", check=False)
        if cp_check.returncode != 0:
            _git(repo_dir, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", effective_base, check=False)
        mb = _git(repo_dir, "merge-base", effective_base, head_sha, check=False)
        if mb.returncode == 0 and mb.stdout.strip():
            effective_base = mb.stdout.strip()
        else:
            # Fallback to parent of oldest commit on PR if GitHub API was unreachable
            raise RuntimeError(
                f"base_sha {base_sha} is not an ancestor of head_sha {head_sha} in {task_id} even at depth={depth}"
            )

    # Purge any stray remote refs or tags so ONLY HEAD (head_sha) is reachable.
    refs_cp = _git(repo_dir, "for-each-ref", "--format=%(refname)", "refs/remotes", "refs/tags", "refs/heads", check=False)
    for ref in refs_cp.stdout.splitlines():
        ref = ref.strip()
        if ref:
            _git(repo_dir, "update-ref", "-d", ref, check=False)
    # Remove FETCH_HEAD so git commands only see HEAD
    fh = repo_dir / ".git" / "FETCH_HEAD"
    if fh.exists():
        fh.unlink()

    t_fetch = time.perf_counter() - t0

    # Verify cleanliness and zero leakage
    status = _git(repo_dir, "status", "--porcelain").stdout.strip()
    if status:
        _git(repo_dir, "reset", "--hard", head_sha)
        _git(repo_dir, "clean", "-fd")

    actual_head = _git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    if actual_head != head_sha:
        raise RuntimeError(f"HEAD mismatch in {task_id}: {actual_head} != {head_sha}")

    # Verify zero commits exist outside HEAD's ancestry
    all_revs = _git(repo_dir, "rev-list", "--all", f"^{head_sha}").stdout.strip()
    if all_revs:
        raise RuntimeError(f"Zero-leakage check failed in {task_id}: commits outside HEAD: {all_revs[:200]}")

    commit_count = int(_git(repo_dir, "rev-list", "--count", head_sha).stdout.strip())
    pr_commit_count = int(_git(repo_dir, "rev-list", "--count", f"{effective_base}..{head_sha}").stdout.strip())
    diff_files = [
        p.strip()
        for p in _git(repo_dir, "diff", "--name-only", f"{effective_base}..{head_sha}").stdout.splitlines()
        if p.strip()
    ]

    # Build Schema v4 index cleanly (bound first-parent window on deep merge-graph repos)
    t_idx = 0.0
    index_bytes = 0
    if index:
        gita_dir = repo_dir / ".git" / "gita"
        if force_reindex and gita_dir.exists():
            shutil.rmtree(gita_dir)
        idx_cmd = [
            sys.executable,
            "-m",
            "gita",
            "index",
            "--repo",
            str(repo_dir),
            "--workers",
            str(workers),
        ]
        fp_lines = [
            s.strip()
            for s in _git(repo_dir, "rev-list", "--first-parent", head_sha).stdout.splitlines()
            if s.strip()
        ]
        if len(fp_lines) > 200:
            try:
                base_idx = fp_lines.index(effective_base)
            except ValueError:
                base_idx = min(len(fp_lines) - 1, max(1, pr_commit_count))
            keep = min(len(fp_lines), max(120, base_idx + 80))
            idx_cmd.extend(["--since", fp_lines[keep - 1]])
        t1 = time.perf_counter()
        cp_idx = subprocess.run(
            idx_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=index_timeout_sec,
            check=False,
        )
        t_idx = time.perf_counter() - t1
        if cp_idx.returncode != 0:
            raise RuntimeError(
                f"gita index failed on {task_id} (rc={cp_idx.returncode}): {cp_idx.stderr[-500:]}"
            )
        sqlite_path = gita_dir / "index.sqlite"
        if not sqlite_path.exists():
            raise RuntimeError(f"gita index did not create {sqlite_path}")
        index_bytes = sqlite_path.stat().st_size

    meta = {
        "task_id": task_id,
        "repo_dir": str(repo_dir),
        "base_sha": effective_base,
        "head_sha": head_sha,
        "commit_count": commit_count,
        "pr_commit_count": pr_commit_count,
        "diff_files": diff_files,
        "fetch_s": round(t_fetch, 2),
        "index_s": round(t_idx, 2),
        "index_mb": round(index_bytes / (1024 * 1024), 2),
        "zero_leakage_verified": True,
        "cached": False,
    }
    if index:
        meta["indexed_review"] = _indexed_review_provenance(repo_dir, effective_base, head_sha)
    ready_marker.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Build AACR-Bench v2 manifest and optionally prepare repos.")
    ap.add_argument("--dataset", type=Path, default=AACR_V2_DATASET, help="Path to AACR-Bench v2 positive_samples.json.")
    ap.add_argument("--build-manifest", action="store_true", help="Build stratified 40-PR manifest.")
    ap.add_argument("--build-full-manifest", action="store_true", help="Build full 151-PR 10-language manifest.")
    ap.add_argument("--target-n", type=int, default=40)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--no-resolve-mb", action="store_true")
    ap.add_argument("--prepare-smoke", action="store_true")
    args = ap.parse_args()

    if args.build_manifest:
        m = build_stratified_manifest(
            dataset_path=args.dataset,
            target_n=args.target_n,
            seed=args.seed,
            resolve_merge_bases=not args.no_resolve_mb,
        )
        print(json.dumps(m["summary"], indent=2))
        print("Smoke tasks:", m["smoke_task_ids"])
    if args.build_full_manifest:
        m = build_full_manifest(
            dataset_path=args.dataset,
            resolve_merge_bases=not args.no_resolve_mb,
        )
        print(json.dumps(m["summary"], indent=2))
    if args.prepare_smoke:
        m = load_manifest()
        for t in m["tasks"]:
            if t["is_smoke"]:
                print(f"Preparing {t['task_id']} ({t['language']}, {t['change_line_count']} lines)...")
                info = prepare_pr_repo(t)
                print(" ", {k: v for k, v in info.items() if k != "diff_files"}, f"files={len(info['diff_files'])}")
