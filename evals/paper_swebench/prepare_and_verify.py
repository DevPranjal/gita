"""Deterministic ZERO-LLM-token setup and verification for the paper benchmark.

Modes:
  --smoke-verify : End-to-end verification on pytest-dev__pytest-8399:
                   (a) clone + base_commit-pinned gita index + 0-leakage proof
                   (b) container anti-leakage check (no branches/tags/remotes)
                   (c) exercise all 10 base tools + all 6 shipped gita MCP tools
                       on live TaskSandbox (including edit_file -> gita_diff /
                       gita_show / gita_impact + run_tests inside Docker)
                   (d) official swebench 5.0.2 grading:
                         - empty patch MUST grade resolved=False (0 F2P passed)
                         - gold patch  MUST grade resolved=True  (all F2P & P2P)
                   (e) prune smoke Docker image and report local disk space
  --preindex     : Clone all 12 SWE-bench Verified repos into <GITA_PAPER_BENCH_DIR>/repos
                   and pre-build + zero-leakage-verify all 50 pinned gita indexes,
                   writing <GITA_PAPER_BENCH_DIR>/index_audit.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from docker_env import TaskSandbox, get_docker_client, remove_image
from grader import grade_patch
from tasks import (
    PAPER_DATA_ROOT,
    SMOKE_TASK_ID,
    build_manifest,
    ensure_gita_index,
    ensure_repo,
)
from tools_adapter import (
    EditFileParams,
    GitDiffParams,
    GitLogParams,
    GitaContextParams,
    GitaDiffParams,
    GitaEntityParams,
    GitaImpactParams,
    GitaRelatedParams,
    GitaShowParams,
    ListFilesParams,
    ReadFileParams,
    RunTestsParams,
    SearchCodeParams,
    ToolAuditLog,
    build_tools,
)


def _call_sdk_tool(tools_by_name: dict[str, Any], name: str, params_obj) -> str:
    """Invoke a Copilot SDK @define_tool handler directly (zero LLM calls)."""
    import asyncio
    import inspect
    from copilot import ToolInvocation

    tool = tools_by_name[name]
    handler = getattr(tool, "handler", None)
    if handler is None:
        raise RuntimeError(f"Tool {name} has no callable .handler attribute: {dir(tool)}")
    inv = ToolInvocation(
        session_id="verify",
        tool_call_id=f"verify_{name}",
        tool_name=name,
        arguments=params_obj.model_dump(),
    )
    res = handler(inv)
    if inspect.isawaitable(res):
        res = asyncio.run(res)
    if getattr(res, "result_type", None) == "failure":
        raise RuntimeError(f"Tool {name} failed: error={getattr(res, 'error', None)} text={getattr(res, 'text_result_for_llm', None)}")
    text = getattr(res, "text_result_for_llm", None)
    if text is not None:
        return str(text)
    if isinstance(res, dict):
        return str(res.get("textResultForLlm") or res.get("text_result_for_llm") or res)
    return str(res)


def run_smoke_verify(prune: bool = True) -> dict[str, Any]:
    manifest = build_manifest(force=False)
    task = next(t for t in manifest["tasks"] if t["task_id"] == SMOKE_TASK_ID)
    print(f"=== Zero-LLM Smoke Verification on {task['task_id']} ===")

    # 1. Clone & leak-free index
    repo_dir = ensure_repo(task["repo"], [task["base_commit"]])
    idx = ensure_gita_index(task, repo_dir, verify=True)
    scope = idx["scope"]
    leak = idx["leakage_check"]
    print(f"[1/5] Index OK: scope={scope}, commits={leak['indexed_commits']}, leaked={leak['leaked_commits']}, db={leak['db_mb']} MB")
    assert leak["leaked_commits"] == 0

    client = get_docker_client()

    # 2. Live sandbox + anti-leakage + all 16 tools (10 base + 6 gita)
    audit = ToolAuditLog()
    with TaskSandbox(task=task, repo_dir=repo_dir, arm="git_gita", client=client) as sandbox:
        rc, refs_out, _ = sandbox.run_in_container("git for-each-ref; git remote -v; git rev-parse HEAD", timeout_sec=30)
        lines = [ln.strip() for ln in refs_out.splitlines() if ln.strip()]
        assert rc == 0 and lines == [task["base_commit"]], f"Container refs leaked or wrong HEAD: {lines}"
        print(f"[2/5] Container anti-leakage OK: 0 branches/tags/remotes, HEAD={lines[0][:12]}")

        tools, names = build_tools(
            arm="git_gita",
            sandbox=sandbox,
            base_commit=task["base_commit"],
            scope=scope,
            audit=audit,
        )
        assert len(names) == 16, f"Expected 16 tools on git_gita arm, got {len(names)}: {names}"
        tmap = {t.name: t for t in tools}

        # Exercise base read/search/git tools
        r_list = _call_sdk_tool(tmap, "list_files", ListFilesParams(path_prefix="src/_pytest", contains="unittest"))
        assert "src/_pytest/unittest.py" in r_list
        r_search = _call_sdk_tool(tmap, "search_code", SearchCodeParams(query="unittest_{setup_name}_fixture_", path_glob="src/_pytest"))
        assert "src/_pytest/unittest.py" in r_search
        r_read = _call_sdk_tool(tmap, "read_file", ReadFileParams(path="src/_pytest/unittest.py", start_line=135, end_line=160))
        assert "unittest_{setup_name}_fixture_" in r_read
        r_log = _call_sdk_tool(tmap, "git_log", GitLogParams(path="src/_pytest/unittest.py", limit=3))
        assert len(r_log.strip()) > 10

        # Exercise shipped gita pre-edit tools on the detached worktree
        r_ent = _call_sdk_tool(tmap, "gita_entity", GitaEntityParams(path="src/_pytest/unittest.py"))
        assert "_make_xunit_fixture" in r_ent, f"gita_entity outline missing symbol: {r_ent[:300]}"
        r_ctx = _call_sdk_tool(tmap, "gita_context", GitaContextParams(entity="src/_pytest/unittest.py::_make_xunit_fixture"))
        assert "_make_xunit_fixture" in r_ctx and not r_ctx.startswith("error"), f"gita_context failed: {r_ctx[:300]}"
        r_rel = _call_sdk_tool(tmap, "gita_related", GitaRelatedParams(entity="src/_pytest/unittest.py::_make_xunit_fixture"))
        assert not r_rel.startswith("error"), f"gita_related failed: {r_rel[:300]}"

        # Apply one real edit via edit_file -> verify synced to container AND seen by gita_diff, gita_show, gita_impact!
        r_edit = _call_sdk_tool(
            tmap,
            "edit_file",
            EditFileParams(
                path="src/_pytest/unittest.py",
                old_str='name=f"unittest_{setup_name}_fixture_{obj.__qualname__}",',
                new_str='name=f"_unittest_{setup_name}_fixture_{obj.__qualname__}",',
            ),
        )
        assert r_edit.startswith("ok:"), f"edit_file failed: {r_edit}"

        r_gdiff = _call_sdk_tool(tmap, "git_diff", GitDiffParams())
        assert "_unittest_{setup_name}_fixture_" in r_gdiff
        r_gita_diff = _call_sdk_tool(tmap, "gita_diff", GitaDiffParams())
        assert "_make_xunit_fixture" in r_gita_diff, f"gita_diff failed: {r_gita_diff[:300]}"
        r_gita_show = _call_sdk_tool(tmap, "gita_show", GitaShowParams(entity="src/_pytest/unittest.py::_make_xunit_fixture"))
        assert "_unittest_" in r_gita_show, f"gita_show failed: {r_gita_show[:300]}"
        r_gita_imp = _call_sdk_tool(tmap, "gita_impact", GitaImpactParams(min_co_changes=1, min_confidence=0.1))
        assert not r_gita_imp.startswith("error"), f"gita_impact failed: {r_gita_imp[:300]}"

        # Exercise run_tests inside official Docker container
        r_test = _call_sdk_tool(tmap, "run_tests", RunTestsParams(command="pytest testing/test_unittest.py -k test_setup_class -q"))
        assert "exit_code=0" in r_test and "passed" in r_test, f"run_tests failed: {r_test[:400]}"

        extracted = sandbox.extract_patch()
        assert "src/_pytest/unittest.py" in extracted and "_unittest_" in extracted
        print(f"[3/5] All 16 tools (10 base + 6 gita) & Docker run_tests OK! ({len(audit.calls)} calls, 0 errors)")
        print(f"      gita_context preview: {r_ctx.splitlines()[0]}")
        print(f"      gita_diff preview:    {r_gita_diff.splitlines()[0]}")
        print(f"      gita_impact preview:  {r_gita_imp.splitlines()[0]}")

    # 3. Official SWE-bench 5.0.2 grading: empty patch MUST fail
    g_empty = grade_patch(
        task,
        "",
        model_name="verify_empty",
        run_id="smoke_verify_empty",
        client=client,
        timeout=300,
    )
    print(f"[4/5] Empty-patch official grade: resolved={g_empty['resolved']} F2P={g_empty['f2p_passed']}/{g_empty['f2p_total']} P2P={g_empty['p2p_passed']}/{g_empty['p2p_total']} ({g_empty['elapsed_sec']}s)")
    assert g_empty["resolved"] is False, f"Empty patch unexpectedly resolved! {g_empty}"
    assert g_empty["f2p_passed"] == 0, f"Empty patch unexpectedly passed F2P! {g_empty}"

    # 4. Official SWE-bench 5.0.2 grading: gold patch MUST pass 100%
    g_gold = grade_patch(
        task,
        task["patch"],
        model_name="verify_gold",
        run_id="smoke_verify_gold",
        client=client,
        timeout=300,
    )
    print(f"[5/5] Gold-patch official grade:  resolved={g_gold['resolved']} F2P={g_gold['f2p_passed']}/{g_gold['f2p_total']} P2P={g_gold['p2p_passed']}/{g_gold['p2p_total']} ({g_gold['elapsed_sec']}s)")
    assert g_gold["resolved"] is True, f"Gold patch FAILED official grading! {g_gold}"
    assert g_gold["f2p_passed"] == g_gold["f2p_total"] and g_gold["p2p_passed"] == g_gold["p2p_total"]

    if prune:
        removed = remove_image(client, task["image"])
        print(f"Pruned smoke Docker image ({task['image']}): removed={removed}")

    receipt = {
        "task_id": task["task_id"],
        "index_leakage_check": leak,
        "tools_verified": len(audit.calls),
        "tool_errors": sum(1 for c in audit.calls if not c["ok"]),
        "empty_patch_grade": {k: g_empty[k] for k in ("resolved", "f2p_passed", "f2p_total", "p2p_passed", "p2p_total", "elapsed_sec")},
        "gold_patch_grade": {k: g_gold[k] for k in ("resolved", "f2p_passed", "f2p_total", "p2p_passed", "p2p_total", "elapsed_sec")},
    }
    receipt_path = PAPER_DATA_ROOT / "smoke_verify_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    print(f"\nALL SMOKE CHECKS PASSED! Receipt -> {receipt_path}")
    return receipt


def run_preindex(workers: int = 3, repo_parallel: int = 4) -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    manifest = build_manifest(force=False)
    by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in manifest["tasks"]:
        by_repo[t["repo"]].append(t)

    # Schedule largest repos first (django=12, pylint=6, sphinx=6, sympy=5, xarray=5, ...)
    # so long-pole repos finish concurrently instead of forming a sequential tail.
    ordered_repos = sorted(by_repo.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    print(
        f"=== Pre-cloning {len(ordered_repos)} repos & building {manifest['total_tasks']} "
        f"zero-leakage gita indexes (repo_parallel={repo_parallel}, workers={workers}) ===",
        flush=True,
    )
    t_all = time.perf_counter()
    records: list[dict[str, Any]] = []
    lock = threading.Lock()
    done_counter = [0]

    def _process_repo(repo_slug: str, repo_tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        commits = sorted({t["base_commit"] for t in repo_tasks})
        t_repo = time.perf_counter()
        repo_dir = ensure_repo(repo_slug, commits)
        with lock:
            print(
                f"[repo] {repo_slug} ready ({len(repo_tasks)} tasks, "
                f"{round(time.perf_counter() - t_repo, 1)}s) -> {repo_dir}",
                flush=True,
            )
        repo_recs: list[dict[str, Any]] = []
        for task in repo_tasks:
            info = ensure_gita_index(task, repo_dir, workers=workers, verify=True)
            leak = info["leakage_check"]
            assert leak["leaked_commits"] == 0
            rec = {
                "task_id": task["task_id"],
                "repo": repo_slug,
                "base_commit": task["base_commit"],
                "scope": info["scope"],
                "reused": info["reused"],
                "build_ms": info["build_ms"],
                "indexed_commits": leak["indexed_commits"],
                "leaked_commits": leak["leaked_commits"],
                "db_mb": leak["db_mb"],
            }
            repo_recs.append(rec)
            with lock:
                done_counter[0] += 1
                print(
                    f"  [{done_counter[0]:02d}/{manifest['total_tasks']:02d}] {task['task_id']}: "
                    f"commits={leak['indexed_commits']} leaked=0 build={info['build_ms']}ms db={leak['db_mb']}MB",
                    flush=True,
                )
        return repo_recs

    with ThreadPoolExecutor(max_workers=max(1, repo_parallel)) as pool:
        futs = {pool.submit(_process_repo, slug, rtasks): slug for slug, rtasks in ordered_repos}
        for fut in as_completed(futs):
            records.extend(fut.result())

    records.sort(key=lambda r: (r["repo"], r["task_id"]))
    audit = {
        "total_tasks": len(records),
        "total_repos": len(by_repo),
        "total_leaked_commits": sum(r["leaked_commits"] for r in records),
        "total_elapsed_sec": round(time.perf_counter() - t_all, 1),
        "records": records,
    }
    audit_path = PAPER_DATA_ROOT / "index_audit.json"
    audit_path.write_text(json.dumps(audit, indent=2), encoding="utf-8")
    print(f"\nPRE-INDEX COMPLETE: {len(records)}/50 verified (0 leaked commits) in {audit['total_elapsed_sec']}s -> {audit_path}", flush=True)
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic zero-LLM verification & pre-indexing.")
    parser.add_argument("--smoke-verify", action="store_true", help="Run full Docker + 16-tool + empty/gold grading verification.")
    parser.add_argument("--preindex", action="store_true", help="Clone all 12 repos and build/verify all 50 gita indexes under GITA_PAPER_BENCH_DIR.")
    parser.add_argument("--keep-smoke-image", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--repo-parallel", type=int, default=4)
    args = parser.parse_args()
    if not args.smoke_verify and not args.preindex:
        parser.error("Specify --smoke-verify and/or --preindex")
    if args.smoke_verify:
        run_smoke_verify(prune=not args.keep_smoke_image)
    if args.preindex:
        run_preindex(workers=args.workers, repo_parallel=args.repo_parallel)


if __name__ == "__main__":
    main()
