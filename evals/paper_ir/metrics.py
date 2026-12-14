"""Exact IR evaluation metrics, token-budgeted scoring, and paired bootstrap CIs.

Implements:
- ``Recall@K`` (fraction of ground-truth targets covered in top-K ranked items)
- ``MRR`` (Mean Reciprocal Rank of the first relevant item)
- ``nDCG@K`` (Normalized Discounted Cumulative Gain with deduplicated target hits)
- ``Recall@Budget(B)`` (target recall strictly within token budget ``B``)
- ``Precision@Budget(B)`` (fraction of items within budget ``B`` matching >=1 target)
- ``EvidenceDensity(B)`` (relevant item tokens / total tokens emitted within budget ``B``)
- Paired bootstrap 95% confidence intervals and stratified breakdowns by
  context level, language, and PR size bucket.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Literal, Sequence

import numpy as np

from .types import (
    DEFAULT_BUDGETS,
    DEFAULT_KS,
    GroundTruthTarget,
    QueryInstance,
    RetrievalOutput,
    RetrievedItem,
)


@dataclass
class QueryScore:
    """Per-query IR scores at rank cutoffs and token budgets."""

    query_id: str
    pr_task_id: str
    task: str
    retriever: str
    language: str
    max_context_level: str
    size_bucket: str
    num_targets: int
    num_retrieved: int
    latency_ms: float
    mrr: float
    recall_at_k: dict[int, float] = field(default_factory=dict)
    ndcg_at_k: dict[int, float] = field(default_factory=dict)
    recall_at_budget: dict[int, float] = field(default_factory=dict)
    precision_at_budget: dict[int, float] = field(default_factory=dict)
    evidence_density_at_budget: dict[int, float] = field(default_factory=dict)
    tokens_used_at_budget: dict[int, int] = field(default_factory=dict)
    file_mrr: float = 0.0
    file_recall_at_k: dict[int, float] = field(default_factory=dict)
    file_recall_at_budget: dict[int, float] = field(default_factory=dict)


def _select_within_budget(items: Sequence[RetrievedItem], budget: int) -> list[RetrievedItem]:
    """Prefix-select items whose cumulative tokens do not exceed ``budget``.

    Every item must carry an exact token count (``>= 1``). If the very first
    item alone exceeds ``budget``, we still allow a clipped view of it only when
    ``budget > 0``? No: strict token budgeting drops items that exceed remaining
    budget unless the item fits, OR clips text when packing. Here, to keep
    prefix evaluation strictly comparable across retrievers, we include items
    while ``used + tok <= budget``; if ``used == 0`` and the first item is
    larger than ``budget``, we account for a budget-clipped partial hit only
    if the retriever packed it to fit. Therefore retrievers should pack items
    <= budget; any item with ``tokens > budget`` cannot fit cleanly into ``budget``.
    """
    selected: list[RetrievedItem] = []
    used = 0
    for item in items:
        tok = max(1, int(item.tokens))
        if used + tok > budget:
            continue
        selected.append(item)
        used += tok
        if used >= budget:
            break
    return selected


def _dcg(gains: Sequence[float]) -> float:
    return sum(g / math.log2(rank + 1) for rank, g in enumerate(gains, start=1) if g > 0.0)


def _score_rank_list(
    items: Sequence[RetrievedItem],
    targets: Sequence[GroundTruthTarget],
    *,
    ks: Sequence[int],
    level: Literal["entity", "file"],
) -> tuple[float, dict[int, float], dict[int, float]]:
    """Compute MRR, Recall@K, and nDCG@K with unique target attribution."""
    if not targets:
        return 0.0, {k: 0.0 for k in ks}, {k: 0.0 for k in ks}

    # For file-level scoring, deduplicate targets by normalized file path so a
    # file with 3 comments counts once at file granularity.
    if level == "file":
        seen_paths: dict[str, GroundTruthTarget] = {}
        for t in targets:
            key = t.file_path.replace("\\", "/").lstrip("/")
            if key not in seen_paths or t.relevance > seen_paths[key].relevance:
                seen_paths[key] = t
        eval_targets = list(seen_paths.values())
    else:
        eval_targets = list(targets)

    # First-hit gain per rank (prevents gaming nDCG by repeating the same target).
    matched_target_indices: set[int] = set()
    first_relevant_rank: int | None = None
    per_rank_gains: list[float] = []
    hits_by_rank: list[set[int]] = []

    for rank_idx, item in enumerate(items, start=1):
        newly_hit_gain = 0.0
        any_match = False
        for t_idx, target in enumerate(eval_targets):
            if item.matches(target, level=level):
                any_match = True
                if t_idx not in matched_target_indices:
                    matched_target_indices.add(t_idx)
                    newly_hit_gain += target.relevance
        if any_match and first_relevant_rank is None:
            first_relevant_rank = rank_idx
        per_rank_gains.append(newly_hit_gain)
        hits_by_rank.append(set(matched_target_indices))

    mrr = 1.0 / first_relevant_rank if first_relevant_rank is not None else 0.0

    ideal_gains = sorted((t.relevance for t in eval_targets), reverse=True)
    recall_k: dict[int, float] = {}
    ndcg_k: dict[int, float] = {}
    n_targets = len(eval_targets)

    for k in ks:
        if k <= 0:
            recall_k[k] = 0.0
            ndcg_k[k] = 0.0
            continue
        if hits_by_rank:
            hit_set = hits_by_rank[min(k, len(hits_by_rank)) - 1]
            recall_k[k] = len(hit_set) / n_targets
        else:
            recall_k[k] = 0.0

        idcg = _dcg(ideal_gains[:k])
        dcg = _dcg(per_rank_gains[:k])
        ndcg_k[k] = (dcg / idcg) if idcg > 0.0 else 0.0

    return mrr, recall_k, ndcg_k


def _score_budget_slice(
    items: Sequence[RetrievedItem],
    targets: Sequence[GroundTruthTarget],
    *,
    budget: int,
    level: Literal["entity", "file"],
) -> tuple[float, float, float, int]:
    """Compute Recall@B, Precision@B, EvidenceDensity@B, and tokens_used."""
    selected = _select_within_budget(items, budget)
    tokens_used = sum(max(1, int(it.tokens)) for it in selected)
    if not targets or not selected:
        return 0.0, 0.0, 0.0, tokens_used

    if level == "file":
        seen_paths: dict[str, GroundTruthTarget] = {}
        for t in targets:
            key = t.file_path.replace("\\", "/").lstrip("/")
            if key not in seen_paths:
                seen_paths[key] = t
        eval_targets = list(seen_paths.values())
    else:
        eval_targets = list(targets)

    covered_targets: set[int] = set()
    relevant_items = 0
    relevant_tokens = 0

    for item in selected:
        item_hits = False
        for t_idx, target in enumerate(eval_targets):
            if item.matches(target, level=level):
                covered_targets.add(t_idx)
                item_hits = True
        if item_hits:
            relevant_items += 1
            relevant_tokens += max(1, int(item.tokens))

    recall_b = len(covered_targets) / len(eval_targets)
    precision_b = relevant_items / len(selected)
    density_b = (relevant_tokens / tokens_used) if tokens_used > 0 else 0.0
    return recall_b, precision_b, density_b, tokens_used


def score_query(
    query: QueryInstance,
    output: RetrievalOutput,
    *,
    ks: Sequence[int] = DEFAULT_KS,
    budgets: Sequence[int] = DEFAULT_BUDGETS,
) -> QueryScore:
    """Compute all rank-cutoff and token-budget metrics for one query."""
    mrr, recall_k, ndcg_k = _score_rank_list(output.items, query.targets, ks=ks, level="entity")
    file_mrr, file_recall_k, _ = _score_rank_list(output.items, query.targets, ks=ks, level="file")

    recall_b: dict[int, float] = {}
    precision_b: dict[int, float] = {}
    density_b: dict[int, float] = {}
    tokens_b: dict[int, int] = {}
    file_recall_b: dict[int, float] = {}

    for b in budgets:
        rb, pb, db, tb = _score_budget_slice(output.items, query.targets, budget=b, level="entity")
        frb, _, _, _ = _score_budget_slice(output.items, query.targets, budget=b, level="file")
        recall_b[b] = rb
        precision_b[b] = pb
        density_b[b] = db
        tokens_b[b] = tb
        file_recall_b[b] = frb

    return QueryScore(
        query_id=query.query_id,
        pr_task_id=query.pr_task_id,
        task=query.task,
        retriever=output.retriever,
        language=query.language,
        max_context_level=query.max_context_level,
        size_bucket=query.size_bucket,
        num_targets=len(query.targets),
        num_retrieved=len(output.items),
        latency_ms=output.latency_ms,
        mrr=mrr,
        recall_at_k=recall_k,
        ndcg_at_k=ndcg_k,
        recall_at_budget=recall_b,
        precision_at_budget=precision_b,
        evidence_density_at_budget=density_b,
        tokens_used_at_budget=tokens_b,
        file_mrr=file_mrr,
        file_recall_at_k=file_recall_k,
        file_recall_at_budget=file_recall_b,
    )


def bootstrap_ci(
    values: Sequence[float],
    *,
    n_resamples: int = 2000,
    alpha: float = 0.05,
    seed: int = 202604,
) -> tuple[float, float, float]:
    """Return ``(mean, ci_low, ci_high)`` via percentile bootstrap."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == 0:
        return 0.0, 0.0, 0.0
    mean = float(arr.mean())
    if arr.size == 1:
        return mean, mean, mean
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(n_resamples, arr.size))
    means = arr[idx].mean(axis=1)
    lo = float(np.quantile(means, alpha / 2.0))
    hi = float(np.quantile(means, 1.0 - alpha / 2.0))
    return mean, lo, hi


