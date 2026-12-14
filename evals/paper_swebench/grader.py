"""Official SWE-bench Verified pass@1 Docker grader and paper-grade statistical
analysis suite.

Uses ``swebench 5.0.2`` directly (``make_test_spec``, ``get_eval_report``,
``GIT_APPLY_CMDS``, ``exec_run_with_timeout``) with explicit UTF-8 + LF
file handling so Linux containers execute identically on Windows hosts.

Can be invoked in three ways:
  1. Library call ``grade_patch(task, model_patch, model_name, run_id, client)``
     right after each task completes (so Docker images can be pruned immediately
     to keep local disk usage minimal).
  2. Standalone CLI ``python evals/paper_swebench/grader.py grade --predictions ...``
     to independently re-grade any standard SWE-bench predictions JSONL.
  3. Standalone CLI ``python evals/paper_swebench/grader.py analyze`` to compute
     pass@1, exact McNemar p-values, paired bootstrap 95% CIs, single- vs
     multi-file & difficulty stratifications, localization-to-resolution funnel,
     token/cost/turn efficiency, and LaTeX-ready paper tables.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import random
import re
import tarfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import docker
from scipy import stats

from swebench.harness.constants import (
    APPLY_PATCH_FAIL,
    APPLY_PATCH_PASS,
    CONTAINER_PATCH_FILE,
    LOG_REPORT,
    LOG_TEST_OUTPUT,
)
from swebench.harness.docker_utils import exec_run_with_timeout
from swebench.harness.grading import get_eval_report
from swebench.harness.run_evaluation import GIT_APPLY_CMDS
from swebench.harness.utils import make_test_spec

from docker_env import CONTAINER_WORKDIR, ensure_image, get_docker_client
from tasks import EVAL_LOGS_DIR, PAPER_DATA_ROOT, build_manifest

GRADES_PATH = PAPER_DATA_ROOT / "grades.jsonl"
RUNS_PATH = PAPER_DATA_ROOT / "runs.jsonl"


def _copy_bytes_to_container(container, content: bytes, dest_posix: str) -> None:
    """Upload bytes to an absolute POSIX path inside `container` with LF intact."""
    dest_dir = str(Path(dest_posix).parent).replace("\\", "/")
    dest_name = Path(dest_posix).name
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=dest_name)
        info.size = len(content)
        info.mode = 0o755 if dest_name.endswith(".sh") else 0o644
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(content))
    buf.seek(0)
    ok = container.put_archive(dest_dir or "/", buf.getvalue())
    if not ok:
        raise RuntimeError(f"put_archive failed for {dest_posix}")


def grade_patch(
    task: dict[str, Any],
    model_patch: str,
    *,
    model_name: str,
    run_id: str,
    client: docker.DockerClient | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Grade one candidate patch inside a fresh official SWE-bench Verified container.

    Applies `model_patch` using the exact official ``GIT_APPLY_CMDS`` chain,
    executes the official ``test_spec.eval_script`` (which applies ``test_patch``
    and runs ``FAIL_TO_PASS`` + ``PASS_TO_PASS`` inside ``conda activate testbed``),
    and scores the resulting log with ``swebench.harness.grading.get_eval_report``.
    """
    client = client or get_docker_client()
    test_spec = make_test_spec(task)
    instance_id = test_spec.instance_id

    safe_model = model_name.replace("/", "__")
    log_dir = EVAL_LOGS_DIR / run_id / safe_model / instance_id
    log_dir.mkdir(parents=True, exist_ok=True)
    test_output_path = log_dir / LOG_TEST_OUTPUT
    report_path = log_dir / LOG_REPORT

    normalized_patch = (model_patch or "").replace("\r\n", "\n")
    pred = {
        "instance_id": instance_id,
        "model_name_or_path": model_name,
        "model_patch": normalized_patch,
    }

    ensure_image(client, test_spec.image)
    cname = f"sweb_grade_{instance_id.lower()}_{run_id}"[:63]
    cname = re.sub(r"[^a-zA-Z0-9_.-]", "_", cname)
    try:
        old = client.containers.get(cname)
        old.remove(force=True)
    except Exception:
        pass

    t0 = time.perf_counter()
    container = None
    patch_applied = False
    apply_cmd_used = ""
    timed_out = False
    eval_error: str | None = None

    try:
        container = client.containers.create(
            image=test_spec.image,
            name=cname,
            user="root",
            detach=True,
            command="tail -f /dev/null",
        )
        container.start()

        # 1. Apply candidate patch (skip apply if patch is empty; still run eval
        #    so empty patches are honestly verified to fail FAIL_TO_PASS).
        patch_file = log_dir / "patch.diff"
        patch_file.write_bytes(normalized_patch.encode("utf-8"))

        if normalized_patch.strip():
            _copy_bytes_to_container(container, normalized_patch.encode("utf-8"), CONTAINER_PATCH_FILE)
            last_output = ""
            for attempt, git_apply_cmd in enumerate(GIT_APPLY_CMDS):
                if attempt:
                    container.exec_run(
                        ["/bin/bash", "-c", "git checkout -- . ; git clean -fd"],
                        workdir=CONTAINER_WORKDIR,
                        user="root",
                    )
                val = container.exec_run(
                    f"{git_apply_cmd} {CONTAINER_PATCH_FILE}",
                    workdir=CONTAINER_WORKDIR,
                    user="root",
                )
                last_output = (val.output or b"").decode("utf-8", errors="replace")
                if val.exit_code == 0:
                    patch_applied = True
                    apply_cmd_used = git_apply_cmd
                    break
            if not patch_applied:
                rev = container.exec_run(
                    f"git apply --check --reverse {CONTAINER_PATCH_FILE}",
                    workdir=CONTAINER_WORKDIR,
                    user="root",
                )
                if rev.exit_code == 0:
                    patch_applied = True
                    apply_cmd_used = "reverse-verified"
            if not patch_applied:
                test_output_path.write_text(f"{APPLY_PATCH_FAIL}:\n{last_output}\n", encoding="utf-8", newline="\n")
                eval_error = f"{APPLY_PATCH_FAIL}: {last_output[:400]}"
                report = {
                    instance_id: {
                        "patch_is_None": False,
                        "patch_exists": True,
                        "patch_successfully_applied": False,
                        "resolved": False,
                    }
                }
                report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
                return {
                    "task_id": instance_id,
                    "model_name": model_name,
                    "run_id": run_id,
                    "patch_empty": False,
                    "patch_applied": False,
                    "apply_cmd": "",
                    "resolved": False,
                    "timed_out": False,
                    "f2p_passed": 0,
                    "f2p_total": len(test_spec.FAIL_TO_PASS),
                    "p2p_passed": 0,
                    "p2p_total": len(test_spec.PASS_TO_PASS),
                    "elapsed_sec": round(time.perf_counter() - t0, 2),
                    "error": eval_error,
                    "report": report[instance_id],
                }
        else:
            patch_applied = True
            apply_cmd_used = "empty"

        # 2. Write and run official eval script with guaranteed LF line endings
        eval_script_lf = test_spec.eval_script.replace("\r\n", "\n")
        (log_dir / "eval.sh").write_bytes(eval_script_lf.encode("utf-8"))
        _copy_bytes_to_container(container, eval_script_lf.encode("utf-8"), "/eval.sh")

        test_output, timed_out, _runtime = exec_run_with_timeout(
            container, "/bin/bash /eval.sh", timeout
        )
        prefix = f"{APPLY_PATCH_PASS}\n" if normalized_patch.strip() else ""
        full_log = prefix + (test_output or "")
        if timed_out:
            full_log += f"\n\nTimeout error: {timeout} seconds exceeded.\n"
        test_output_path.write_text(full_log, encoding="utf-8", newline="\n")

        # 3. Grade using official swebench 5.0.2 get_eval_report
        #    Note: for an intentionally empty patch test we still pass a non-empty
        #    sentinel to get_eval_report only if we want test counts parsed, OR we
        #    run get_eval_report on the real pred (which marks empty patch resolved=False).
        pred_for_report = pred if normalized_patch.strip() else {**pred, "model_patch": "# empty-check\n"}
        report = get_eval_report(
            test_spec=test_spec,
            prediction=pred_for_report,
            test_log_path=str(test_output_path),
            include_tests_status=True,
        )
        inst_rep = report.get(instance_id, {})
        if not normalized_patch.strip():
            # Empty patch can never count as resolved even if a test were flaky
            inst_rep["patch_exists"] = False
            inst_rep["resolved"] = False
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        ts = inst_rep.get("tests_status") or {}
        f2p = ts.get("FAIL_TO_PASS") or {}
        p2p = ts.get("PASS_TO_PASS") or {}
        f2p_ok = len(f2p.get("success") or [])
        f2p_fail = len(f2p.get("failure") or [])
        p2p_ok = len(p2p.get("success") or [])
        p2p_fail = len(p2p.get("failure") or [])

        return {
            "task_id": instance_id,
            "model_name": model_name,
            "run_id": run_id,
            "patch_empty": not bool(normalized_patch.strip()),
            "patch_applied": patch_applied,
            "apply_cmd": apply_cmd_used,
            "resolved": bool(inst_rep.get("resolved", False)) and not timed_out,
            "timed_out": bool(timed_out),
            "f2p_passed": f2p_ok,
            "f2p_total": f2p_ok + f2p_fail or len(test_spec.FAIL_TO_PASS),
            "p2p_passed": p2p_ok,
            "p2p_total": p2p_ok + p2p_fail or len(test_spec.PASS_TO_PASS),
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "error": f"timeout after {timeout}s" if timed_out else None,
            "report": inst_rep,
        }
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass


