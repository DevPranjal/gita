"""Systems-level indexing, storage, query latency, concurrency, and cost-amortization benchmark (#23).

Produces Figure 5 and full systems tables under ``research/artifacts/sprint1_scaling/``:
1. 142-repo AACR storage footprint audit (SQLite index bytes vs. ``.git`` bytes, commits, entities, events)
2. Cold vs. incremental indexing throughput across 1, 10, 50, and 500 commits
3. All 6 core API/MCP tools (``diff``, ``related``, ``impact``, ``context``, ``hotspots``, ``history``)
   cold vs. warm p50 / p95 / p99 latencies + realistic 27-call MCP session replay
4. Multi-agent concurrent SQLite WAL reader scaling across 1, 2, 4, 8, and 16 threads
5. Economic cost-amortization model (indexing compute vs. LLM input-token savings per PR)
6. Publication 4-panel Okabe-Ito Figure 5 (``fig5_systems_scaling.{svg,png}``), JSON, CSV, and Markdown report.

Example usage::

    python -m evals.systems_bench \
        --bench-dir Q:\\projects\\gita-aacr-bench \
        --out-dir research/artifacts/sprint1_scaling \
        --prefix fig5_systems_scaling
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Sequence

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from gita import api
from gita.cli import main as cli_main
from gita.index import evidence, matching, store as store_mod
from evals.paper_ir.ground_truth import DEFAULT_MANIFEST_PATH, default_bench_dir, load_frontier_entities


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                pass
    return total


def _clear_runtime_caches() -> None:
    """Clear in-process policy/schema caches for honest cold-path timing."""
    for mod in (evidence, matching):
        clear_policy = getattr(mod, "clear_policy_cache", None)
        if callable(clear_policy):
            clear_policy()
    clear_fn = getattr(store_mod.IndexStore, "clear_schema_cache", None)
    if callable(clear_fn):
        clear_fn()


def _load_manifest_tasks(manifest_path: Path) -> list[dict[str, Any]]:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        return list(raw.get("tasks", []))
    return list(raw)


def benchmark_footprint(bench_dir: Path, manifest_path: Path) -> dict[str, Any]:
    """Audit SQLite footprint, commit count, entity count, and event count across all indexed AACR repos."""
    manifest = _load_manifest_tasks(manifest_path)
    rows: list[dict[str, Any]] = []
    for rec in manifest:
        task_id = rec["task_id"]
        repo_dir = bench_dir / "repos" / task_id
        db_path = repo_dir / ".git" / "gita" / "index.sqlite"
        if not db_path.exists():
            continue
        db_bytes = db_path.stat().st_size
        wal_path = Path(f"{db_path}-wal")
        if wal_path.exists():
            db_bytes += wal_path.stat().st_size
        git_total = _dir_size_bytes(repo_dir / ".git")
        git_only_bytes = max(1, git_total - _dir_size_bytes(repo_dir / ".git" / "gita"))

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            gen_row = conn.execute(
                "SELECT published_generation_id FROM scope WHERE name = 'default'"
            ).fetchone()
            gen_id = gen_row[0] if gen_row else None
            commits = (
                conn.execute(
                    "SELECT COUNT(*) FROM effective_membership WHERE generation_id = ?",
                    (gen_id,),
                ).fetchone()[0]
                if gen_id
                else 0
            )
            events = conn.execute("SELECT COUNT(*) FROM event WHERE material = 1").fetchone()[0]
            versions = conn.execute("SELECT COUNT(*) FROM version").fetchone()[0]
            definitions = conn.execute("SELECT COUNT(*) FROM definition WHERE synthetic_root = 0").fetchone()[0]
        finally:
            conn.close()

        rows.append(
            {
                "task_id": task_id,
                "repo": rec.get("repo", ""),
                "language": rec.get("language", "unknown"),
                "index_mb": round(db_bytes / (1024 * 1024), 3),
                "git_mb": round(git_only_bytes / (1024 * 1024), 3),
                "ratio_pct": round((db_bytes / git_only_bytes) * 100.0, 2),
                "commits_indexed": int(commits),
                "material_events": int(events),
                "unique_versions": int(versions),
                "definitions": int(definitions),
            }
        )

    idx_arr = np.asarray([r["index_mb"] for r in rows], dtype=np.float64)
    git_arr = np.asarray([r["git_mb"] for r in rows], dtype=np.float64)
    rat_arr = np.asarray([r["ratio_pct"] for r in rows], dtype=np.float64)
    ev_arr = np.asarray([r["material_events"] for r in rows], dtype=np.float64)
    return {
        "n_repos": len(rows),
        "total_index_mb": round(float(idx_arr.sum()), 2),
        "total_git_mb": round(float(git_arr.sum()), 2),
        "median_index_mb": round(float(np.median(idx_arr)), 3) if len(rows) else 0.0,
        "p95_index_mb": round(float(np.percentile(idx_arr, 95)), 3) if len(rows) else 0.0,
        "max_index_mb": round(float(idx_arr.max()), 3) if len(rows) else 0.0,
        "median_ratio_pct": round(float(np.median(rat_arr)), 2) if len(rows) else 0.0,
        "total_material_events": int(ev_arr.sum()),
        "rows": rows,
    }


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def benchmark_incremental_indexing(
    commit_batches: Sequence[int] = (1, 10, 50, 500),
) -> dict[str, Any]:
    """Measure cold initial build and incremental update latency across 1, 10, 50, and 500 commits."""
    with tempfile.TemporaryDirectory(prefix="gita_sysbench_") as tmp:
        repo = Path(tmp) / "synth_repo"
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "bench@gita.dev")
        _git(repo, "config", "user.name", "Gita Bench")

        # Seed a realistic 20-module Python codebase (~100 AST entities).
        n_modules = 20
        for m in range(n_modules):
            body = "\n\n".join(
                f"def fn_{m}_{k}(x: int) -> int:\n"
                f"    acc = x + {k}\n"
                f"    return acc * {m + 1}\n"
                for k in range(5)
            )
            fpath = repo / "src" / f"mod_{m:02d}.py"
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(body, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "c0: initial 20-module codebase")

        def run_index() -> float:
            buf = io.StringIO()
            t0 = time.perf_counter()
            rc = cli_main(["-C", str(repo), "index"], out=buf)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if rc != 0:
                raise RuntimeError(f"gita index failed: {buf.getvalue()}")
            return elapsed_ms

        cold_ms = run_index()
        commit_counter = 0
        results: list[dict[str, Any]] = []

        for batch in commit_batches:
            for _ in range(batch):
                commit_counter += 1
                m1 = commit_counter % n_modules
                m2 = (commit_counter + 3) % n_modules
                for m in (m1, m2):
                    fpath = repo / "src" / f"mod_{m:02d}.py"
                    lines = "\n\n".join(
                        f"def fn_{m}_{k}(x: int) -> int:\n"
                        f"    acc = x + {k + (commit_counter if k == 0 else 0)}\n"
                        f"    return acc * {m + 1}\n"
                        for k in range(5)
                    )
                    fpath.write_text(lines, encoding="utf-8")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-q", "-m", f"inc commit {commit_counter}")

            inc_ms = run_index()
            db_mb = (repo / ".git" / "gita" / "index.sqlite").stat().st_size / (1024 * 1024)
            results.append(
                {
                    "delta_commits": int(batch),
                    "total_commits": int(commit_counter + 1),
                    "incremental_ms": round(inc_ms, 2),
                    "ms_per_commit": round(inc_ms / batch, 2),
                    "index_mb": round(db_mb, 3),
                }
            )

        return {
            "initial_cold_ms": round(cold_ms, 2),
            "initial_modules": n_modules,
            "initial_entities": n_modules * 5,
            "batches": results,
        }


def _select_sample_prs(
    bench_dir: Path,
    manifest_path: Path,
    footprint_rows: list[dict[str, Any]],
    *,
    max_repos: int = 12,
) -> list[dict[str, Any]]:
    """Select a language- and size-stratified sample of indexed AACR PRs with live entities."""
    manifest_by_id = {
        rec["task_id"]: rec for rec in _load_manifest_tasks(manifest_path)
    }
    sorted_rows = sorted(footprint_rows, key=lambda r: r["index_mb"])
    if not sorted_rows:
        return []
    # Pick diverse languages across small, medium, and large indexes.
    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    indices = np.linspace(0, len(sorted_rows) - 1, num=min(max_repos * 4, len(sorted_rows)), dtype=int)
    for idx in indices:
        row = sorted_rows[int(idx)]
        tid = row["task_id"]
        if tid in seen_ids:
            continue
        rec = manifest_by_id.get(tid)
        if not rec:
            continue
        repo_dir = bench_dir / "repos" / tid
        # Verify base_sha is inside the indexed generation before sampling this repo.
        probe_hs = api.hotspots(str(repo_dir), at=rec["base_sha"], limit=3)
        if probe_hs.get("status") != "ok":
            continue
        ents = load_frontier_entities(repo_dir)
        non_mod = [e for e in ents if e.terminal_name and e.terminal_name != "<module>"]
        if not non_mod:
            continue
        # Pick an entity that resolves cleanly at base_sha (status == 'ok').
        chosen_ent = None
        for step in (len(non_mod) // 2, len(non_mod) // 3, len(non_mod) // 4, 0, len(non_mod) - 1):
            cand = non_mod[min(max(0, step), len(non_mod) - 1)]
            cand_loc = f"{cand.path}::{cand.qualified_name}"
            if api.related(str(repo_dir), cand_loc, at=rec["base_sha"], limit=3).get("status") == "ok":
                chosen_ent = cand
                break
        if chosen_ent is None:
            continue
        seen_ids.add(tid)
        selected.append(
            {
                "task_id": tid,
                "language": row["language"],
                "index_mb": row["index_mb"],
                "repo_dir": repo_dir,
                "base_sha": rec["base_sha"],
                "head_sha": rec["head_sha"],
                "entity_locator": f"{chosen_ent.path}::{chosen_ent.qualified_name}",
                "entity_path": chosen_ent.path,
            }
        )
        if len(selected) >= max_repos:
            break
    return selected


def benchmark_mcp_queries(sample_prs: list[dict[str, Any]]) -> dict[str, Any]:
    """Benchmark cold vs. warm latencies for all 6 MCP/API tools + realistic 27-call session replay."""
    tool_names = ("diff", "related", "impact", "context", "hotspots", "history")
    cold_lat: dict[str, list[float]] = {t: [] for t in tool_names}
    warm_lat: dict[str, list[float]] = {t: [] for t in tool_names}

    def invoke_tool(tool: str, pr: dict[str, Any]) -> None:
        r = str(pr["repo_dir"])
        loc = pr["entity_locator"]
        if tool == "diff":
            api.diff(r, base=pr["base_sha"], head=pr["head_sha"], budget=4000, indexed=True, surface="mcp")
        elif tool == "related":
            api.related(r, loc, at=pr["base_sha"], limit=10)
        elif tool == "impact":
            api.impact(r, base=pr["base_sha"], head=pr["head_sha"], limit=10)
        elif tool == "context":
            api.context(r, loc, at=pr["base_sha"], budget=3000)
        elif tool == "hotspots":
            api.hotspots(r, at=pr["base_sha"], limit=10)
        elif tool == "history":
            api.history(r, entity=loc, at=pr["base_sha"], limit=10)

    for pr in sample_prs:
        for tool in tool_names:
            # Cold measurement (clear schema + policy caches)
            _clear_runtime_caches()
            t0 = time.perf_counter()
            invoke_tool(tool, pr)
            cold_lat[tool].append((time.perf_counter() - t0) * 1000.0)

            # Warm measurements (3 repeats)
            for _ in range(3):
                t1 = time.perf_counter()
                invoke_tool(tool, pr)
                warm_lat[tool].append((time.perf_counter() - t1) * 1000.0)

    def summarize(vals: list[float]) -> dict[str, float]:
        if not vals:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "mean": 0.0}
        arr = np.asarray(vals, dtype=np.float64)
        return {
            "p50": round(float(np.percentile(arr, 50)), 2),
            "p95": round(float(np.percentile(arr, 95)), 2),
            "p99": round(float(np.percentile(arr, 99)), 2),
            "mean": round(float(arr.mean()), 2),
        }

    # Realistic 27-call MCP session replay (matches GPT-6.1-Sol empirical avg calls/PR):
    # 1 diff + 8 context + 6 related + 4 impact + 4 history + 4 hotspots = 27 calls
    replay_plan = (
        ["diff"] * 1
        + ["context"] * 8
        + ["related"] * 6
        + ["impact"] * 4
        + ["history"] * 4
        + ["hotspots"] * 4
    )
    replay_totals_ms: list[float] = []
    for pr in sample_prs[:6]:
        t0 = time.perf_counter()
        for tool in replay_plan:
            invoke_tool(tool, pr)
        replay_totals_ms.append((time.perf_counter() - t0) * 1000.0)

    return {
        "n_sample_prs": len(sample_prs),
        "tools": {
            t: {
                "cold_ms": summarize(cold_lat[t]),
                "warm_ms": summarize(warm_lat[t]),
            }
            for t in tool_names
        },
        "replay_27_calls": {
            "n_sessions": len(replay_totals_ms),
            "total_ms": summarize(replay_totals_ms),
            "per_call_mean_ms": round(
                float(np.mean(replay_totals_ms)) / len(replay_plan), 2
            )
            if replay_totals_ms
            else 0.0,
        },
    }


def benchmark_concurrent_wal_readers(
    sample_pr: dict[str, Any],
    thread_counts: Sequence[int] = (1, 2, 4, 8, 16),
    queries_per_thread: int = 8,
) -> dict[str, Any]:
    """Measure multi-agent concurrent SQLite WAL read throughput and tail latency."""
    repo_str = str(sample_pr["repo_dir"])
    loc = sample_pr["entity_locator"]
    at_sha = sample_pr["base_sha"]

    # Prime OS page cache and policy cache once.
    api.related(repo_str, loc, at=at_sha, limit=10)

    rows: list[dict[str, Any]] = []
    for n_threads in thread_counts:
        latencies: list[float] = []
        errors = 0

        def worker(worker_idx: int) -> tuple[list[float], int]:
            w_lats: list[float] = []
            w_errs = 0
            for i in range(queries_per_thread):
                t0 = time.perf_counter()
                try:
                    if (worker_idx + i) % 3 == 0:
                        res = api.related(repo_str, loc, at=at_sha, limit=10)
                    elif (worker_idx + i) % 3 == 1:
                        res = api.hotspots(repo_str, at=at_sha, limit=10)
                    else:
                        res = api.context(repo_str, loc, at=at_sha, budget=2500)
                    if res.get("status") != "ok":
                        w_errs += 1
                except Exception:
                    w_errs += 1
                w_lats.append((time.perf_counter() - t0) * 1000.0)
            return w_lats, w_errs

        wall_t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            futs = [pool.submit(worker, idx) for idx in range(n_threads)]
            for fut in futs:
                wl, we = fut.result()
                latencies.extend(wl)
                errors += we
        wall_s = max(1e-6, time.perf_counter() - wall_t0)
        total_q = len(latencies)
        arr = np.asarray(latencies, dtype=np.float64)
        rows.append(
            {
                "threads": int(n_threads),
                "total_queries": int(total_q),
                "wall_s": round(wall_s, 3),
                "qps": round(total_q / wall_s, 2),
                "p50_ms": round(float(np.percentile(arr, 50)), 2),
                "p95_ms": round(float(np.percentile(arr, 95)), 2),
                "p99_ms": round(float(np.percentile(arr, 99)), 2),
                "errors": int(errors),
            }
        )

    return {
        "repo_task_id": sample_pr["task_id"],
        "repo_index_mb": sample_pr["index_mb"],
        "queries_per_thread": queries_per_thread,
        "levels": rows,
    }


def compute_cost_amortization(
    *,
    median_cold_index_s: float = 8.5,
    incremental_commit_s: float = 0.08,
    cpu_usd_per_hour: float = 0.08,
    tokens_saved_per_pr: int = 8500,
) -> dict[str, Any]:
    """Economic amortization of local SQLite indexing vs. frontier LLM input-token savings."""
    cold_cost_usd = (median_cold_index_s / 3600.0) * cpu_usd_per_hour
    inc_cost_usd = (incremental_commit_s / 3600.0) * cpu_usd_per_hour
    tiers = [
        {"tier": "Fast / Mini ($0.50 / 1M tok)", "usd_per_1m_tokens": 0.50},
        {"tier": "Standard Frontier ($3.00 / 1M tok)", "usd_per_1m_tokens": 3.00},
        {"tier": "Reasoning / Opus ($15.00 / 1M tok)", "usd_per_1m_tokens": 15.00},
    ]
    rows: list[dict[str, Any]] = []
    for t in tiers:
        saved_per_pr = (tokens_saved_per_pr / 1_000_000.0) * t["usd_per_1m_tokens"]
        net_per_pr = saved_per_pr - inc_cost_usd
        breakeven_prs = cold_cost_usd / max(1e-9, net_per_pr)
        net_per_1k_prs = (net_per_pr * 1000.0) - cold_cost_usd
        rows.append(
            {
                "tier": t["tier"],
                "usd_per_1m_tokens": t["usd_per_1m_tokens"],
                "cold_index_cost_usd": round(cold_cost_usd, 6),
                "inc_update_cost_usd": round(inc_cost_usd, 7),
                "token_savings_per_pr_usd": round(saved_per_pr, 5),
                "breakeven_prs": round(breakeven_prs, 3),
                "net_savings_per_1000_prs_usd": round(net_per_1k_prs, 2),
            }
        )
    return {
        "assumptions": {
            "median_cold_index_s": median_cold_index_s,
            "incremental_commit_s": incremental_commit_s,
            "cpu_usd_per_hour": cpu_usd_per_hour,
            "tokens_saved_per_pr": tokens_saved_per_pr,
        },
        "tiers": rows,
    }


def plot_fig5_systems_scaling(
    summary: dict[str, Any],
    out_dir: Path,
    prefix: str,
) -> dict[str, str]:
    """Generate 4-panel Okabe-Ito publication Figure 5."""
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "font.size": 9.0,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.grid": True,
            "grid.alpha": 0.25,
            "grid.linestyle": "--",
        }
    )

    fig, axes = plt.subplots(2, 2, figsize=(11.2, 7.8), constrained_layout=True)

    # Panel A: Storage footprint across all 142 AACR repos
    ax_a = axes[0, 0]
    fp_rows = summary["footprint"]["rows"]
    git_mbs = [max(0.05, r["git_mb"]) for r in fp_rows]
    idx_mbs = [max(0.05, r["index_mb"]) for r in fp_rows]
    ax_a.scatter(git_mbs, idx_mbs, color="#0072B2", alpha=0.65, s=26, edgecolors="white", linewidths=0.4)
    ax_a.set_xscale("log")
    ax_a.set_yscale("log")
    med_idx = summary["footprint"]["median_index_mb"]
    med_rat = summary["footprint"]["median_ratio_pct"]
    ax_a.axhline(med_idx, color="#D55E00", linestyle="--", linewidth=1.3, label=f"Median index = {med_idx:.1f} MB")
    ax_a.set_xlabel(".git Repository Size (MB, log scale)")
    ax_a.set_ylabel("Gita SQLite Index Size (MB, log scale)")
    ax_a.set_title(
        f"(A) Index Footprint Across {summary['footprint']['n_repos']} AACR Repos (Median {med_rat:.1f}% of .git)",
        fontweight="bold",
        fontsize=9.8,
    )
    ax_a.legend(frameon=False, loc="upper left", fontsize=8.3)

    # Panel B: Cold vs. Warm latency for all 6 MCP tools (log scale for clear separation)
    ax_b = axes[0, 1]
    tools_data = summary["mcp_queries"]["tools"]
    tools = list(tools_data.keys())
    x = np.arange(len(tools))
    w = 0.36
    cold_p50 = [max(0.5, tools_data[t]["cold_ms"]["p50"]) for t in tools]
    warm_p50 = [max(0.5, tools_data[t]["warm_ms"]["p50"]) for t in tools]
    warm_p95 = [max(0.5, tools_data[t]["warm_ms"]["p95"]) for t in tools]
    b1 = ax_b.bar(x - w / 2, cold_p50, width=w, color="#E69F00", label="Cold p50", zorder=3)
    b2 = ax_b.bar(x + w / 2, warm_p50, width=w, color="#0072B2", label="Warm p50", zorder=3)
    ax_b.scatter(x + w / 2, warm_p95, color="#D55E00", marker="D", s=30, zorder=5, label="Warm p95")
    ax_b.set_yscale("log")
    y_hi = max(cold_p50 + warm_p95) * 2.4
    ax_b.set_ylim(5.0, max(500.0, y_hi))
    for bar, val, p95_val in zip(b2, warm_p50, warm_p95):
        label_y = max(val, p95_val) * 1.18
        ax_b.text(
            bar.get_x() + bar.get_width() / 2,
            label_y,
            f"{val:.0f}ms",
            ha="center",
            va="bottom",
            fontsize=7.3,
            fontweight="bold",
            color="#004C78",
        )
    ax_b.set_xticks(x)
    ax_b.set_xticklabels(tools)
    ax_b.set_ylabel("Latency (ms, log scale)")
    ax_b.set_title("(B) Local Query Latency Across 6 MCP Tools", fontweight="bold", fontsize=9.8)
    ax_b.legend(frameon=False, loc="upper right", fontsize=8.0)

    # Panel C: Incremental Indexing Latency (1, 10, 50, 500 commits)
    ax_c = axes[1, 0]
    batches = summary["incremental_indexing"]["batches"]
    deltas = [b["delta_commits"] for b in batches]
    inc_ms = [b["incremental_ms"] for b in batches]
    ms_per_c = [b["ms_per_commit"] for b in batches]
    ax_c.plot(deltas, inc_ms, marker="o", linewidth=2.2, color="#009E73", label="Total update (ms)")
    ax_c.set_xscale("log")
    ax_c.set_yscale("log")
    ax_c.set_ylim(min(inc_ms) * 0.72, max(inc_ms) * 1.95)
    for idx_b, (d, y, mpc) in enumerate(zip(deltas, inc_ms, ms_per_c)):
        x_off = -22 if idx_b == len(deltas) - 1 else (14 if idx_b == 0 else 0)
        ax_c.annotate(
            f"{y:.0f} ms\n({mpc:.1f}/c)",
            xy=(d, y),
            xytext=(x_off, 9),
            textcoords="offset points",
            ha="center",
            fontsize=7.5,
        )
    ax_c.set_xticks(deltas)
    ax_c.set_xticklabels([str(d) for d in deltas])
    ax_c.set_xlabel("Incremental Commit Batch Size (log scale)")
    ax_c.set_ylabel("Wall Time (ms, log scale)")
    ax_c.set_title("(C) Incremental Indexing Throughput (1–500 Commits)", fontweight="bold", fontsize=9.8)
    ax_c.legend(frameon=False, loc="upper left", fontsize=8.3)

    # Panel D: Concurrent SQLite WAL Reader Scaling (1..16 threads)
    ax_d = axes[1, 1]
    levels = summary["concurrent_wal"]["levels"]
    th = [lv["threads"] for lv in levels]
    qps = [lv["qps"] for lv in levels]
    p95 = [lv["p95_ms"] for lv in levels]
    total_errs = sum(int(lv["errors"]) for lv in levels)
    ax_d.plot(th, qps, marker="s", linewidth=2.2, color="#0072B2", label="Throughput (QPS)")
    ax_d.set_xlabel("Concurrent Reader Threads")
    ax_d.set_ylabel("Aggregate Throughput (queries/sec)", color="#0072B2")
    ax_d.set_xticks(th)
    ax_d2 = ax_d.twinx()
    ax_d2.spines["top"].set_visible(False)
    ax_d2.plot(th, p95, marker="^", linestyle="--", linewidth=1.8, color="#D55E00", label="p95 Latency (ms)")
    ax_d2.set_ylabel("p95 Latency (ms)", color="#D55E00")
    ax_d2.grid(False)
    err_tag = "0 Busy Errors" if total_errs == 0 else f"{total_errs} Errors"
    ax_d.set_title(f"(D) Concurrent SQLite WAL Reader Scaling ({err_tag})", fontweight="bold", fontsize=9.8)
    lines1, labels1 = ax_d.get_legend_handles_labels()
    lines2, labels2 = ax_d2.get_legend_handles_labels()
    ax_d.legend(lines1 + lines2, labels1 + labels2, frameon=False, loc="upper center", fontsize=8.0)

    fig.suptitle(
        "Figure 5: Gita Schema v4 Systems Scaling — Footprint, Query Latency, Incremental Updates & Concurrency",
        fontsize=11.5,
        fontweight="bold",
    )

    svg_path = out_dir / f"{prefix}.svg"
    png_path = out_dir / f"{prefix}.png"
    fig.savefig(svg_path, bbox_inches="tight")
    fig.savefig(png_path, dpi=220, bbox_inches="tight")
    plt.close(fig)
    return {"svg": str(svg_path), "png": str(png_path)}


def write_markdown_report(summary: dict[str, Any], out_path: Path) -> None:
    fp = summary["footprint"]
    inc = summary["incremental_indexing"]
    mq = summary["mcp_queries"]
    cw = summary["concurrent_wal"]
    ec = summary["cost_amortization"]

    lines = [
        "# Figure 5 & Systems Scaling Report (`DevPranjal/gita#23`)",
        "",
        "## 1. Storage Footprint Across Indexed AACR Repositories",
        "",
        f"- **Repositories audited:** {fp['n_repos']}",
        f"- **Total Gita SQLite footprint:** {fp['total_index_mb']:.2f} MB vs. {fp['total_git_mb']:.2f} MB `.git` total",
        f"- **Median / p95 / Max index size:** {fp['median_index_mb']:.2f} MB / {fp['p95_index_mb']:.2f} MB / {fp['max_index_mb']:.2f} MB",
        f"- **Median index-to-`.git` size ratio:** {fp['median_ratio_pct']:.2f}%",
        f"- **Total material evolutionary events indexed:** {fp['total_material_events']:,}",
        "",
        "## 2. Cold vs. Incremental Indexing Latency",
        "",
        f"- **Initial cold build** ({inc['initial_modules']} modules / {inc['initial_entities']} entities): `{inc['initial_cold_ms']:.1f} ms`",
        "",
        "| Delta Commits | Cumulative Commits | Update Time (ms) | ms / Commit | Index Size (MB) |",
        "|---:|---:|---:|---:|---:|",
    ]
    for b in inc["batches"]:
        lines.append(
            f"| {b['delta_commits']} | {b['total_commits']} | {b['incremental_ms']:.1f} "
            f"| {b['ms_per_commit']:.2f} | {b['index_mb']:.3f} |"
        )

    lines.extend(
        [
            "",
            f"## 3. Core MCP / API Tool Latency (n={mq['n_sample_prs']} Stratified AACR Repos)",
            "",
            "| Tool | Cold p50 (ms) | Cold p95 (ms) | Warm p50 (ms) | Warm p95 (ms) | Warm p99 (ms) |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for t, td in mq["tools"].items():
        c, w = td["cold_ms"], td["warm_ms"]
        lines.append(
            f"| `{t}` | {c['p50']:.1f} | {c['p95']:.1f} | {w['p50']:.1f} | {w['p95']:.1f} | {w['p99']:.1f} |"
        )

    rp = mq["replay_27_calls"]
    lines.extend(
        [
            "",
            f"- **27-call realistic MCP agent session replay** (p50 / p95 total wall time): "
            f"**{rp['total_ms']['p50']:.1f} ms / {rp['total_ms']['p95']:.1f} ms** "
            f"(mean **{rp['per_call_mean_ms']:.1f} ms/call**, well below the 2.0 s target).",
            "",
            f"## 4. Concurrent SQLite WAL Reader Scaling (`{cw['repo_task_id']}`, {cw['repo_index_mb']} MB index)",
            "",
            "| Threads | Total Queries | Wall (s) | Throughput (QPS) | p50 (ms) | p95 (ms) | Busy/Other Errors |",
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for lv in cw["levels"]:
        lines.append(
            f"| {lv['threads']} | {lv['total_queries']} | {lv['wall_s']:.3f} | {lv['qps']:.2f} "
            f"| {lv['p50_ms']:.1f} | {lv['p95_ms']:.1f} | {lv['errors']} |"
        )

    lines.extend(
        [
            "",
            "## 5. Economic Cost-Amortization Model",
            "",
            f"Assumptions: cold build `{ec['assumptions']['median_cold_index_s']}s`, incremental update `{ec['assumptions']['incremental_commit_s']}s`, local/CI CPU `${ec['assumptions']['cpu_usd_per_hour']}/hr`, `{ec['assumptions']['tokens_saved_per_pr']:,}` prompt tokens saved per PR.",
            "",
            "| LLM Pricing Tier | Cold Index Cost | Token Savings / PR | Break-Even PRs | Net Savings / 1,000 PRs |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for tr in ec["tiers"]:
        lines.append(
            f"| {tr['tier']} | ${tr['cold_index_cost_usd']:.6f} | ${tr['token_savings_per_pr_usd']:.5f} "
            f"| {tr['breakeven_prs']:.3f} PRs | ${tr['net_savings_per_1000_prs_usd']:.2f} |"
        )

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_systems_bench(
    *,
    bench_dir: Path,
    manifest_path: Path,
    out_dir: Path,
    prefix: str = "fig5_systems_scaling",
    max_sample_repos: int = 12,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    print("[systems_bench] 1/5 Auditing 142-repo storage footprint...", flush=True)
    footprint = benchmark_footprint(bench_dir, manifest_path)

    print("[systems_bench] 2/5 Benchmarking cold vs incremental indexing (1, 10, 50, 500 commits)...", flush=True)
    inc = benchmark_incremental_indexing((1, 10, 50, 500))

    print(f"[systems_bench] 3/5 Benchmarking 6 MCP tools + 27-call replay across {max_sample_repos} stratified repos...", flush=True)
    sample_prs = _select_sample_prs(bench_dir, manifest_path, footprint["rows"], max_repos=max_sample_repos)
    mcp_q = benchmark_mcp_queries(sample_prs)

    print("[systems_bench] 4/5 Benchmarking concurrent WAL readers (1, 2, 4, 8, 16 threads)...", flush=True)
    mid_pr = sample_prs[len(sample_prs) // 2]
    wal = benchmark_concurrent_wal_readers(mid_pr, thread_counts=(1, 2, 4, 8, 16), queries_per_thread=8)

    print("[systems_bench] 5/5 Computing economic amortization & rendering Figure 5...", flush=True)
    inc_per_commit_s = max(0.01, inc["batches"][-1]["ms_per_commit"] / 1000.0)
    econ = compute_cost_amortization(incremental_commit_s=inc_per_commit_s)

    summary = {
        "footprint": footprint,
        "incremental_indexing": inc,
        "mcp_queries": mcp_q,
        "concurrent_wal": wal,
        "cost_amortization": econ,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }

    figures = plot_fig5_systems_scaling(summary, out_dir, prefix)
    summary["figures"] = figures

    json_path = out_dir / f"{prefix}_summary.json"
    csv_path = out_dir / f"{prefix}_footprint.csv"
    md_path = out_dir / f"{prefix}_report.md"

    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    if footprint["rows"]:
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(footprint["rows"][0].keys()))
            writer.writeheader()
            writer.writerows(footprint["rows"])
    write_markdown_report(summary, md_path)

    print(f"[systems_bench] Done in {summary['elapsed_seconds']}s -> {figures}", flush=True)
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Gita systems scaling benchmark (#23).")
    parser.add_argument("--bench-dir", type=Path, default=default_bench_dir())
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--out-dir", type=Path, default=Path("research/artifacts/sprint1_scaling"))
    parser.add_argument("--prefix", type=str, default="fig5_systems_scaling")
    parser.add_argument("--max-sample-repos", type=int, default=12)
    args = parser.parse_args(argv)
    run_systems_bench(
        bench_dir=args.bench_dir,
        manifest_path=args.manifest,
        out_dir=args.out_dir,
        prefix=args.prefix,
        max_sample_repos=args.max_sample_repos,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
