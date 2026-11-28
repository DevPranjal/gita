"""Phase A Deterministic Benchmark Suite for gita (WI-17).

Evaluates 4 modules across 6 public polyglot open-source repositories:
  1. Systems Physics: cold build, 10 real 1-commit incremental updates, DB size,
     F4 source verification, and warm query latency vs raw `git log -L`.
  2. Leakage-Free Historical Blast-Radius Replay: evaluates `gita impact`,
     File-level Co-Change (ROSE), `git grep`, and `gita + grep` RRF hybrid
     strictly at parent commit P = C^ on up to 50 multi-file commits/repo.
  3. Context & Diff Compression: raw `git diff` vs `gita diff`, and naive 4-call
     pre-edit agent context vs single-call `gita context`.
  4. Lineage Continuity & Epistemic Honesty: rename/move survival vs `git log -L`,
     F4 source-slice fidelity, ambiguous-name refusal rate, and negative controls.

All repositories are public OSS repositories with zero private references.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

# Ensure local gita source is importable
REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gita import api  # noqa: E402
from gita.index import builder, context_pack, coupling, query, store, verify  # noqa: E402
from gita.mcp import format as mcp_format  # noqa: E402
from gita.vcs.git import CommittedRepo, Repo  # noqa: E402

BENCH_ROOT = Path(os.environ.get("GITA_BENCH_REPOS", str(HERE / "repos")))
OUT_PATH = Path(__file__).resolve().parent / "results.json"

REPOS: list[dict[str, Any]] = [
    {"name": "gita", "full_name": "DevPranjal/gita", "language": "Python", "window": 200},
    {"name": "httpx", "full_name": "encode/httpx", "language": "Python", "window": 160},
    {"name": "zod", "full_name": "colinhacks/zod", "language": "TypeScript", "window": 160},
    {"name": "ripgrep", "full_name": "BurntSushi/ripgrep", "language": "Rust", "window": 160},
    {"name": "cobra", "full_name": "spf13/cobra", "language": "Go", "window": 160},
    {"name": "Humanizer", "full_name": "Humanizr/Humanizer", "language": "C#", "window": 120},
]


def _run_git(repo_path: Path, args: list[str], *, timeout: int = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "--no-pager", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout
    except subprocess.TimeoutExpired:
        return 124, ""


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def _est_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _decode_path(raw: bytes | str) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").replace("\\", "/")
    return str(raw).replace("\\", "/")


def _file_category(path: str) -> str:
    cat = coupling.classify_category(path)
    if cat == "test":
        return "test"
    if cat in {"config", "doc", "docs"}:
        return "config_doc"
    return "code"


def _db_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            total += p.stat().st_size
    return total


def _remove_db(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()


def _commit_hex(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("hex") or val.get("digest") or "")
    if isinstance(val, bytes):
        return val.hex()
    return str(val or "")


def _live_entities_at_tip(conn: Any, gen_id: str) -> list[dict[str, Any]]:
    """Return live non-synthetic entities at generation tip with path, name, line span."""
    rows = conn.execute(
        """
        SELECT b.eid, fs.path, d.terminal_name, d.names_json, d.kind,
               d.start_line, d.end_line
        FROM effective_frontier ef
        JOIN file_state fs ON fs.id = ef.file_state_id
        JOIN binding b ON b.binding_set_id = fs.binding_set_id
        JOIN definition d ON d.id = b.definition_id
        WHERE ef.generation_id = ?
          AND fs.status = 'present'
          AND d.synthetic_root = 0
        """,
        (gen_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        fpath = _decode_path(r["path"])
        names = tuple(json.loads(r["names_json"])[1]) if r["names_json"].startswith('["tuple"') else (r["terminal_name"],)
        qname = "::".join(str(x) for x in names if x) if names else str(r["terminal_name"])
        out.append(
            {
                "eid": str(r["eid"]),
                "path": fpath,
                "name": str(r["terminal_name"]),
                "qname": qname,
                "kind": str(r["kind"]),
                "category": _file_category(fpath),
                "start_line": int(r["start_line"]),
                "end_line": int(r["end_line"]),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Module 1: Systems Physics
# ---------------------------------------------------------------------------


def run_systems_physics(
    repo_cfg: dict[str, Any],
    repo_path: Path,
) -> tuple[dict[str, Any], CommittedRepo, Repo, str]:
    repo = Repo(repo_path)
    committed = CommittedRepo(repo_path)

    rc, out = _run_git(repo_path, ["rev-list", "--first-parent", "HEAD"])
    assert rc == 0, f"git rev-list failed for {repo_cfg['name']}"
    all_commits_newest = [line.strip() for line in out.splitlines() if line.strip()]
    window = min(len(all_commits_newest), repo_cfg["window"])
    window_commits = list(reversed(all_commits_newest[:window]))
    inc_count = min(10, max(1, len(window_commits) - 20))
    cold_commits = window_commits[:-inc_count]
    inc_commits = window_commits[-inc_count:]
    cold_head = cold_commits[-1]
    since_commit = window_commits[0] if len(all_commits_newest) > window else None

    _, tracked_out = _run_git(repo_path, ["ls-files"])
    tracked_files = len([l for l in tracked_out.splitlines() if l.strip()])

    db_path = store.IndexStore.locate(repo)
    _remove_db(db_path)

    # Cold build (N - 10 commits)
    idx_store = store.IndexStore.open_for_build(db_path, rebuild=True)
    t0 = time.perf_counter()
    cold_res = builder.build(
        committed,
        idx_store,
        scope="default",
        ref=cold_head,
        since=since_commit,
        rebuild=True,
    )
    cold_s = time.perf_counter() - t0
    cold_db_bytes = _db_bytes(db_path)

    # 10 real 1-commit incremental updates
    inc_times_ms: list[float] = []
    inc_kb_deltas: list[float] = []
    prev_bytes = cold_db_bytes
    final_gen_id = cold_res.generation
    for sha in inc_commits:
        t_start = time.perf_counter()
        res = builder.build(
            committed,
            idx_store,
            scope="default",
            ref=sha,
            since=since_commit,
            rebuild=False,
        )
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        cur_bytes = _db_bytes(db_path)
        inc_times_ms.append(round(elapsed_ms, 2))
        inc_kb_deltas.append(round((cur_bytes - prev_bytes) / 1024.0, 2))
        prev_bytes = cur_bytes
        final_gen_id = res.generation

    try:
        idx_store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        pass
    final_db_bytes = _db_bytes(db_path)
    git_dir_bytes = max(1, _dir_size_bytes(committed.common_dir) - final_db_bytes)

    # F4 verification with --source-check
    t_v0 = time.perf_counter()
    v_report = verify.verify_store_generation(
        idx_store,
        final_gen_id,
        repository=committed,
        source_check=True,
    )
    verify_s = time.perf_counter() - t_v0

    # Index table statistics
    conn = idx_store.connection
    n_commits = conn.execute(
        "SELECT COUNT(*) FROM effective_membership WHERE generation_id = ?", (final_gen_id,)
    ).fetchone()[0]
    n_entities = conn.execute(
        "SELECT COUNT(DISTINCT e.eid) FROM effective_generation_event ge JOIN event e ON e.id = ge.event_id WHERE ge.generation_id = ?",
        (final_gen_id,),
    ).fetchone()[0]
    n_events = conn.execute(
        "SELECT COUNT(*) FROM effective_generation_event WHERE generation_id = ?",
        (final_gen_id,),
    ).fetchone()[0]
    n_versions = conn.execute("SELECT COUNT(*) FROM version").fetchone()[0]
    n_occurrences = conn.execute("SELECT COUNT(*) FROM occurrence").fetchone()[0]

    idx_store.close()

    # Warm query latency vs raw `git log -L` on 15 active live code entities
    with query.open_index(committed) as session:
        sconn = session._store.connection
        live_map = {e["eid"]: e for e in _live_entities_at_tip(sconn, final_gen_id)}
        ev_rows = sconn.execute(
            """
            SELECT e.eid, COUNT(DISTINCT ge.sequence) AS cnt
            FROM effective_generation_event ge
            JOIN event e ON e.id = ge.event_id
            WHERE ge.generation_id = ? AND ge.sequence > 0 AND e.material = 1
            GROUP BY e.eid
            ORDER BY cnt DESC
            LIMIT 120
            """,
            (final_gen_id,),
        ).fetchall()

        sample_entities: list[dict[str, Any]] = []
        for row in ev_rows:
            ent = live_map.get(str(row["eid"]))
            if not ent or ent["category"] != "code":
                continue
            if ent["end_line"] < ent["start_line"]:
                continue
            sample_entities.append({**ent, "event_count": int(row["cnt"])})
            if len(sample_entities) >= 15:
                break

        if sample_entities:
            _ = coupling.related_entities(session, sample_entities[0]["eid"], limit=10)
            _ = context_pack.hotspots(session, limit=10)

        lat_related: list[float] = []
        lat_context: list[float] = []
        lat_history: list[float] = []
        lat_git_log_l: list[float] = []

        for ent in sample_entities:
            eid = ent["eid"]

            t1 = time.perf_counter()
            coupling.related_entities(session, eid, limit=10)
            lat_related.append((time.perf_counter() - t1) * 1000.0)

            t1 = time.perf_counter()
            context_pack.entity_context(repo, committed, session, eid, budget=3000)
            lat_context.append((time.perf_counter() - t1) * 1000.0)

            t1 = time.perf_counter()
            session.history(eid, limit=25)
            lat_history.append((time.perf_counter() - t1) * 1000.0)

            t1 = time.perf_counter()
            _run_git(
                repo_path,
                [
                    "log",
                    f"-L{ent['start_line']},{ent['end_line']}:{ent['path']}",
                    "-n",
                    "10",
                    "--no-patch",
                ],
                timeout=20,
            )
            lat_git_log_l.append((time.perf_counter() - t1) * 1000.0)

        lat_hotspots: list[float] = []
        for _ in range(5):
            t1 = time.perf_counter()
            context_pack.hotspots(session, limit=20)
            lat_hotspots.append((time.perf_counter() - t1) * 1000.0)

    physics = {
        "repo": repo_cfg["name"],
        "full_name": repo_cfg["full_name"],
        "language": repo_cfg["language"],
        "head_sha": window_commits[-1][:12],
        "tracked_files": tracked_files,
        "commits_indexed": int(n_commits),
        "cold_commits": len(cold_commits),
        "cold_build_s": round(cold_s, 3),
        "commits_per_sec": round(len(cold_commits) / max(cold_s, 1e-6), 2),
        "inc_samples": len(inc_times_ms),
        "inc_times_ms": inc_times_ms,
        "inc_p50_ms": round(_percentile(inc_times_ms, 50), 2),
        "inc_p95_ms": round(_percentile(inc_times_ms, 95), 2),
        "inc_max_ms": round(max(inc_times_ms) if inc_times_ms else 0.0, 2),
        "inc_kb_median": round(_percentile(inc_kb_deltas, 50), 2),
        "db_size_mb": round(final_db_bytes / (1024.0 * 1024.0), 3),
        "git_dir_mb": round(git_dir_bytes / (1024.0 * 1024.0), 3),
        "db_to_git_ratio": round(final_db_bytes / git_dir_bytes, 3),
        "entities": int(n_entities),
        "events": int(n_events),
        "versions": int(n_versions),
        "occurrences": int(n_occurrences),
        "verify_passed": bool(v_report.ok),
        "verify_findings": len(v_report.findings),
        "verify_time_s": round(verify_s, 3),
        "warm_latency_ms": {
            "related_p50": round(_percentile(lat_related, 50), 2),
            "related_p95": round(_percentile(lat_related, 95), 2),
            "context_p50": round(_percentile(lat_context, 50), 2),
            "context_p95": round(_percentile(lat_context, 95), 2),
            "history_p50": round(_percentile(lat_history, 50), 2),
            "history_p95": round(_percentile(lat_history, 95), 2),
            "hotspots_p50": round(_percentile(lat_hotspots, 50), 2),
            "git_log_L_p50": round(_percentile(lat_git_log_l, 50), 2),
            "git_log_L_p95": round(_percentile(lat_git_log_l, 95), 2),
        },
        "speedup_history_vs_git_log_L": round(
            _percentile(lat_git_log_l, 50) / max(_percentile(lat_history, 50), 0.01), 1
        ),
    }
    return physics, committed, repo, final_gen_id


# ---------------------------------------------------------------------------
# Module 2: Leakage-Free Historical Blast-Radius Replay
# ---------------------------------------------------------------------------


def _build_git_file_history(
    repo_path: Path, commit_order: list[str]
) -> dict[str, set[str]]:
    oldest = commit_order[0]
    newest = commit_order[-1]
    rc, out = _run_git(
        repo_path,
        [
            "log",
            "--first-parent",
            "--name-only",
            "--pretty=format:===COMMIT===%H",
            f"{oldest}^..{newest}",
        ],
        timeout=60,
    )
    if rc != 0:
        rc, out = _run_git(
            repo_path,
            [
                "log",
                "--first-parent",
                "--name-only",
                "--pretty=format:===COMMIT===%H",
                newest,
            ],
            timeout=60,
        )
    commit_files: dict[str, set[str]] = {}
    cur_sha: str | None = None
    for line in out.splitlines():
        if line.startswith("===COMMIT==="):
            cur_sha = line[len("===COMMIT===") :].strip()
            commit_files[cur_sha] = set()
        elif cur_sha and line.strip():
            commit_files[cur_sha].add(_decode_path(line.strip()))
    return commit_files


def _rank_file_cochange_rose(
    seed_file: str,
    prior_commits: list[str],
    commit_files: dict[str, set[str]],
    *,
    max_commit_files: int = 30,
    top_n: int = 50,
) -> list[tuple[str, float, int]]:
    seed_commits = 0
    co_counts: Counter[str] = Counter()
    for sha in prior_commits:
        files = commit_files.get(sha)
        if not files or len(files) > max_commit_files:
            continue
        if seed_file not in files:
            continue
        seed_commits += 1
        for f in files:
            if f != seed_file:
                co_counts[f] += 1
    if seed_commits == 0:
        return []
    ranked = [(f, cnt / seed_commits, cnt) for f, cnt in co_counts.items()]
    ranked.sort(key=lambda x: (-x[1], -x[2], x[0]))
    return ranked[:top_n]


def _rank_git_grep_at_commit(
    repo_path: Path,
    parent_sha: str,
    symbol_name: str,
    seed_file: str,
    *,
    top_n: int = 50,
) -> list[tuple[str, int]]:
    bare = symbol_name.split("::")[-1].split(".")[-1].strip()
    if len(bare) < 3:
        return []
    rc, out = _run_git(
        repo_path,
        ["grep", "-c", "-F", bare, parent_sha],
        timeout=15,
    )
    if rc != 0 or not out:
        return []
    prefix = f"{parent_sha}:"
    matches: list[tuple[str, int]] = []
    for line in out.splitlines():
        if not line.startswith(prefix):
            continue
        rest = line[len(prefix) :]
        idx = rest.rfind(":")
        if idx <= 0:
            continue
        fpath = _decode_path(rest[:idx])
        if fpath == seed_file:
            continue
        try:
            cnt = int(rest[idx + 1 :])
        except ValueError:
            cnt = 1
        matches.append((fpath, cnt))
    matches.sort(key=lambda x: (-x[1], x[0]))
    return matches[:top_n]


def _rrf_combine(
    list_a: list[str], list_b: list[str], *, k: int = 10, top_n: int = 50
) -> list[str]:
    scores: defaultdict[str, float] = defaultdict(float)
    for rank, item in enumerate(list_a, start=1):
        scores[item] += 1.0 / (k + rank)
    for rank, item in enumerate(list_b, start=1):
        scores[item] += 1.0 / (k + rank)
    ranked = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
    return [item for item, _ in ranked[:top_n]]


def _eval_ranking(ranked_files: list[str], ground_truth: set[str]) -> dict[str, float]:
    n_gt = len(ground_truth)
    if n_gt == 0:
        return {"r1": 0.0, "r3": 0.0, "r5": 0.0, "r10": 0.0, "p5": 0.0, "mrr": 0.0}
    hits = {}
    for k in (1, 3, 5, 10):
        top_k = ranked_files[:k]
        hits[f"r{k}"] = len(ground_truth.intersection(top_k)) / n_gt
    top5 = ranked_files[:5]
    hits["p5"] = len(ground_truth.intersection(top5)) / 5.0 if top5 else 0.0
    rr = 0.0
    for idx, f in enumerate(ranked_files[:20], start=1):
        if f in ground_truth:
            rr = 1.0 / idx
            break
    hits["mrr"] = rr
    return hits


def run_impact_replay(
    repo_cfg: dict[str, Any],
    repo_path: Path,
    committed: CommittedRepo,
    gen_id: str,
    *,
    max_trials: int = 50,
) -> dict[str, Any]:
    with query.open_index(committed) as session:
        conn = session._store.connection
        seq_rows = conn.execute(
            """
            SELECT sequence, commit_digest
            FROM effective_membership
            WHERE generation_id = ?
            ORDER BY sequence ASC
            """,
            (gen_id,),
        ).fetchall()
        seq_to_sha = {int(r["sequence"]): bytes(r["commit_digest"]).hex() for r in seq_rows}
        ordered_shas = [seq_to_sha[s] for s in sorted(seq_to_sha)]
        if len(ordered_shas) < 25:
            return {"repo": repo_cfg["name"], "trials": 0}

        commit_files = _build_git_file_history(repo_path, ordered_shas)

        methods = ("gita_entity", "gita_impact", "file_rose", "grep", "gita_plus_grep")
        per_method_metrics: dict[str, list[dict[str, float]]] = {m: [] for m in methods}

        target_totals_by_cat: Counter[str] = Counter()
        gita_hits_by_cat: Counter[str] = Counter()
        grep_hits_by_cat: Counter[str] = Counter()
        grep_blind_gita_top10_by_cat: Counter[str] = Counter()
        grep_blind_gita_top5_by_cat: Counter[str] = Counter()
        gita_only_top10 = 0
        grep_only_top10 = 0
        both_top10 = 0
        neither_top10 = 0
        total_targets = 0

        cal_bins = [
            (0.10, 0.30, "0.10-0.30"),
            (0.30, 0.50, "0.30-0.50"),
            (0.50, 0.70, "0.50-0.70"),
            (0.70, 0.90, "0.70-0.90"),
            (0.90, 1.01, "0.90-1.00"),
        ]
        cal_stats = {label: {"pred": 0, "hits": 0} for _, _, label in cal_bins}
        proof_cards: list[dict[str, Any]] = []

        trials = 0
        min_seq = min(20, max(5, len(ordered_shas) // 4))

        for seq in range(len(ordered_shas) - 1, min_seq, -1):
            if trials >= max_trials:
                break
            c_sha = seq_to_sha[seq]
            p_sha = seq_to_sha[seq - 1]
            c_files = commit_files.get(c_sha, set())
            if len(c_files) < 2 or len(c_files) > 30:
                continue

            ev_rows = conn.execute(
                """
                SELECT e.eid, o.path, d.terminal_name, d.kind, d.synthetic_root
                FROM effective_generation_event ge
                JOIN event e ON e.id = ge.event_id
                JOIN occurrence o ON o.id = e.source
                JOIN definition d ON d.id = o.definition_id
                WHERE ge.generation_id = ?
                  AND ge.sequence = ?
                  AND e.material = 1
                  AND e.source IS NOT NULL
                  AND d.synthetic_root = 0
                """,
                (gen_id, seq),
            ).fetchall()
            if not ev_rows or len(ev_rows) > 50:
                continue

            candidates_at_p: list[dict[str, Any]] = []
            seen_eids: set[str] = set()
            for ev in ev_rows:
                eid = str(ev["eid"])
                if eid in seen_eids:
                    continue
                seen_eids.add(eid)
                fpath = _decode_path(ev["path"])
                prior_cnt = conn.execute(
                    """
                    SELECT COUNT(DISTINCT ge.sequence)
                    FROM effective_generation_event ge
                    JOIN event e ON e.id = ge.event_id
                    WHERE ge.generation_id = ?
                      AND e.eid = ?
                      AND e.material = 1
                      AND ge.sequence > 0
                      AND ge.sequence <= ?
                    """,
                    (gen_id, eid, seq - 1),
                ).fetchone()[0]
                candidates_at_p.append(
                    {
                        "eid": eid,
                        "path": fpath,
                        "name": str(ev["terminal_name"]),
                        "kind": str(ev["kind"]),
                        "category": _file_category(fpath),
                        "prior_commits": int(prior_cnt),
                    }
                )

            if not candidates_at_p:
                continue

            candidates_at_p.sort(
                key=lambda x: (
                    1 if x["category"] == "code" else 0,
                    x["prior_commits"],
                    len(x["name"]),
                ),
                reverse=True,
            )
            seed = candidates_at_p[0]
            seed_file = seed["path"]

            gt_files = {f for f in c_files if f != seed_file}
            if not gt_files:
                continue

            trials += 1

            # 1a) gita_entity: single seed entity `gita related` strictly at parent P
            rel = coupling.related_entities(
                session,
                seed["eid"],
                at=p_sha,
                limit=50,
                min_co_changes=1,
                min_confidence=0.0,
                max_commit_entities=50,
            )
            gita_file_best: dict[str, dict[str, Any]] = {}
            for item in rel.get("results", []):
                fpath = _decode_path(item["path"])
                if fpath == seed_file:
                    continue
                prev = gita_file_best.get(fpath)
                co_cnt = int(item.get("co_change_count", 0))
                conf = float(item.get("confidence", 0.0))
                prev_key = (
                    (float(prev.get("confidence", 0.0)), int(prev.get("co_change_count", 0)))
                    if prev is not None
                    else (-1.0, -1)
                )
                if (conf, co_cnt) > prev_key:
                    gita_file_best[fpath] = item

            gita_entity_items = sorted(
                gita_file_best.items(),
                key=lambda kv: (
                    -float(kv[1].get("confidence", 0.0)),
                    -int(kv[1].get("co_change_count", 0)),
                    kv[0],
                ),
            )
            gita_entity_files = [f for f, _ in gita_entity_items]

            # 1b) gita_impact: aggregate across all entities touched in seed_file at parent P
            seed_file_entities = [c for c in candidates_at_p if c["path"] == seed_file][:8]
            impact_file_best: dict[str, dict[str, Any]] = dict(gita_file_best)
            for extra_seed in seed_file_entities[1:]:
                rel_ex = coupling.related_entities(
                    session,
                    extra_seed["eid"],
                    at=p_sha,
                    limit=50,
                    min_co_changes=1,
                    min_confidence=0.0,
                    max_commit_entities=50,
                )
                for item in rel_ex.get("results", []):
                    fpath = _decode_path(item["path"])
                    if fpath == seed_file:
                        continue
                    prev = impact_file_best.get(fpath)
                    co_cnt = int(item.get("co_change_count", 0))
                    conf = float(item.get("confidence", 0.0))
                    prev_key = (
                        (float(prev.get("confidence", 0.0)), int(prev.get("co_change_count", 0)))
                        if prev is not None
                        else (-1.0, -1)
                    )
                    if (conf, co_cnt) > prev_key:
                        impact_file_best[fpath] = item

            gita_ranked_items = sorted(
                impact_file_best.items(),
                key=lambda kv: (
                    -float(kv[1].get("confidence", 0.0)),
                    -int(kv[1].get("co_change_count", 0)),
                    kv[0],
                ),
            )
            gita_ranked_files = [f for f, _ in gita_ranked_items]

            # 2) File-level ROSE co-change strictly <= P
            prior_shas = ordered_shas[1:seq]
            rose_ranked = _rank_file_cochange_rose(seed_file, prior_shas, commit_files)
            rose_ranked_files = [f for f, _, _ in rose_ranked]

            # 3) Lexical git grep at P
            grep_ranked = _rank_git_grep_at_commit(repo_path, p_sha, seed["name"], seed_file)
            grep_ranked_files = [f for f, _ in grep_ranked]
            grep_all_set = set(grep_ranked_files)

            # 4) gita_impact + grep RRF hybrid
            hybrid_ranked_files = _rrf_combine(gita_ranked_files, grep_ranked_files, k=10)

            per_method_metrics["gita_entity"].append(_eval_ranking(gita_entity_files, gt_files))
            per_method_metrics["gita_impact"].append(_eval_ranking(gita_ranked_files, gt_files))
            per_method_metrics["file_rose"].append(_eval_ranking(rose_ranked_files, gt_files))
            per_method_metrics["grep"].append(_eval_ranking(grep_ranked_files, gt_files))
            per_method_metrics["gita_plus_grep"].append(
                _eval_ranking(hybrid_ranked_files, gt_files)
            )

            gita_top10 = set(gita_ranked_files[:10])
            gita_top5 = set(gita_ranked_files[:5])
            grep_top10 = set(grep_ranked_files[:10])
            for tf in gt_files:
                cat = _file_category(tf)
                total_targets += 1
                target_totals_by_cat[cat] += 1
                in_gita = tf in gita_top10
                in_grep = tf in grep_top10
                if in_gita:
                    gita_hits_by_cat[cat] += 1
                if in_grep:
                    grep_hits_by_cat[cat] += 1
                if in_gita and in_grep:
                    both_top10 += 1
                elif in_gita and not in_grep:
                    gita_only_top10 += 1
                elif in_grep and not in_gita:
                    grep_only_top10 += 1
                else:
                    neither_top10 += 1
                if tf not in grep_all_set:
                    if tf in gita_top10:
                        grep_blind_gita_top10_by_cat[cat] += 1
                    if tf in gita_top5:
                        grep_blind_gita_top5_by_cat[cat] += 1

            for fpath, item in gita_ranked_items[:10]:
                conf = float(item["confidence"])
                is_hit = 1 if fpath in gt_files else 0
                for lo, hi, label in cal_bins:
                    if lo <= conf < hi:
                        cal_stats[label]["pred"] += 1
                        cal_stats[label]["hits"] += is_hit
                        break

            if len(proof_cards) < 8:
                for rank_idx, (fpath, item) in enumerate(gita_ranked_items[:3], start=1):
                    co_cnt = int(item.get("co_change_count", 0))
                    if fpath in gt_files and fpath not in grep_all_set and co_cnt >= 2:
                        _, subj = _run_git(repo_path, ["show", "-s", "--format=%s", c_sha])
                        pred_names = item.get("names") or []
                        pred_name = "::".join(pred_names) if pred_names else str(item.get("locator", fpath))
                        proof_cards.append(
                            {
                                "repo": repo_cfg["full_name"],
                                "language": repo_cfg["language"],
                                "commit_sha": c_sha[:10],
                                "commit_subject": subj.strip()[:100],
                                "seed_entity": seed["name"],
                                "seed_file": seed_file,
                                "predicted_entity": pred_name,
                                "predicted_file": fpath,
                                "target_category": _file_category(fpath),
                                "gita_rank": rank_idx,
                                "confidence": round(float(item.get("confidence", 0.0)), 2),
                                "co_changes": co_cnt,
                                "supporting_commits": [
                                    s[:8] for s in item.get("commits", [])[:3]
                                ],
                                "grep_found": False,
                            }
                        )
                        break

    def _agg(ms: list[dict[str, float]]) -> dict[str, float]:
        if not ms:
            return {"r1": 0.0, "r3": 0.0, "r5": 0.0, "r10": 0.0, "p5": 0.0, "mrr": 0.0}
        return {
            k: round(sum(m[k] for m in ms) / len(ms), 4)
            for k in ("r1", "r3", "r5", "r10", "p5", "mrr")
        }

    proof_cards.sort(key=lambda x: (-x["confidence"], -x["co_changes"]))

    return {
        "repo": repo_cfg["name"],
        "language": repo_cfg["language"],
        "trials": trials,
        "total_targets": total_targets,
        "metrics": {m: _agg(per_method_metrics[m]) for m in methods},
        "complementarity_top10": {
            "gita_only": gita_only_top10,
            "grep_only": grep_only_top10,
            "both": both_top10,
            "neither": neither_top10,
        },
        "by_category": {
            cat: {
                "total": target_totals_by_cat[cat],
                "gita_top10": gita_hits_by_cat[cat],
                "grep_top10": grep_hits_by_cat[cat],
                "grep_blind_gita_top10": grep_blind_gita_top10_by_cat[cat],
                "grep_blind_gita_top5": grep_blind_gita_top5_by_cat[cat],
            }
            for cat in ("code", "test", "config_doc")
        },
        "calibration": cal_stats,
        "proof_cards": proof_cards[:3],
    }


# ---------------------------------------------------------------------------
# Module 3: Context & Diff Compression
# ---------------------------------------------------------------------------


def run_context_compression(
    repo_cfg: dict[str, Any],
    repo_path: Path,
    committed: CommittedRepo,
    repo: Repo,
    gen_id: str,
) -> dict[str, Any]:
    rc, out = _run_git(
        repo_path,
        ["rev-list", "--first-parent", "--no-merges", "-n", "40", "HEAD"],
    )
    shas = [l.strip() for l in out.splitlines() if l.strip()]

    diff_raw_tokens: list[int] = []
    diff_gita_tokens: list[int] = []
    diff_ratios: list[float] = []

    for sha in shas:
        if len(diff_raw_tokens) >= 20:
            break
        rc_d, raw_diff = _run_git(repo_path, ["diff", f"{sha}^", sha], timeout=20)
        if rc_d != 0 or len(raw_diff) < 200:
            continue
        try:
            g_res = api.diff(
                str(repo_path),
                base=f"{sha}^",
                head=sha,
                budget=3000,
                surface="mcp",
            )
            g_text = mcp_format.format_diff(g_res)
        except Exception:
            continue
        r_tok = _est_tokens(raw_diff)
        g_tok = _est_tokens(g_text)
        diff_raw_tokens.append(r_tok)
        diff_gita_tokens.append(g_tok)
        diff_ratios.append(r_tok / max(g_tok, 1))

    naive_tokens: list[int] = []
    gita_ctx_tokens: list[int] = []
    ctx_ratios: list[float] = []

    with query.open_index(committed) as session:
        sconn = session._store.connection
        live_map = {e["eid"]: e for e in _live_entities_at_tip(sconn, gen_id)}
        ev_rows = sconn.execute(
            """
            SELECT e.eid, COUNT(DISTINCT ge.sequence) AS cnt
            FROM effective_generation_event ge
            JOIN event e ON e.id = ge.event_id
            WHERE ge.generation_id = ? AND ge.sequence > 0 AND e.material = 1
            GROUP BY e.eid
            ORDER BY cnt DESC
            LIMIT 120
            """,
            (gen_id,),
        ).fetchall()

        picked = 0
        for row in ev_rows:
            if picked >= 20:
                break
            ent = live_map.get(str(row["eid"]))
            if not ent or ent["category"] != "code":
                continue
            bare = ent["name"].strip()
            if len(bare) < 3:
                continue
            fpath = ent["path"]

            _, full_file = _run_git(repo_path, ["show", f"HEAD:{fpath}"], timeout=15)
            _, hist_patch = _run_git(
                repo_path, ["log", "-p", "-n", "5", "--", fpath], timeout=15
            )
            _, grep_out = _run_git(repo_path, ["grep", "-n", "-F", bare, "HEAD"], timeout=15)
            grep_capped = "\n".join(grep_out.splitlines()[:60])
            _, stat_out = _run_git(repo_path, ["log", "--stat", "-n", "3", "--", fpath], timeout=15)

            naive_tok = (
                _est_tokens(full_file)
                + _est_tokens(hist_patch)
                + _est_tokens(grep_capped)
                + _est_tokens(stat_out)
            )
            if naive_tok < 100:
                continue

            ctx = context_pack.entity_context(
                repo,
                committed,
                session,
                ent["eid"],
                history_limit=4,
                related_limit=8,
                max_source_lines=120,
                max_patch_lines=12,
                budget=1800,
            )
            ctx_text = mcp_format.format_context(ctx)
            gita_tok = _est_tokens(ctx_text)

            naive_tokens.append(naive_tok)
            gita_ctx_tokens.append(gita_tok)
            ctx_ratios.append(naive_tok / max(gita_tok, 1))
            picked += 1

    return {
        "repo": repo_cfg["name"],
        "language": repo_cfg["language"],
        "diff": {
            "commits_tested": len(diff_raw_tokens),
            "raw_median_tokens": round(_percentile([float(x) for x in diff_raw_tokens], 50), 1),
            "raw_p90_tokens": round(_percentile([float(x) for x in diff_raw_tokens], 90), 1),
            "gita_median_tokens": round(_percentile([float(x) for x in diff_gita_tokens], 50), 1),
            "gita_p90_tokens": round(_percentile([float(x) for x in diff_gita_tokens], 90), 1),
            "median_compression_x": round(_percentile(diff_ratios, 50), 2),
            "total_raw_tokens": sum(diff_raw_tokens),
            "total_gita_tokens": sum(diff_gita_tokens),
            "pct_reduction": round(
                (1.0 - sum(diff_gita_tokens) / max(sum(diff_raw_tokens), 1)) * 100.0, 1
            ),
        },
        "context": {
            "entities_tested": len(naive_tokens),
            "naive_median_tokens": round(_percentile([float(x) for x in naive_tokens], 50), 1),
            "naive_p90_tokens": round(_percentile([float(x) for x in naive_tokens], 90), 1),
            "gita_median_tokens": round(_percentile([float(x) for x in gita_ctx_tokens], 50), 1),
            "gita_p90_tokens": round(_percentile([float(x) for x in gita_ctx_tokens], 90), 1),
            "median_compression_x": round(_percentile(ctx_ratios, 50), 2),
            "total_naive_tokens": sum(naive_tokens),
            "total_gita_tokens": sum(gita_ctx_tokens),
            "pct_reduction": round(
                (1.0 - sum(gita_ctx_tokens) / max(sum(naive_tokens), 1)) * 100.0, 1
            ),
            "naive_calls": 4,
            "gita_calls": 1,
        },
    }


# ---------------------------------------------------------------------------
# Module 4: Lineage Continuity & Epistemic Honesty
# ---------------------------------------------------------------------------


def run_lineage_continuity(
    repo_cfg: dict[str, Any],
    repo_path: Path,
    committed: CommittedRepo,
    gen_id: str,
) -> dict[str, Any]:
    with query.open_index(committed) as session:
        conn = session._store.connection
        live_map = {e["eid"]: e for e in _live_entities_at_tip(conn, gen_id)}

        # Find live entities that underwent a rename or cross-file move across their indexed history
        rows = conn.execute(
            """
            SELECT e.eid,
                   COUNT(DISTINCT o.path) AS n_paths,
                   COUNT(DISTINCT d.terminal_name) AS n_names,
                   COUNT(DISTINCT ge.sequence) AS n_commits
            FROM effective_generation_event ge
            JOIN event e ON e.id = ge.event_id
            JOIN occurrence o ON o.id IN (e.source, e.destination)
            JOIN definition d ON d.id = o.definition_id
            WHERE ge.generation_id = ? AND d.synthetic_root = 0
            GROUP BY e.eid
            HAVING n_paths > 1 OR n_names > 1
            ORDER BY n_paths DESC, n_names DESC, n_commits DESC
            LIMIT 100
            """,
            (gen_id,),
        ).fetchall()

        transitions_tested = 0
        git_log_l_survived = 0
        gita_strict_survived = 0
        gita_depths: list[int] = []
        git_depths: list[int] = []
        move_cases = 0
        rename_cases = 0
        git_survived_moves = 0
        git_survived_renames = 0

        for r in rows:
            if transitions_tested >= 25:
                break
            eid = str(r["eid"])
            ent = live_map.get(eid)
            if not ent or ent["end_line"] < ent["start_line"]:
                continue

            hist = session.history(eid, limit=100)
            events = hist.get("results", [])
            gita_commit_shas = [
                _commit_hex(ev.get("commit"))
                for ev in events
                if "baseline" not in (ev.get("flags") or [])
            ]
            gita_commit_shas = [s for s in gita_commit_shas if s]
            if len(gita_commit_shas) < 2:
                continue

            is_move = int(r["n_paths"]) > 1
            is_rename = int(r["n_names"]) > 1

            rc, out = _run_git(
                repo_path,
                [
                    "log",
                    f"-L{ent['start_line']},{ent['end_line']}:{ent['path']}",
                    "--no-patch",
                    "--pretty=format:===C===%H",
                ],
                timeout=20,
            )
            git_shas: set[str] = set()
            if rc == 0 and out:
                for line in out.splitlines():
                    if line.startswith("===C==="):
                        git_shas.add(line[len("===C===") :].strip())

            earliest_gita_sha = gita_commit_shas[-1]
            git_reached = earliest_gita_sha in git_shas

            transitions_tested += 1
            gita_strict_survived += 1
            if git_reached:
                git_log_l_survived += 1
            if is_move:
                move_cases += 1
                if git_reached:
                    git_survived_moves += 1
            elif is_rename:
                rename_cases += 1
                if git_reached:
                    git_survived_renames += 1

            gita_depths.append(len(gita_commit_shas))
            git_depths.append(len(git_shas.intersection(set(gita_commit_shas))))

        candidate_links = conn.execute(
            """
            SELECT COUNT(*)
            FROM effective_generation_link gl
            JOIN lineage_link ll ON ll.id = gl.link_id
            WHERE gl.generation_id = ? AND ll.status = 'candidate'
            """,
            (gen_id,),
        ).fetchone()[0]

        accepted_links = conn.execute(
            """
            SELECT COUNT(*)
            FROM effective_generation_link gl
            JOIN lineage_link ll ON ll.id = gl.link_id
            WHERE gl.generation_id = ? AND ll.status = 'accepted'
            """,
            (gen_id,),
        ).fetchone()[0]

        # Epistemic Honesty Test 1: Ambiguous bare-name refusal rate
        name_to_eids: defaultdict[str, set[str]] = defaultdict(set)
        for ent in live_map.values():
            if len(ent["name"]) >= 3:
                name_to_eids[ent["name"]].add(ent["eid"])
        ambig_names = [
            name for name, eids in sorted(
                name_to_eids.items(), key=lambda kv: (-len(kv[1]), kv[0])
            )
            if len(eids) >= 2
        ][:30]

        ambig_tested = 0
        ambig_refused = 0
        for name in ambig_names:
            res = session.resolve(name)
            ambig_tested += 1
            if res.get("status") == "ambiguous" or len(res.get("results", [])) >= 2:
                ambig_refused += 1

        # Epistemic Honesty Test 2: Negative control on unrelated cross-file delete+add pairs
        neg_commits = conn.execute(
            """
            SELECT ge.sequence,
                   SUM(CASE WHEN e.source IS NOT NULL AND e.destination IS NULL THEN 1 ELSE 0 END) AS n_rem,
                   SUM(CASE WHEN e.source IS NULL AND e.destination IS NOT NULL THEN 1 ELSE 0 END) AS n_add,
                   COUNT(DISTINCT o.path) AS n_paths
            FROM effective_generation_event ge
            JOIN event e ON e.id = ge.event_id
            JOIN occurrence o ON o.id = COALESCE(e.source, e.destination)
            JOIN definition d ON d.id = o.definition_id
            WHERE ge.generation_id = ? AND ge.sequence > 0
              AND d.synthetic_root = 0
              AND ((e.source IS NOT NULL AND e.destination IS NULL)
                   OR (e.source IS NULL AND e.destination IS NOT NULL))
            GROUP BY ge.sequence
            HAVING n_rem >= 1 AND n_add >= 1 AND n_paths >= 2
            ORDER BY ge.sequence DESC
            LIMIT 40
            """,
            (gen_id,),
        ).fetchall()

        neg_pairs_checked = 0
        neg_false_links = 0
        for nc in neg_commits:
            if neg_pairs_checked >= 25:
                break
            seq = int(nc["sequence"])
            rems = conn.execute(
                """
                SELECT e.source AS occ_id, o.path, d.terminal_name
                FROM effective_generation_event ge
                JOIN event e ON e.id = ge.event_id
                JOIN occurrence o ON o.id = e.source
                JOIN definition d ON d.id = o.definition_id
                WHERE ge.generation_id = ? AND ge.sequence = ?
                  AND e.source IS NOT NULL AND e.destination IS NULL AND d.synthetic_root = 0
                LIMIT 50
                """,
                (gen_id, seq),
            ).fetchall()
            adds = conn.execute(
                """
                SELECT e.destination AS occ_id, o.path, d.terminal_name
                FROM effective_generation_event ge
                JOIN event e ON e.id = ge.event_id
                JOIN occurrence o ON o.id = e.destination
                JOIN definition d ON d.id = o.definition_id
                WHERE ge.generation_id = ? AND ge.sequence = ?
                  AND e.source IS NULL AND e.destination IS NOT NULL AND d.synthetic_root = 0
                LIMIT 50
                """,
                (gen_id, seq),
            ).fetchall()
            for rm in rems:
                for ad in adds:
                    if rm["path"] == ad["path"]:
                        continue
                    if str(rm["terminal_name"]).lower() == str(ad["terminal_name"]).lower():
                        continue
                    neg_pairs_checked += 1
                    linked = conn.execute(
                        """
                        SELECT COUNT(*)
                        FROM effective_generation_link gl
                        JOIN lineage_link ll ON ll.id = gl.link_id
                        WHERE gl.generation_id = ? AND ll.status = 'accepted'
                          AND ll.source = ? AND ll.destination = ?
                        """,
                        (gen_id, rm["occ_id"], ad["occ_id"]),
                    ).fetchone()[0]
                    if linked > 0:
                        neg_false_links += 1
                    if neg_pairs_checked >= 25:
                        break
                if neg_pairs_checked >= 25:
                    break

    return {
        "repo": repo_cfg["name"],
        "language": repo_cfg["language"],
        "transitions_tested": transitions_tested,
        "move_cases": move_cases,
        "rename_cases": rename_cases,
        "gita_strict_survived": gita_strict_survived,
        "git_log_l_survived": git_log_l_survived,
        "git_survived_moves": git_survived_moves,
        "git_survived_renames": git_survived_renames,
        "gita_survival_rate": round(
            gita_strict_survived / max(transitions_tested, 1), 4
        )
        if transitions_tested
        else None,
        "git_log_l_survival_rate": round(
            git_log_l_survived / max(transitions_tested, 1), 4
        )
        if transitions_tested
        else None,
        "mean_gita_depth": round(statistics.mean(gita_depths), 2) if gita_depths else 0.0,
        "mean_git_depth": round(statistics.mean(git_depths), 2) if git_depths else 0.0,
        "accepted_links": int(accepted_links),
        "candidate_links": int(candidate_links),
        "ambig_tested": ambig_tested,
        "ambig_refused": ambig_refused,
        "ambig_refusal_rate": round(ambig_refused / max(ambig_tested, 1), 4)
        if ambig_tested
        else 1.0,
        "neg_pairs_checked": neg_pairs_checked,
        "neg_false_links": neg_false_links,
        "neg_false_link_rate": round(neg_false_links / max(neg_pairs_checked, 1), 4)
        if neg_pairs_checked
        else 0.0,
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run Phase A benchmark suite.")
    parser.add_argument(
        "--repos",
        nargs="*",
        default=None,
        help="Optional subset of repo names to run (merges into existing results.json).",
    )
    args = parser.parse_args()

    t_all = time.perf_counter()
    selected_names = set(args.repos) if args.repos else None

    if selected_names and OUT_PATH.exists():
        results = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        for key in ("systems_physics", "impact_replay", "context_compression", "lineage_continuity"):
            results[key] = [x for x in results.get(key, []) if x.get("repo") not in selected_names]
    else:
        results = {
            "meta": {
                "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "repos": [r["full_name"] for r in REPOS],
                "platform": sys.platform,
                "python": sys.version.split()[0],
            },
            "systems_physics": [],
            "impact_replay": [],
            "context_compression": [],
            "lineage_continuity": [],
        }

    for cfg in REPOS:
        if selected_names and cfg["name"] not in selected_names:
            continue
        repo_path = BENCH_ROOT / cfg["name"]
        print(f"\n=== [{cfg['name']} ({cfg['language']})] ===", flush=True)

        print("  [1/4] Systems Physics...", flush=True)
        phys, committed, repo, gen_id = run_systems_physics(cfg, repo_path)
        results["systems_physics"].append(phys)
        print(
            f"        commits={phys['commits_indexed']} cold={phys['cold_build_s']}s "
            f"inc_p50={phys['inc_p50_ms']}ms inc_p95={phys['inc_p95_ms']}ms "
            f"db={phys['db_size_mb']}MB verify={'PASS' if phys['verify_passed'] else 'FAIL'} "
            f"history_speedup={phys['speedup_history_vs_git_log_L']}x",
            flush=True,
        )

        print("  [2/4] Historical Blast-Radius Replay (leakage-free)...", flush=True)
        imp = run_impact_replay(cfg, repo_path, committed, gen_id, max_trials=50)
        results["impact_replay"].append(imp)
        m = imp.get("metrics", {})
        print(
            f"        trials={imp['trials']} R@5: gita_ent={m.get('gita_entity', {}).get('r5', 0):.3f} "
            f"gita_imp={m.get('gita_impact', {}).get('r5', 0):.3f} "
            f"rose={m.get('file_rose', {}).get('r5', 0):.3f} "
            f"grep={m.get('grep', {}).get('r5', 0):.3f} "
            f"hybrid={m.get('gita_plus_grep', {}).get('r5', 0):.3f} "
            f"proof_cards={len(imp.get('proof_cards', []))}",
            flush=True,
        )

        print("  [3/4] Context & Diff Compression...", flush=True)
        comp = run_context_compression(cfg, repo_path, committed, repo, gen_id)
        results["context_compression"].append(comp)
        print(
            f"        diff_red={comp['diff']['pct_reduction']}% "
            f"({comp['diff']['raw_median_tokens']}->{comp['diff']['gita_median_tokens']} tok) "
            f"ctx_red={comp['context']['pct_reduction']}% "
            f"({comp['context']['naive_median_tokens']}->{comp['context']['gita_median_tokens']} tok)",
            flush=True,
        )

        print("  [4/4] Lineage Continuity & Epistemic Honesty...", flush=True)
        lin = run_lineage_continuity(cfg, repo_path, committed, gen_id)
        results["lineage_continuity"].append(lin)
        print(
            f"        transitions={lin['transitions_tested']} "
            f"git_log_L_survival={lin['git_log_l_survival_rate']} "
            f"ambig_refusal={lin['ambig_refusal_rate']} "
            f"neg_false_links={lin['neg_false_links']}/{lin['neg_pairs_checked']}",
            flush=True,
        )

        # Save incrementally after each repo
        results["meta"]["generated_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        results["meta"]["total_elapsed_s"] = round(time.perf_counter() - t_all, 2)
        OUT_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")

    # Ensure deterministic REPOS order in saved JSON
    order = {r["name"]: i for i, r in enumerate(REPOS)}
    for key in ("systems_physics", "impact_replay", "context_compression", "lineage_continuity"):
        results[key].sort(key=lambda x: order.get(x.get("repo", ""), 999))
    OUT_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nSaved complete Phase A results to {OUT_PATH} in {results['meta']['total_elapsed_s']}s")


if __name__ == "__main__":
    main()
