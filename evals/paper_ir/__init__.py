"""Decoupled offline Information Retrieval (IR) evaluation harness for Gita.

Evaluates coding-agent repository retrievers independently of downstream LLM
variance across three non-circular ground-truth tasks built on AACR-Bench v2:

1. ``defect_triage``: Budgeted prioritization of changed PR entities/files to
   recover true defect-bearing AST spans under strict token budgets.
2. ``supporting_context``: Recovery of unchanged outside-diff repository
   entities explicitly referenced in Repo-Level / File-Level defect notes.
3. ``lofo_impact``: Leave-One-File-Out co-impact retrieval on multi-file PRs
   strictly at ``base_sha`` (zero PR leakage).
"""

from .types import (
    DEFAULT_BUDGETS,
    DEFAULT_KS,
    GroundTruthTarget,
    QueryInstance,
    RetrievalOutput,
    RetrievedItem,
    TaskName,
)

__all__ = [
    "DEFAULT_BUDGETS",
    "DEFAULT_KS",
    "GroundTruthTarget",
    "QueryInstance",
    "RetrievalOutput",
    "RetrievedItem",
    "TaskName",
]