# ---- Statistical & Paper Analysis Utilities ----

def _patch_touched_files(patch: str) -> set[str]:
    return set(re.findall(r"^diff --git a/(.+?) b/", patch or "", flags=re.M))


def mcnemar_exact(a_resolved: list[bool], b_resolved: list[bool]) -> dict[str, Any]:
    """Exact two-sided McNemar test for paired binary outcomes (b vs a)."""
    both_pass = sum(1 for a, b in zip(a_resolved, b_resolved) if a and b)
    both_fail = sum(1 for a, b in zip(a_resolved, b_resolved) if not a and not b)
    b_only = sum(1 for a, b in zip(a_resolved, b_resolved) if (not a) and b)
    a_only = sum(1 for a, b in zip(a_resolved, b_resolved) if a and (not b))
    discordant = b_only + a_only
    p_value = 1.0 if discordant == 0 else float(stats.binomtest(b_only, discordant, 0.5).pvalue)
    return {
        "n": len(a_resolved),
        "both_pass": both_pass,
        "both_fail": both_fail,
        "gita_only_pass": b_only,
        "git_only_pass": a_only,
        "discordant": discordant,
        "p_value": round(p_value, 6),
    }


def paired_bootstrap_ci(
    a_vals: list[float],
    b_vals: list[float],
    *,
    n_resamples: int = 10_000,
    seed: int = 20260417,
) -> dict[str, float]:
    """Paired bootstrap 95% CI for mean(b - a)."""
    n = len(a_vals)
    if n == 0:
        return {"delta": 0.0, "ci_low": 0.0, "ci_high": 0.0}
    diffs = [b - a for a, b in zip(a_vals, b_vals)]
    obs = sum(diffs) / n
    rng = random.Random(seed)
    boots = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_resamples))
    lo = boots[int(0.025 * n_resamples)]
    hi = boots[int(0.975 * n_resamples)]
    return {"delta": obs, "ci_low": lo, "ci_high": hi}


