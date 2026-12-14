"""Core data types for the decoupled offline IR evaluation harness."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

TaskName = Literal["defect_triage", "supporting_context", "lofo_impact"]

DEFAULT_KS: tuple[int, ...] = (1, 3, 5, 10, 20)
DEFAULT_BUDGETS: tuple[int, ...] = (1000, 2000, 4000, 6000)


def norm_path(path: str) -> str:
    """Normalize repository-relative paths to clean POSIX form."""
    cleaned = (path or "").replace("\\", "/").strip()
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


@dataclass(frozen=True)
class GroundTruthTarget:
    """One ground-truth retrieval unit (file + optional AST entity & line span).

    Matching semantics:
    - File-level match: normalized ``file_path`` equals retrieved item's ``file_path``.
    - Entity/span-level match: normalized ``file_path`` matches AND either
      (a) both share the same non-empty ``entity_name`` or ``eid``, OR
      (b) their 1-based line ranges ``[start_line, end_line]`` overlap.
      If a target has ``start_line is None`` (file-only target, e.g. ``lofo_impact``),
      file-level match counts as a full match.
    """

    target_id: str
    file_path: str
    entity_name: str | None = None
    eid: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    relevance: float = 1.0
    context_level: str = "Diff Level"
    category: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QueryInstance:
    """One self-contained offline IR evaluation query."""

    query_id: str
    task: TaskName
    pr_task_id: str
    owner: str
    repo: str
    language: str
    base_sha: str
    head_sha: str
    eval_sha: str  # Revision the retriever should inspect (head_sha or base_sha)
    change_line_count: int
    max_context_level: str
    seed_files: list[str]  # Files visible to the retriever as the query seed
    excluded_files: list[str] = field(default_factory=list)  # Files excluded from candidates
    held_out_file: str | None = None  # Populated for lofo_impact
    targets: list[GroundTruthTarget] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def size_bucket(self) -> str:
        loc = self.change_line_count
        if loc < 100:
            return "small (<100 LOC)"
        if loc < 300:
            return "medium (100-299 LOC)"
        if loc < 800:
            return "large (300-799 LOC)"
        return "xlarge (800+ LOC)"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["targets"] = [t.to_dict() for t in self.targets]
        return d


@dataclass(frozen=True)
class RetrievedItem:
    """One ranked retrieval unit returned by a Retriever."""

    file_path: str
    entity_name: str | None = None
    eid: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    score: float = 0.0
    tokens: int = 0
    text: str = ""
    source: str = ""

    def matches(self, target: GroundTruthTarget, *, level: Literal["entity", "file"] = "entity") -> bool:
        if norm_path(self.file_path) != norm_path(target.file_path):
            return False
        if level == "file":
            return True
        # File-only ground-truth target (e.g., lofo_impact) matches on file path.
        if target.start_line is None and not target.entity_name and not target.eid:
            return True
        if self.eid and target.eid and self.eid == target.eid:
            return True
        if self.entity_name and target.entity_name:
            if self.entity_name == target.entity_name:
                return True
            # Match terminal symbol names when one side is qualified (e.g. Class::method vs method).
            if self.entity_name.split("::")[-1] == target.entity_name.split("::")[-1]:
                if (
                    self.start_line is None
                    or target.start_line is None
                    or _lines_overlap(self.start_line, self.end_line, target.start_line, target.end_line)
                ):
                    return True
        if (
            self.start_line is not None
            and target.start_line is not None
            and _lines_overlap(self.start_line, self.end_line, target.start_line, target.end_line)
        ):
            return True
        return False


def _lines_overlap(a_start: int, a_end: int | None, b_start: int, b_end: int | None) -> bool:
    ae = a_end if a_end is not None and a_end >= a_start else a_start
    be = b_end if b_end is not None and b_end >= b_start else b_start
    return a_start <= be and ae >= b_start


@dataclass
class RetrievalOutput:
    """Output returned by a Retriever for one QueryInstance."""

    retriever: str
    query_id: str
    task: TaskName
    items: list[RetrievedItem]
    latency_ms: float
    total_tokens: int = 0
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
