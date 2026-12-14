"""Resumable parallel zero-leakage fetcher, Schema v4 indexer, and preflight auditor for AACR-Bench v2 PRs."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from gita import api
from tasks import BENCH_ROOT, FULL_MANIFEST, REPOS_ROOT, load_manifest, prepare_pr_repo

DEFAULT_OUT_DIR = BENCH_ROOT / "results_full_151"
_WRITE_LOCK = threading.Lock()


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return round(ordered[mid], 1)
    return round((ordered[mid - 1] + ordered[mid]) / 2.0, 1)


def _is_upstream_404(record: dict[str, Any]) -> bool:
    err = str(record.get("error") or "")
    return "couldn't find remote ref" in err or "not our ref" in err


def load_done(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    done: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            done[rec["task_id"]] = rec
    return done


def build_summary(records: dict[str, dict[str, Any]], total: int) -> dict[str, Any]:
    vals = list(records.values())
    ok = [r for r in vals if r.get("status") == "ok"]
    fail = [r for r in vals if r.get("status") != "ok"]
    unreachable = [r for r in fail if _is_upstream_404(r)]
    unexpected = [r for r in fail if not _is_upstream_404(r)]
    modes = Counter((r.get("indexed_review") or {}).get("comparison_mode", "unknown") for r in ok)

    total_changed = sum(int(r.get("diff_files_count") or 0) for r in ok)
    total_unparsed = sum(len(r.get("unparsed_changed_files") or []) for r in ok)

    by_lang: dict[str, dict[str, Any]] = {}
    for lang in sorted({r.get("language", "?") for r in vals}):
        l_all = [r for r in vals if r.get("language") == lang]
        l_ok = [r for r in ok if r.get("language") == lang]
        l_unreach = [r for r in unreachable if r.get("language") == lang]
        l_changed = sum(int(r.get("diff_files_count") or 0) for r in l_ok)
        l_unparsed = sum(len(r.get("unparsed_changed_files") or []) for r in l_ok)
        by_lang[lang] = {
            "manifest_prs": len(l_all),
            "ok": len(l_ok),
            "unreachable_upstream": len(l_unreach),
            "repos": len({f"{r.get('owner')}/{r.get('repo')}" for r in l_ok}),
            "prs_with_unparsed": sum(1 for r in l_ok if (r.get("unparsed_changed_files") or [])),
            "unparsed_changed_files": l_unparsed,
            "total_changed_files": l_changed,
            "clean_changed_file_pct": round(((l_changed - l_unparsed) / l_changed) * 100.0, 1) if l_changed else 100.0,
            "median_index_s": _median([float(r.get("index_s", 0.0)) for r in l_ok]),
            "median_index_mb": _median([float(r.get("index_mb", 0.0)) for r in l_ok]),
            "median_diff_ms": _median([float(r.get("diff_ms", 0.0)) for r in l_ok]),
            "median_impact_ms": _median([float(r.get("impact_ms", 0.0)) for r in l_ok]),
            "median_diff_tokens": int(round(_median([float(r.get("diff_tokens", 0)) for r in l_ok]))),
        }

    return {
        "total_manifest_tasks": total,
        "attempted": len(vals),
        "live_reachable_tasks": len(vals) - len(unreachable),
        "unreachable_upstream_404": len(unreachable),
        "ok": len(ok),
        "unexpected_failures": len(unexpected),
        "repos_covered": len({f"{r.get('owner')}/{r.get('repo')}" for r in ok}),
        "languages_covered": len({r.get("language") for r in ok}),
        "zero_leakage_verified_count": sum(1 for r in ok if r.get("zero_leakage_verified")),
        "comparison_modes": dict(modes),
        "prs_with_unparsed_changed_files": sum(1 for r in ok if (r.get("unparsed_changed_files") or [])),
        "total_changed_files": total_changed,
        "total_unparsed_changed_files": total_unparsed,
        "clean_changed_file_pct": round(((total_changed - total_unparsed) / total_changed) * 100.0, 1) if total_changed else 100.0,
        "prs_with_impact_results": sum(1 for r in ok if (r.get("impact_results") or 0) > 0),
        "total_index_s": round(sum(float(r.get("index_s", 0.0)) for r in ok), 1),
        "median_index_s": _median([float(r.get("index_s", 0.0)) for r in ok]),
        "total_index_gb": round(sum(float(r.get("index_mb", 0.0)) for r in ok) / 1024.0, 2),
        "median_index_mb": _median([float(r.get("index_mb", 0.0)) for r in ok]),
        "median_diff_ms": _median([float(r.get("diff_ms", 0.0)) for r in ok]),
        "median_impact_ms": _median([float(r.get("impact_ms", 0.0)) for r in ok]),
        "median_diff_tokens": int(round(_median([float(r.get("diff_tokens", 0)) for r in ok]))),
        "by_language": by_lang,
        "failures": [
            {"task_id": r["task_id"], "language": r.get("language"), "error": r.get("error")}
            for r in fail
        ],
    }


def process_one(
    task: dict[str, Any],
    *,
    repos_root: Path,
    workers: int,
    index_timeout_sec: int,
    force_reindex: bool,
) -> dict[str, Any]:
    tid = task["task_id"]
    head = task["head_sha"]
    t0 = time.perf_counter()
    reindexed = force_reindex
    try:
        try:
            meta = prepare_pr_repo(
                task,
                repos_root=repos_root,
                workers=workers,
                force_reindex=force_reindex,
                index_timeout_sec=index_timeout_sec,
            )
        except RuntimeError as exc:
            msg = str(exc)
            if not force_reindex and any(
                k in msg for k in ("parse_mismatch", "match_mismatch", "no_index", "generation", "outside_scope")
            ):
                reindexed = True
                meta = prepare_pr_repo(
                    task,
                    repos_root=repos_root,
                    workers=workers,
                    force_reindex=True,
                    index_timeout_sec=index_timeout_sec,
                )
            else:
                raise

        repo_dir = meta["repo_dir"]
        effective_base = meta["base_sha"]
        t_diff = time.perf_counter()
        diff_res = api.diff(repo_dir, base=effective_base, head=head, budget=6000)
        diff_ms = round((time.perf_counter() - t_diff) * 1000.0, 1)

        t_imp = time.perf_counter()
        imp_res = api.impact(repo_dir, base=effective_base, head=head)
        imp_ms = round((time.perf_counter() - t_imp) * 1000.0, 1)

        if diff_res.get("error") or diff_res.get("engine") != "indexed":
            raise RuntimeError(f"diff failed: engine={diff_res.get('engine')} error={diff_res.get('error')}")
        if imp_res.get("error") or imp_res.get("engine") != "indexed":
            raise RuntimeError(f"impact failed: engine={imp_res.get('engine')} error={imp_res.get('error')}")

        cov = diff_res.get("coverage") or {}
        return {
            "task_id": tid,
            "owner": task["owner"],
            "repo": task["repo"],
            "language": task["language"],
            "change_line_count": task["change_line_count"],
            "status": "ok",
            "reindexed": reindexed,
            "cached": meta.get("cached", False),
            "wall_s": round(time.perf_counter() - t0, 2),
            "fetch_s": meta.get("fetch_s", 0.0),
            "index_s": meta.get("index_s", 0.0),
            "index_mb": meta.get("index_mb", 0.0),
            "commit_count": meta.get("commit_count", 0),
            "pr_commit_count": meta.get("pr_commit_count", 0),
            "diff_files_count": len(meta.get("diff_files") or []),
            "zero_leakage_verified": meta.get("zero_leakage_verified", False),
            "indexed_review": meta.get("indexed_review"),
            "diff_tokens": diff_res.get("tokens"),
            "diff_ms": diff_ms,
            "unparsed_changed_files": cov.get("unparsed_changed_files") or [],
            "identity_only_transitions": cov.get("identity_only_transitions", 0),
            "impact_status": imp_res.get("status"),
            "impact_results": len(imp_res.get("results") or []),
            "impact_ms": imp_ms,
        }
    except Exception as exc:
        return {
            "task_id": tid,
            "owner": task["owner"],
            "repo": task["repo"],
            "language": task["language"],
            "change_line_count": task["change_line_count"],
            "status": "error",
            "reindexed": reindexed,
            "wall_s": round(time.perf_counter() - t0, 2),
            "error": f"{type(exc).__name__}: {exc}",
        }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Zero-leakage parallel Schema v4 indexer and preflight verifier for AACR-Bench v2."
    )
    ap.add_argument("--manifest", type=Path, default=FULL_MANIFEST, help="Manifest JSON (default: manifest_v2_151.json).")
    ap.add_argument("--repos-root", type=Path, default=REPOS_ROOT, help="Directory for isolated per-PR git clones and indexes.")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Directory for index_preflight.jsonl and summary.json.")
    ap.add_argument("--results-path", type=Path, default=None, help="Override JSONL output path (defaults to <out-dir>/index_preflight.jsonl).")
    ap.add_argument("--canary-new-langs", action="store_true", help="Run 1 PR per Java/C/PHP repo (12 PRs).")
    ap.add_argument("--langs", type=str, default="", help="Comma-separated language filter (e.g. Java,C,PHP).")
    ap.add_argument("--only-repos", type=str, default="", help="Comma-separated owner/repo allowlist.")
    ap.add_argument("--exclude-repos", type=str, default="", help="Comma-separated owner/repo denylist.")
    ap.add_argument("--only-tasks", type=str, default="", help="Comma-separated task_id allowlist.")
    ap.add_argument("--concurrency", type=int, default=3, help="Number of PRs to prepare/index concurrently.")
    ap.add_argument("--workers", type=int, default=4, help="Tree-sitter worker processes per gita index call.")
    ap.add_argument("--timeout", type=int, default=3600, help="Per-PR index timeout in seconds.")
    ap.add_argument("--retry-errors", action="store_true", help="Retry previously failed PRs.")
    ap.add_argument("--force-reindex", action="store_true", help="Rebuild Schema v4 indexes even if cached.")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    canonical_results = out_dir / "index_preflight.jsonl"
    results_path = args.results_path or canonical_results
    summary_path = out_dir / "summary.json"

    manifest = load_manifest(args.manifest)
    all_tasks = manifest["tasks"]

    selected = list(all_tasks)
    if args.canary_new_langs:
        seen_repos: set[str] = set()
        canary: list[dict[str, Any]] = []
        for t in all_tasks:
            if t["language"] not in ("Java", "C", "PHP"):
                continue
            rk = f"{t['owner']}/{t['repo']}"
            if rk not in seen_repos:
                seen_repos.add(rk)
                canary.append(t)
        selected = canary
    elif args.langs:
        wanted = {x.strip() for x in args.langs.split(",") if x.strip()}
        selected = [t for t in all_tasks if t["language"] in wanted]

    if args.only_repos:
        allow = {x.strip() for x in args.only_repos.split(",") if x.strip()}
        selected = [t for t in selected if f"{t['owner']}/{t['repo']}" in allow]
    if args.exclude_repos:
        deny = {x.strip() for x in args.exclude_repos.split(",") if x.strip()}
        selected = [t for t in selected if f"{t['owner']}/{t['repo']}" not in deny]
    if args.only_tasks:
        allow_tasks = {x.strip() for x in args.only_tasks.split(",") if x.strip()}
        selected = [t for t in selected if t["task_id"] in allow_tasks]

    records = load_done(canonical_results)
    if results_path != canonical_results:
        records.update(load_done(results_path))

    todo: list[dict[str, Any]] = []
    for t in selected:
        prev = records.get(t["task_id"])
        if prev and prev.get("status") == "ok" and not args.force_reindex:
            continue
        if prev and prev.get("status") != "ok" and not args.retry_errors and not args.force_reindex:
            continue
        todo.append(t)

    print(
        f"AACR index preflight: selected={len(selected)} todo={len(todo)} "
        f"already_ok={sum(1 for t in selected if (records.get(t['task_id']) or {}).get('status') == 'ok')} "
        f"concurrency={args.concurrency} workers={args.workers}",
        flush=True,
    )

    completed_count = 0
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        fut_to_task = {
            pool.submit(
                process_one,
                t,
                repos_root=args.repos_root,
                workers=args.workers,
                index_timeout_sec=args.timeout,
                force_reindex=args.force_reindex,
            ): t
            for t in todo
        }
        for fut in as_completed(fut_to_task):
            rec = fut.result()
            completed_count += 1
            with _WRITE_LOCK:
                records[rec["task_id"]] = rec
                results_path.parent.mkdir(parents=True, exist_ok=True)
                with results_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")
                if results_path == canonical_results:
                    summary_path.write_text(
                        json.dumps(build_summary(records, len(all_tasks)), indent=2),
                        encoding="utf-8",
                    )

            if rec["status"] == "ok":
                unp = rec["unparsed_changed_files"]
                print(
                    f"[{completed_count:03d}/{len(todo):03d}] OK  {rec['task_id']:42s} "
                    f"{rec['language']:10s} idx={rec['index_s']:6.1f}s/{rec['index_mb']:6.1f}MB "
                    f"diff={rec['diff_tokens']}tok/{rec['diff_ms']}ms "
                    f"imp={rec['impact_results']} unparsed={len(unp)}"
                    + (f" {unp}" if unp else ""),
                    flush=True,
                )
            else:
                print(
                    f"[{completed_count:03d}/{len(todo):03d}] ERR {rec['task_id']:42s} "
                    f"{rec['language']:10s} wall={rec['wall_s']}s :: {rec['error']}",
                    flush=True,
                )

    summary = build_summary(records, len(all_tasks))
    if results_path == canonical_results:
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if summary["unexpected_failures"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
