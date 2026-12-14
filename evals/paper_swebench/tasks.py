"""Manifest freezing, repo caching, and leakage-free gita indexing for the
paper-grade SWE-bench Verified pass@1 benchmark.

All heavy artifacts (HuggingFace dataset cache, git clones, worktrees, logs,
and run outputs) live under ``$GITA_PAPER_BENCH_DIR`` (defaults to
``evals/runs/paper_swebench``). The manifest is frozen deterministically
(seed=20260417) to 50 SWE-bench Verified instances:
  - 25 multi-file tasks (all 20 existing multi-file tasks from Phase B + 5
    multi-file tasks covering sympy, matplotlib, scikit-learn, and astropy)
  - 25 single-file tasks stratified across all 12 SWE-bench Verified repos and
    difficulty tiers (<15 min fix, 15 min - 1 hour, 1-4 hours)
"""

from __future__ import annotations

import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

PAPER_DATA_ROOT = Path(
    os.environ.get("GITA_PAPER_BENCH_DIR", str(REPO_ROOT / "evals" / "runs" / "paper_swebench"))
)
HF_CACHE_DIR = PAPER_DATA_ROOT / "hf_cache"
REPOS_DIR = PAPER_DATA_ROOT / "repos"
WORKTREES_DIR = PAPER_DATA_ROOT / "worktrees"
EVAL_LOGS_DIR = PAPER_DATA_ROOT / "eval_logs"
MANIFEST_PATH = HERE / "manifest.json"
PHASE_B_MANIFEST_PATH = HERE.parent / "phase_b" / "manifest.json"
LEGACY_BENCH_REPOS = Path.home() / ".gita" / "bench_repos"

SELECTION_SEED = 20260417
SMOKE_TASK_ID = "pytest-dev__pytest-8399"

# Exact per-repo quotas for the 5 new multi-file tasks (adding to the 20 existing
# multi-file tasks across django/pylint/xarray/sphinx/pytest/seaborn -> 25 total).
NEW_MULTIFILE_QUOTA: dict[str, int] = {
    "sympy/sympy": 2,
    "matplotlib/matplotlib": 1,
    "scikit-learn/scikit-learn": 1,
    "astropy/astropy": 1,
}

# Exact per-repo quotas for the 25 single-file tasks across all 12 SWE-bench Verified repos.
SINGLEFILE_QUOTA: dict[str, int] = {
    "django/django": 8,
    "sympy/sympy": 3,
    "sphinx-doc/sphinx": 2,
    "matplotlib/matplotlib": 2,
    "scikit-learn/scikit-learn": 2,
    "astropy/astropy": 2,
    "pydata/xarray": 1,
    "pytest-dev/pytest": 1,
    "pylint-dev/pylint": 1,
    "psf/requests": 1,
    "mwaskom/seaborn": 1,
    "pallets/flask": 1,
}


def _ensure_hf_env() -> None:
    HF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(HF_CACHE_DIR))


def _patch_files(patch: str) -> list[str]:
    return sorted(set(re.findall(r"^diff --git a/(.+?) b/", patch or "", flags=re.M)))


def _is_test_path(path: str) -> bool:
    low = path.lower().replace("\\", "/")
    parts = low.split("/")
    base = parts[-1]
    return (
        any(p in ("test", "tests", "testing") for p in parts[:-1])
        or base.startswith("test_")
        or base.endswith("_test.py")
        or base == "conftest.py"
    )