def paired_bootstrap_delta(
    values_a: Sequence[float],
    values_b: Sequence[float],
    *,
    n_resamples: int = 2000,
    alpha: float = 0.05,
    seed: int = 202604,
) -> dict[str, float]:
    """Paired bootstrap test for ``mean(A - B)`` with 95% CI and two-sided p-value."""
    a = np.asarray(values_a, dtype=np.float64)
    b = np.asarray(values_b, dtype=np.float64)
    if a.size == 0 or a.size != b.size:
        return {"delta": 0.0, "ci_low": 0.0, "ci_high": 0.0, "p_value": 1.0}
    diff = a - b
    delta = float(diff.mean())
    if diff.size == 1:
        return {"delta": delta, "ci_low": delta, "ci_high": delta, "p_value": 1.0}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, diff.size, size=(n_resamples, diff.size))
    boot = diff[idx].mean(axis=1)
    lo = float(np.quantile(boot, alpha / 2.0))
    hi = float(np.quantile(boot, 1.0 - alpha / 2.0))
    # Two-sided sign-flip / bootstrap null p-value.
    p_pos = float(np.mean(boot <= 0.0))
    p_neg = float(np.mean(boot >= 0.0))
    p_val = min(1.0, 2.0 * min(p_pos, p_neg))
    return {"delta": delta, "ci_low": lo, "ci_high": hi, "p_value": p_val}


