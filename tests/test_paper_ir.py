"""Focused unit tests for the decoupled offline IR evaluation harness (evals/paper_ir)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from evals.paper_ir.ground_truth import (
    IndexedEntity,
    _decode_frontier_rows,
    _extract_note_symbols,
    map_span_to_entity,
)
from evals.paper_ir.metrics import (
    aggregate_scores,
    paired_bootstrap_delta,
    score_query,
)
from evals.paper_ir.retriever import (
    RETRIEVER_REGISTRY,
    BaseRetriever,
    _parse_unified_diff_hunks,
    register_retriever,
)
from evals.paper_ir.types import (
    GroundTruthTarget,
    QueryInstance,
    RetrievalOutput,
    RetrievedItem,
    norm_path,
)


def test_norm_path_handles_windows_and_leading_dot() -> None:
    assert norm_path(r".\src\Foo\Bar.py") == "src/Foo/Bar.py"
    assert norm_path("a/b/c.go") == "a/b/c.go"
    assert norm_path("./pkg//util.rs") == "pkg/util.rs"


def test_retrieved_item_matching_entity_and_span_rules() -> None:
    target = GroundTruthTarget(
        target_id="t1",
        file_path="src/auth.py",
        entity_name="AuthService::verify_token",
        eid="eid_123",
        start_line=20,
        end_line=45,
    )
    # Exact EID match
    assert RetrievedItem(file_path="src/auth.py", eid="eid_123").matches(target)
    # Qualified name match
    assert RetrievedItem(file_path="src/auth.py", entity_name="AuthService::verify_token").matches(target)
    # Overlapping hunk line span (unparsed diff hunk)
    assert RetrievedItem(file_path="src/auth.py", start_line=30, end_line=35).matches(target)
    # Disjoint line span in same file must NOT match entity-level target
    assert not RetrievedItem(file_path="src/auth.py", start_line=1, end_line=10).matches(target)
    # Different file must NOT match
    assert not RetrievedItem(file_path="src/other.py", start_line=20, end_line=45).matches(target)
    # File-only target (e.g. lofo_impact) matches any item in that file
    file_target = GroundTruthTarget(target_id="t2", file_path="src/auth.py")
    assert RetrievedItem(file_path="src/auth.py", start_line=1, end_line=10).matches(file_target)


def test_decode_frontier_rows_unwraps_schema_v4_tagged_tuple() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE r (path_bytes BLOB, kind TEXT, names_json TEXT, "
        "terminal_name TEXT, start_line INT, end_line INT, eid TEXT)"
    )
    conn.execute(
        "INSERT INTO r VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            b"src/service.py",
            "method",
            json.dumps(["tuple", ["OrderService", "place_order"]]),
            "place_order",
            10,
            40,
            "eid-order-1",
        ),
    )
    rows = conn.execute("SELECT * FROM r").fetchall()
    ents = _decode_frontier_rows(rows)
    assert len(ents) == 1
    assert ents[0].path == "src/service.py"
    assert ents[0].qualified_name == "OrderService::place_order"
    assert ents[0].terminal_name == "place_order"
    assert ents[0].eid == "eid-order-1"


def test_map_span_to_entity_picks_innermost_non_container() -> None:
    ents = [
        IndexedEntity("a.py", "e1", "class", "Svc", "Svc", 1, 100),
        IndexedEntity("a.py", "e2", "method", "Svc::run", "run", 20, 50),
        IndexedEntity("a.py", "e3", "function", "Svc::run::helper", "helper", 25, 35),
    ]
    hit = map_span_to_entity(ents, 28, 30)
    assert hit is not None
    assert hit.qualified_name == "Svc::run::helper"


def test_extract_note_symbols_filters_noise_and_splits_qualified_names() -> None:
    note = "Ensure `self.validate_payload` and `OrderRepo::commit_order` handle `None` and `true` safely."
    syms = _extract_note_symbols(note)
    assert "validate_payload" in syms
    assert "OrderRepo::commit_order" in syms
    assert "commit_order" in syms
    assert "None" not in syms
    assert "true" not in syms


def test_score_query_token_budget_packing_and_evidence_density() -> None:
    q = QueryInstance(
        query_id="defect_triage::demo",
        task="defect_triage",
        pr_task_id="demo",
        owner="o",
        repo="r",
        language="Python",
        base_sha="a" * 40,
        head_sha="b" * 40,
        eval_sha="b" * 40,
        change_line_count=120,
        max_context_level="Repo Level",
        seed_files=["a.py", "b.py"],
        targets=[
            GroundTruthTarget("t1", "a.py", "foo", "e1", 10, 20),
            GroundTruthTarget("t2", "b.py", "bar", "e2", 5, 15),
        ],
    )
    out = RetrievalOutput(
        retriever="test_ret",
        query_id=q.query_id,
        task=q.task,
        items=[
            # Rank 1: noise item (600 tokens)
            RetrievedItem(file_path="noise.py", start_line=1, end_line=50, score=3.0, tokens=600),
            # Rank 2: matches t1 (300 tokens -> total 900 <= 1000 budget)
            RetrievedItem(file_path="a.py", entity_name="foo", eid="e1", start_line=10, end_line=20, score=2.0, tokens=300),
            # Rank 3: matches t2 (500 tokens -> total 1400 > 1000, fits in 2000)
            RetrievedItem(file_path="b.py", entity_name="bar", eid="e2", start_line=5, end_line=15, score=1.0, tokens=500),
        ],
        latency_ms=12.5,
        total_tokens=1400,
    )
    sc = score_query(q, out, budgets=(1000, 2000))
    assert sc.mrr == pytest.approx(0.5)
    assert sc.recall_at_k[1] == pytest.approx(0.0)
    assert sc.recall_at_k[5] == pytest.approx(1.0)
    assert sc.recall_at_budget[1000] == pytest.approx(0.5)
    assert sc.recall_at_budget[2000] == pytest.approx(1.0)
    assert sc.evidence_density_at_budget[1000] == pytest.approx(300.0 / 900.0)
    assert sc.evidence_density_at_budget[2000] == pytest.approx(800.0 / 1400.0)


def test_paired_bootstrap_delta_detects_clear_improvement() -> None:
    cand = [0.8, 0.9, 0.7, 0.85, 0.95, 0.75, 0.88, 0.92]
    base = [0.2, 0.3, 0.25, 0.15, 0.35, 0.2, 0.3, 0.25]
    res = paired_bootstrap_delta(cand, base, n_resamples=500, seed=7)
    assert res["delta"] > 0.5
    assert res["ci_low"] > 0.4
    assert res["p_value"] < 0.01


def test_parse_unified_diff_hunks_extracts_exact_spans() -> None:
    diff = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -10,3 +12,5 @@ def run():\n"
        " line1\n"
        "+added1\n"
        "+added2\n"
        " line2\n"
    )
    items = _parse_unified_diff_hunks(diff)
    assert len(items) == 1
    assert items[0].file_path == "src/app.py"
    assert items[0].start_line == 12
    assert items[0].end_line == 16
    assert items[0].tokens > 0


def test_register_retriever_is_pluggable() -> None:
    assert "git_raw" in RETRIEVER_REGISTRY
    assert "gita" in RETRIEVER_REGISTRY

    class _Dummy(BaseRetriever):
        name = "_dummy_test_retriever"

        def retrieve(self, query: QueryInstance, repo_dir: Path, *, max_budget: int = 6000) -> RetrievalOutput:
            return RetrievalOutput(self.name, query.query_id, query.task, [])

    try:
        register_retriever(_Dummy)
        assert RETRIEVER_REGISTRY["_dummy_test_retriever"] is _Dummy
    finally:
        RETRIEVER_REGISTRY.pop("_dummy_test_retriever", None)