def _git(repo_dir: Path, *args: str, check: bool = True, timeout: int = 180) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {repo_dir} (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return proc.stdout


def _commit_exists(repo_dir: Path, sha: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        timeout=30,
    )
    return proc.returncode == 0


def _pick_stratified_by_difficulty(
    candidates: list[dict[str, Any]],
    count: int,
    rng: random.Random,
    difficulty_order: tuple[str, ...] = ("<15 min fix", "15 min - 1 hour", "1-4 hours", ">4 hours"),
) -> list[dict[str, Any]]:
    """Deterministically pick `count` candidates spreading across difficulty tiers."""
    by_diff: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in sorted(candidates, key=lambda r: r["instance_id"]):
        by_diff[row.get("difficulty") or "unknown"].append(row)
    for bucket in by_diff.values():
        rng.shuffle(bucket)

    picked: list[dict[str, Any]] = []
    tiers = [d for d in difficulty_order if by_diff.get(d)]
    for extra in sorted(by_diff):
        if extra not in tiers:
            tiers.append(extra)

    idx = 0
    while len(picked) < count and any(by_diff[t] for t in tiers):
        tier = tiers[idx % len(tiers)]
        if by_diff[tier]:
            picked.append(by_diff[tier].pop(0))
        idx += 1

    if len(picked) != count:
        raise RuntimeError(f"Requested {count} candidates, only found {len(picked)}")
    return picked


def _serialize_task(row: dict[str, Any], cohort: str) -> dict[str, Any]:
    gold_files = _patch_files(row.get("patch", ""))
    gold_src_files = [f for f in gold_files if not _is_test_path(f)] or gold_files
    gold_test_files = _patch_files(row.get("test_patch", ""))
    f2p = row["FAIL_TO_PASS"]
    p2p = row["PASS_TO_PASS"]
    if isinstance(f2p, str):
        f2p = json.loads(f2p)
    if isinstance(p2p, str):
        p2p = json.loads(p2p)

    return {
        "task_id": row["instance_id"],
        "instance_id": row["instance_id"],
        "cohort": cohort,
        "edit_scope": "multi_file" if len(gold_files) >= 2 else "single_file",
        "repo": row["repo"],
        "repo_url": f"https://github.com/{row['repo']}.git",
        "version": row["version"],
        "base_commit": row["base_commit"],
        "environment_setup_commit": row.get("environment_setup_commit", ""),
        "created_at": row.get("created_at", ""),
        "difficulty": row.get("difficulty", "unknown"),
        "image": row["image"],
        "log_parser": row["log_parser"],
        "eval_type": row["eval_type"],
        "eval_script": row["eval_script"],
        "FAIL_TO_PASS": f2p,
        "PASS_TO_PASS": p2p,
        "problem_statement": row["problem_statement"],
        "hints_text": row.get("hints_text", ""),
        "gold_files": gold_files,
        "gold_src_files": gold_src_files,
        "gold_test_files": gold_test_files,
        "patch": row["patch"],
        "test_patch": row["test_patch"],
    }


def build_manifest(force: bool = False) -> dict[str, Any]:
    """Create or load the frozen 50-task stratified SWE-bench Verified manifest."""
    if MANIFEST_PATH.exists() and not force:
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    _ensure_hf_env()
    from swebench.harness.utils import load_swebench_dataset

    ds = load_swebench_dataset("SWE-bench/SWE-bench_Verified", split="test")
    by_id = {r["instance_id"]: r for r in ds}

    if not PHASE_B_MANIFEST_PATH.exists():
        raise FileNotFoundError(f"Expected existing Phase B manifest at {PHASE_B_MANIFEST_PATH}")
    phase_b = json.loads(PHASE_B_MANIFEST_PATH.read_text(encoding="utf-8"))
    existing_20_ids = [t["task_id"] for t in phase_b["swebench"]]
    if len(existing_20_ids) != 20:
        raise RuntimeError(f"Expected 20 existing tasks in phase_b manifest, got {len(existing_20_ids)}")

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    # 1. Include all 20 existing multi-file tasks verbatim
    for tid in existing_20_ids:
        row = by_id[tid]
        selected.append(_serialize_task(row, cohort="phase_b_multifile"))
        used_ids.add(tid)

    rng = random.Random(SELECTION_SEED)

    # 2. Add 5 multi-file tasks from the 4 multi-file repos not yet represented
    for repo, quota in sorted(NEW_MULTIFILE_QUOTA.items()):
        cands = [
            r for r in ds
            if r["repo"] == repo
            and r["instance_id"] not in used_ids
            and len(_patch_files(r.get("patch", ""))) >= 2
        ]
        chosen = _pick_stratified_by_difficulty(
            cands,
            quota,
            rng,
            difficulty_order=("15 min - 1 hour", "1-4 hours", "<15 min fix", ">4 hours"),
        )
        for row in chosen:
            selected.append(_serialize_task(row, cohort="stratified_multifile"))
            used_ids.add(row["instance_id"])

    # 3. Add 25 single-file tasks across all 12 repos and difficulty tiers
    for repo, quota in sorted(SINGLEFILE_QUOTA.items()):
        cands = [
            r for r in ds
            if r["repo"] == repo
            and r["instance_id"] not in used_ids
            and len(_patch_files(r.get("patch", ""))) == 1
        ]
        chosen = _pick_stratified_by_difficulty(
            cands,
            quota,
            rng,
            difficulty_order=("<15 min fix", "15 min - 1 hour", "1-4 hours", ">4 hours"),
        )
        for row in chosen:
            selected.append(_serialize_task(row, cohort="stratified_singlefile"))
            used_ids.add(row["instance_id"])

    assert len(selected) == 50, f"Expected 50 tasks, got {len(selected)}"
    assert len({t["task_id"] for t in selected}) == 50, "Duplicate task IDs detected"

    # Sort cleanly by repo (smallest repos first so smoke/early batches finish quickly,
    # and repo-batched Docker image pruning works naturally), then task_id.
    repo_counts = Counter(t["repo"] for t in selected)
    selected.sort(key=lambda t: (repo_counts[t["repo"]], t["repo"], t["task_id"]))

    manifest = {
        "schema_version": 1,
        "dataset": "SWE-bench/SWE-bench_Verified",
        "selection_seed": SELECTION_SEED,
        "smoke_task_id": SMOKE_TASK_ID,
        "total_tasks": len(selected),
        "summary": {
            "by_edit_scope": dict(Counter(t["edit_scope"] for t in selected)),
            "by_cohort": dict(Counter(t["cohort"] for t in selected)),
            "by_difficulty": dict(Counter(t["difficulty"] for t in selected)),
            "by_repo": dict(Counter(t["repo"] for t in selected).most_common()),
        },
        "tasks": selected,
    }
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def repo_dir_for(repo_slug: str) -> Path:
    return REPOS_DIR / repo_slug.replace("/", "__")


def ensure_repo(repo_slug: str, needed_commits: list[str] | None = None) -> Path:
    """Clone or update a repo under ``<GITA_PAPER_BENCH_DIR>/repos`` and
    verify every needed base_commit exists locally.

    Reuses any existing clone from ``~/.gita/bench_repos`` via local copy/clone
    before falling back to GitHub so large repos (Django, Sphinx, etc.) do not
    re-download unnecessarily.
    """
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    slug_fs = repo_slug.replace("/", "__")
    target = REPOS_DIR / slug_fs
    github_url = f"https://github.com/{repo_slug}.git"

    if not (target / ".git").exists():
        legacy = LEGACY_BENCH_REPOS / slug_fs
        if (legacy / ".git").exists():
            subprocess.run(
                ["git", "clone", "--no-hardlinks", str(legacy), str(target)],
                check=True,
                timeout=600,
            )
            _git(target, "remote", "set-url", "origin", github_url)
        else:
            subprocess.run(
                ["git", "clone", github_url, str(target)],
                check=True,
                timeout=900,
            )

    if needed_commits:
        missing = [sha for sha in needed_commits if not _commit_exists(target, sha)]
        if missing:
            subprocess.run(
                ["git", "-C", str(target), "fetch", "--all", "--tags"],
                capture_output=True,
                timeout=600,
            )
            missing = [sha for sha in needed_commits if not _commit_exists(target, sha)]
            for sha in list(missing):
                subprocess.run(
                    ["git", "-C", str(target), "fetch", "origin", sha],
                    capture_output=True,
                    timeout=300,
                )
            missing = [sha for sha in needed_commits if not _commit_exists(target, sha)]
        if missing:
            raise RuntimeError(f"Could not fetch required commits for {repo_slug}: {missing}")

    return target


def scope_for_task(task_id: str) -> str:
    return f"paper_{re.sub(r'[^a-zA-Z0-9_-]', '_', task_id)[:54]}"


def _since_commit_window(repo_dir: Path, tip_sha: str, max_commits: int) -> str | None:
    """Select an ancestor on the first-parent spine so ``since..tip`` has at most
    ``max_commits`` total commits (preventing merge-heavy repos from pulling in
    thousands of side-branch commits).
    """
    out = _git(repo_dir, "rev-list", "--first-parent", "-n", str(max_commits + 1), tip_sha, check=False).strip()
    shas = [line.strip() for line in out.splitlines() if line.strip()]
    if len(shas) <= 1:
        return None
    total_all = int(_git(repo_dir, "rev-list", "--count", tip_sha, check=False).strip() or "0")
    if total_all <= max_commits:
        return None

    lo, hi = 1, len(shas) - 1
    best = shas[1]
    while lo <= hi:
        mid = (lo + hi) // 2
        cnt_str = _git(repo_dir, "rev-list", "--count", f"{shas[mid]}..{tip_sha}", check=False).strip()
        cnt = int(cnt_str) if cnt_str.isdigit() else max_commits + 1
        if cnt <= max_commits:
            best = shas[mid]
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def verify_zero_leakage(repo_dir: Path, scope: str, base_commit: str) -> dict[str, Any]:
    """Mathematically verify that EVERY commit stored in the published generation
    for `scope` is an ancestor of `base_commit` (strictly zero future leakage).
    """
    common_dir = _git(repo_dir, "rev-parse", "--git-common-dir").strip()
    common_path = Path(common_dir)
    if not common_path.is_absolute():
        common_path = (repo_dir / common_path).resolve()
    db_path = common_path / "gita" / "index.sqlite"
    if not db_path.exists():
        raise FileNotFoundError(f"gita index DB missing at {db_path}")

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            """
            SELECT s.published_generation_id, g.tip_digest
            FROM scope s
            JOIN generation g ON g.id = s.published_generation_id
            WHERE s.name = ?
            """,
            (scope,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Published generation not found for scope '{scope}' in {db_path}")
        gen_id, tip_digest = row
        tip_hex = tip_digest.hex() if isinstance(tip_digest, (bytes, bytearray)) else str(tip_digest)
        member_rows = conn.execute(
            """
            SELECT DISTINCT m.commit_digest
            FROM membership m
            JOIN generation_ancestor ga ON m.generation_id = ga.ancestor_id
            WHERE ga.generation_id = ?
            """,
            (gen_id,),
        ).fetchall()
    finally:
        conn.close()

    shas = [
        (r[0].hex() if isinstance(r[0], (bytes, bytearray)) else str(r[0]))
        for r in member_rows
    ]
    if not shas:
        raise RuntimeError(f"gita scope {scope} has 0 indexed commits!")

    if tip_hex != base_commit:
        raise AssertionError(
            f"TIP MISMATCH in scope {scope}: expected {base_commit}, found {tip_hex}"
        )

    # A_1 ... A_k ^base_commit is empty iff every A_i is an ancestor of base_commit.
    leaked: list[str] = []
    chunk_size = 200
    for i in range(0, len(shas), chunk_size):
        chunk = shas[i : i + chunk_size]
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-list", "--max-count=5", *chunk, f"^{base_commit}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git rev-list leakage check failed: {proc.stderr.strip()}")
        out = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if out:
            leaked.extend(out)
            break

    if leaked:
        raise AssertionError(
            f"LEAKAGE DETECTED in scope {scope}: commits not ancestors of {base_commit}: {leaked[:5]}"
        )

    return {
        "scope": scope,
        "generation_id": gen_id,
        "db_path": str(db_path),
        "db_mb": round(db_path.stat().st_size / (1024.0 * 1024.0), 2),
        "indexed_commits": len(shas),
        "leaked_commits": 0,
        "tip_commit": tip_hex,
    }


def ensure_gita_index(
    task: dict[str, Any],
    repo_dir: Path,
    max_commits: int = 150,
    workers: int = 4,
    verify: bool = True,
) -> dict[str, Any]:
    """Build or reuse a strictly base_commit-pinned gita Schema v4 index for `task`.

    Runs ``python -m gita index`` in a clean subprocess so Windows
    ``multiprocessing.spawn`` workers do not re-import heavy benchmark harness
    dependencies (docker, swebench, copilot).
    """
    from gita import api

    scope = scope_for_task(task["task_id"])
    base_sha = task["base_commit"]
    status = api.index(str(repo_dir), action="status", scope=scope)
    if status.get("generation") and not status.get("error"):
        info = {"scope": scope, "reused": True, "build_ms": 0.0}
        if verify:
            info["leakage_check"] = verify_zero_leakage(repo_dir, scope, base_sha)
        return info

    tree_count = len(_git(repo_dir, "ls-tree", "-r", "--name-only", base_sha, check=False).splitlines())
    effective_commits = min(max_commits, 100) if tree_count > 1500 else max_commits
    since_sha = _since_commit_window(repo_dir, base_sha, max_commits=effective_commits)

    cmd = [
        sys.executable,
        "-m",
        "gita",
        "index",
        "-C",
        str(repo_dir),
        "--scope",
        scope,
        "--ref",
        base_sha,
        "--rebuild",
        "--workers",
        str(workers),
        "--json",
    ]
    if since_sha:
        cmd.extend(["--since", since_sha])

    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gita index build failed for {task['task_id']} ({scope}) rc={proc.returncode}: "
            f"stdout={proc.stdout[-500:]} stderr={proc.stderr[-500:]}"
        )
    try:
        res = json.loads(proc.stdout)
    except Exception:
        res = {"raw_stdout": proc.stdout[-400:]}
    if isinstance(res, dict) and res.get("error"):
        raise RuntimeError(f"gita index build failed for {task['task_id']} ({scope}): {res}")

    info: dict[str, Any] = {
        "scope": scope,
        "reused": False,
        "build_ms": elapsed_ms,
        "since": since_sha,
        "effective_commits": effective_commits,
    }
    if verify:
        info["leakage_check"] = verify_zero_leakage(repo_dir, scope, base_sha)
    return info


if __name__ == "__main__":
    force = "--force" in sys.argv
    m = build_manifest(force=force)
    print(f"Frozen manifest: {m['total_tasks']} tasks -> {MANIFEST_PATH}")
    print(json.dumps(m["summary"], indent=2))