def aggregate_scores(
    scores: Sequence[QueryScore],
    *,
    ks: Sequence[int] = DEFAULT_KS,
    budgets: Sequence[int] = DEFAULT_BUDGETS,
    n_resamples: int = 1000,
) -> dict[str, Any]:
    """Aggregate a collection of per-query scores with means, CIs, and latency quantiles."""
    n = len(scores)
    if n == 0:
        return {"n_queries": 0}

    lat = np.asarray([s.latency_ms for s in scores], dtype=np.float64)
    mrr_m, mrr_lo, mrr_hi = bootstrap_ci([s.mrr for s in scores], n_resamples=n_resamples)
    fmrr_m, fmrr_lo, fmrr_hi = bootstrap_ci([s.file_mrr for s in scores], n_resamples=n_resamples)

    out: dict[str, Any] = {
        "n_queries": n,
        "n_prs": len({s.pr_task_id for s in scores}),
        "mrr": {"mean": round(mrr_m, 4), "ci_low": round(mrr_lo, 4), "ci_high": round(mrr_hi, 4)},
        "file_mrr": {"mean": round(fmrr_m, 4), "ci_low": round(fmrr_lo, 4), "ci_high": round(fmrr_hi, 4)},
        "recall_at_k": {},
        "ndcg_at_k": {},
        "file_recall_at_k": {},
        "recall_at_budget": {},
        "precision_at_budget": {},
        "evidence_density_at_budget": {},
        "file_recall_at_budget": {},
        "avg_tokens_at_budget": {},
        "latency_ms": {
            "p50": round(float(np.percentile(lat, 50)), 2),
            "p95": round(float(np.percentile(lat, 95)), 2),
            "p99": round(float(np.percentile(lat, 99)), 2),
            "mean": round(float(lat.mean()), 2),
        },
    }

    for k in ks:
        rm, rlo, rhi = bootstrap_ci([s.recall_at_k.get(k, 0.0) for s in scores], n_resamples=n_resamples)
        nm, nlo, nhi = bootstrap_ci([s.ndcg_at_k.get(k, 0.0) for s in scores], n_resamples=n_resamples)
        frm, frlo, frhi = bootstrap_ci([s.file_recall_at_k.get(k, 0.0) for s in scores], n_resamples=n_resamples)
        out["recall_at_k"][str(k)] = {"mean": round(rm, 4), "ci_low": round(rlo, 4), "ci_high": round(rhi, 4)}
        out["ndcg_at_k"][str(k)] = {"mean": round(nm, 4), "ci_low": round(nlo, 4), "ci_high": round(nhi, 4)}
        out["file_recall_at_k"][str(k)] = {"mean": round(frm, 4), "ci_low": round(frlo, 4), "ci_high": round(frhi, 4)}

    for b in budgets:
        rbm, rblo, rbhi = bootstrap_ci([s.recall_at_budget.get(b, 0.0) for s in scores], n_resamples=n_resamples)
        pbm, pblo, pbhi = bootstrap_ci([s.precision_at_budget.get(b, 0.0) for s in scores], n_resamples=n_resamples)
        dbm, dblo, dbhi = bootstrap_ci([s.evidence_density_at_budget.get(b, 0.0) for s in scores], n_resamples=n_resamples)
        frbm, frblo, frbhi = bootstrap_ci([s.file_recall_at_budget.get(b, 0.0) for s in scores], n_resamples=n_resamples)
        out["recall_at_budget"][str(b)] = {"mean": round(rbm, 4), "ci_low": round(rblo, 4), "ci_high": round(rbhi, 4)}
        out["precision_at_budget"][str(b)] = {"mean": round(pbm, 4), "ci_low": round(pblo, 4), "ci_high": round(pbhi, 4)}
        out["evidence_density_at_budget"][str(b)] = {"mean": round(dbm, 4), "ci_low": round(dblo, 4), "ci_high": round(dbhi, 4)}
        out["file_recall_at_budget"][str(b)] = {"mean": round(frbm, 4), "ci_low": round(frblo, 4), "ci_high": round(frbhi, 4)}
        out["avg_tokens_at_budget"][str(b)] = round(float(np.mean([s.tokens_used_at_budget.get(b, 0) for s in scores])), 1)

    return out


def stratify_scores(
    scores: Sequence[QueryScore],
    *,
    ks: Sequence[int] = DEFAULT_KS,
    budgets: Sequence[int] = DEFAULT_BUDGETS,
    n_resamples: int = 500,
) -> dict[str, dict[str, Any]]:
    """Produce stratified breakdowns by context level, language, and PR size."""
    strata: dict[str, dict[str, list[QueryScore]]] = {
        "by_context_level": defaultdict(list),
        "by_language": defaultdict(list),
        "by_size_bucket": defaultdict(list),
    }
    for s in scores:
        strata["by_context_level"][s.max_context_level].append(s)
        strata["by_language"][s.language].append(s)
        strata["by_size_bucket"][s.size_bucket].append(s)

    return {
        dim: {
            bucket: aggregate_scores(bucket_scores, ks=ks, budgets=budgets, n_resamples=n_resamples)
            for bucket, bucket_scores in sorted(buckets.items())
        }
        for dim, buckets in strata.items()
    }