def _load_latest_jsonl(path: Path, key_fields: tuple[str, ...]) -> dict[tuple[str, ...], dict[str, Any]]:
    out: dict[tuple[str, ...], dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = tuple(str(rec.get(k, "")) for k in key_fields)
        out[key] = rec
    return out


def _trace_inspected_files(tool_trace: list[dict[str, Any]]) -> set[str]:
    files: set[str] = set()
    for c in tool_trace or []:
        args = c.get("args") or {}
        for k in ("path", "target"):
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                p = v.split("::", 1)[0].strip().lstrip("./")
                if "/" in p or p.endswith(".py"):
                    files.add(p)
    return files


def analyze_results(runs_path: Path = RUNS_PATH, grades_path: Path = GRADES_PATH) -> dict[str, Any]:
    """Compute paper-grade paired pass@1, localization funnel, and efficiency tables."""
    manifest = build_manifest(force=False)
    tasks_by_id = {t["task_id"]: t for t in manifest["tasks"]}

    runs = _load_latest_jsonl(runs_path, ("task_id", "arm"))
    grades = _load_latest_jsonl(grades_path, ("task_id", "arm"))

    paired_ids = [
        t["task_id"]
        for t in manifest["tasks"]
        if (t["task_id"], "git") in grades and (t["task_id"], "git_gita") in grades
    ]

    def _summarize_slice(ids: list[str]) -> dict[str, Any]:
        if not ids:
            return {"n": 0}
        git_res = [bool(grades[(tid, "git")].get("resolved")) for tid in ids]
        gita_res = [bool(grades[(tid, "git_gita")].get("resolved")) for tid in ids]

        def _arm_stats(arm: str) -> dict[str, Any]:
            n = len(ids)
            resolved = sum(1 for tid in ids if grades[(tid, arm)].get("resolved"))
            applied = sum(1 for tid in ids if grades[(tid, arm)].get("patch_applied") and not grades[(tid, arm)].get("patch_empty"))
            non_empty = sum(1 for tid in ids if not grades[(tid, arm)].get("patch_empty"))
            f2p_full = sum(
                1 for tid in ids
                if grades[(tid, arm)].get("f2p_total", 0) > 0
                and grades[(tid, arm)].get("f2p_passed", 0) == grades[(tid, arm)].get("f2p_total", 0)
            )
            file_recalls = []
            exact_file_hits = 0
            read_file_hits = 0
            turns, calls, gita_calls, tool_errs = [], [], [], []
            uncached_in, total_in, cache_read, out_tok, reason_tok, tool_tok = [], [], [], [], [], []
            req_cost, api_sec, tool_sec, gita_sec, wall = [], [], [], [], []
            first_edit_idx = []
            for tid in ids:
                r = runs.get((tid, arm), {})
                gold_src = set(tasks_by_id[tid]["gold_src_files"])
                touched = _patch_touched_files(r.get("model_patch", ""))
                inspected = _trace_inspected_files(r.get("tool_trace") or []) | touched
                if gold_src:
                    rec = len(gold_src & touched) / len(gold_src)
                    file_recalls.append(rec)
                    if gold_src <= touched:
                        exact_file_hits += 1
                    if gold_src <= inspected:
                        read_file_hits += 1
                tel = r.get("telemetry") or {}
                inp = int(tel.get("input_tokens") or 0)
                cr = int(tel.get("cache_read_tokens") or 0)
                turns.append(int(r.get("turns") or 0))
                calls.append(int(r.get("tool_calls_total") or 0))
                gita_calls.append(int(r.get("tool_calls_gita") or 0))
                tool_errs.append(int(r.get("tool_errors") or 0))
                uncached_in.append(max(0, inp - cr))
                total_in.append(inp)
                cache_read.append(cr)
                out_tok.append(int(tel.get("output_tokens") or 0))
                reason_tok.append(int(tel.get("reasoning_tokens") or 0))
                tool_tok.append(int(r.get("tool_output_tokens") or 0))
                req_cost.append(float(tel.get("requests_cost") or 0.0))
                api_sec.append(float(tel.get("total_api_duration_ms") or 0.0) / 1000.0)
                tool_sec.append(float(r.get("tool_total_ms") or 0.0) / 1000.0)
                gita_sec.append(float(r.get("gita_total_ms") or 0.0) / 1000.0)
                wall.append(float(r.get("wall_clock_sec") or 0.0))
                if r.get("first_edit_call_idx") is not None:
                    first_edit_idx.append(int(r["first_edit_call_idx"]))

            return {
                "n": n,
                "resolved": resolved,
                "pass_at_1": round(resolved / n, 4),
                "all_gold_files_inspected": read_file_hits,
                "all_gold_files_touched": exact_file_hits,
                "file_recall_mean": round(sum(file_recalls) / len(file_recalls), 4) if file_recalls else 0.0,
                "non_empty_patch": non_empty,
                "patch_applied": applied,
                "f2p_all_passed": f2p_full,
                "mean_turns": round(sum(turns) / n, 2),
                "mean_tool_calls": round(sum(calls) / n, 2),
                "mean_gita_calls": round(sum(gita_calls) / n, 2),
                "mean_tool_errors": round(sum(tool_errs) / n, 2),
                "mean_first_edit_call_idx": round(sum(first_edit_idx) / len(first_edit_idx), 2) if first_edit_idx else None,
                "mean_uncached_input_tokens": round(sum(uncached_in) / n, 1),
                "mean_total_input_tokens": round(sum(total_in) / n, 1),
                "mean_cache_read_tokens": round(sum(cache_read) / n, 1),
                "mean_output_tokens": round(sum(out_tok) / n, 1),
                "mean_reasoning_tokens": round(sum(reason_tok) / n, 1),
                "mean_tool_output_tokens": round(sum(tool_tok) / n, 1),
                "mean_requests_cost": round(sum(req_cost) / n, 4),
                "mean_api_sec": round(sum(api_sec) / n, 2),
                "mean_tool_sec": round(sum(tool_sec) / n, 2),
                "mean_gita_sec": round(sum(gita_sec) / n, 2),
                "mean_wall_clock_sec": round(sum(wall) / n, 1),
            }

        boot = paired_bootstrap_ci([float(x) for x in git_res], [float(x) for x in gita_res])
        return {
            "n": len(ids),
            "git": _arm_stats("git"),
            "git_gita": _arm_stats("git_gita"),
            "delta_pass_at_1": round(boot["delta"], 4),
            "delta_ci95": [round(boot["ci_low"], 4), round(boot["ci_high"], 4)],
            "mcnemar": mcnemar_exact(git_res, gita_res),
        }

    by_scope: dict[str, list[str]] = defaultdict(list)
    by_diff: dict[str, list[str]] = defaultdict(list)
    by_cohort: dict[str, list[str]] = defaultdict(list)
    for tid in paired_ids:
        t = tasks_by_id[tid]
        by_scope[t["edit_scope"]].append(tid)
        by_diff[t["difficulty"]].append(tid)
        by_cohort[t["cohort"]].append(tid)

    summary = {
        "paired_tasks": len(paired_ids),
        "total_manifest_tasks": manifest["total_tasks"],
        "overall": _summarize_slice(paired_ids),
        "by_edit_scope": {k: _summarize_slice(v) for k, v in sorted(by_scope.items())},
        "by_difficulty": {k: _summarize_slice(v) for k, v in sorted(by_diff.items())},
        "by_cohort": {k: _summarize_slice(v) for k, v in sorted(by_cohort.items())},
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Official SWE-bench Verified grader & paper stats analyzer.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("grade", help="Grade a predictions JSONL file with official SWE-bench Verified containers.")
    g.add_argument("--predictions", required=True, help="Path to predictions JSONL.")
    g.add_argument("--arm", required=True, choices=["git", "git_gita", "gold", "empty"])
    g.add_argument("--run-id", default="manual_grade")
    g.add_argument("--timeout", type=int, default=300)

    a = sub.add_parser("analyze", help="Analyze paired pass@1 results and emit JSON summary.")
    a.add_argument("--out", default=str(PAPER_DATA_ROOT / "analysis_summary.json"))

    args = parser.parse_args()
    if args.cmd == "grade":
        manifest = build_manifest(force=False)
        tasks_by_id = {t["task_id"]: t for t in manifest["tasks"]}
        client = get_docker_client()
        preds = [json.loads(ln) for ln in Path(args.predictions).read_text(encoding="utf-8").splitlines() if ln.strip()]
        for p in preds:
            tid = p["instance_id"]
            res = grade_patch(
                tasks_by_id[tid],
                p.get("model_patch", ""),
                model_name=p.get("model_name_or_path", args.arm),
                run_id=args.run_id,
                client=client,
                timeout=args.timeout,
            )
            res["arm"] = args.arm
            with GRADES_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(res) + "\n")
            print(f"[{args.arm}] {tid}: resolved={res['resolved']} F2P={res['f2p_passed']}/{res['f2p_total']} P2P={res['p2p_passed']}/{res['p2p_total']} ({res['elapsed_sec']}s)")
    elif args.cmd == "analyze":
        summary = analyze_results()
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
