"""Cross-language temporal co-change and blast-radius analysis over indexed events.

Mines committed entity co-change pairs directly from a pinned generation's
immutable event ledger (zero LLM, zero embeddings, zero compiler/LSP required).

EPISTEMIC CONTRACT
------------------
Every output is explicitly labeled ``kind: "historical_co_change"``. Co-change
evidence shows which entities *historically changed together* in committed
history — it is never presented as a static call graph, type-checked dependency
proof, or guarantee of breakage.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from ..context.rank import is_test_path
from ..vcs.git import CommittedRepo, GitOid, Repo
from . import overlay
from .query import IndexSession, QueryError
from .store import _load

DEFAULT_MAX_COMMIT_ENTITIES = 50
DEFAULT_RELATED_LIMIT = 20
DEFAULT_IMPACT_LIMIT = 20
DEFAULT_IMPACT_MIN_CO_CHANGES = 2
DEFAULT_IMPACT_MIN_CONFIDENCE = 0.3
RECENCY_HALF_LIFE_COMMITS = 50.0
_MAX_COMMIT_SHAS_PER_PAIR = 10
_SQL_CHUNK = 400

_EXTRA_TEST_PATH = re.compile(
    r"(^|/)(?:[^/]+\.(?:unit|integration|functional)?tests?)(/|$)|"
    r"(^|/)[^/]+(?:Tests?|Spec)\.(?:cs|java|kt|scala|swift|php)$",
    re.IGNORECASE,
)

_CONFIG_SUFFIXES = frozenset({
    ".json", ".jsonc", ".yaml", ".yml", ".toml", ".bicep", ".ini", ".cfg",
    ".conf", ".xml", ".props", ".targets", ".csproj", ".fsproj", ".vbproj",
    ".sln", ".env", ".tf", ".tfvars", ".hcl", ".dockerfile", ".mk",
})

_DOC_SUFFIXES = frozenset({".md", ".markdown", ".rst", ".txt", ".adoc"})


def classify_category(path: str, kind: str = "") -> str:
    """Classify an entity path into ``test``, ``config``, ``doc``, or ``code``."""
    norm = path.replace("\\", "/")
    if is_test_path(norm) or _EXTRA_TEST_PATH.search(norm):
        return "test"
    suffix = Path(norm).suffix.lower()
    base = Path(norm).name.lower()
    if suffix in _CONFIG_SUFFIXES or base in {"dockerfile", "makefile", "cmakelists.txt"}:
        return "config"
    if suffix in _DOC_SUFFIXES or kind == "section":
        return "doc"
    return "code"


def _format_locator(path: str, names: tuple[str, ...] | list[str]) -> str:
    return f"{path}::{'::'.join(names)}" if names else path


def _decode_path(raw: bytes | None) -> str:
    if raw is None:
        return ""
    return raw.decode("utf-8", errors="replace")


def _is_nested_pair(
    path_a: str, names_a: tuple[str, ...],
    path_b: str, names_b: tuple[str, ...],
) -> bool:
    """True when two entities in the same file have a direct ancestor/descendant span."""
    if not path_a or path_a != path_b or not names_a or not names_b:
        return False
    if len(names_a) == len(names_b):
        return False
    shorter, longer = (names_a, names_b) if len(names_a) < len(names_b) else (names_b, names_a)
    return longer[:len(shorter)] == shorter


def _recency_weight(at_seq: int, commit_seq: int) -> float:
    age = max(0, at_seq - commit_seq)
    return 0.5 ** (age / RECENCY_HALF_LIFE_COMMITS)


def _is_ephemeral_name(names: tuple[str, ...]) -> bool:
    """Return True for anonymous/callback closure entities unsuitable as coupling targets."""
    return any(n == "<anonymous>" or n.endswith("(fn)") for n in names)


def _validate_thresholds(
    *,
    limit: int,
    min_co_changes: int,
    min_confidence: float,
    max_commit_entities: int,
) -> None:
    IndexSession._limit(limit)
    if type(min_co_changes) is not int or min_co_changes < 1:
        raise QueryError("invalid_options", "min_co_changes must be an integer >= 1")
    if isinstance(min_confidence, bool) or not isinstance(min_confidence, (int, float)):
        raise QueryError("invalid_options", "min_confidence must be a number in [0.0, 1.0]")
    if not (0.0 <= float(min_confidence) <= 1.0):
        raise QueryError("invalid_options", "min_confidence must be between 0.0 and 1.0")
    if type(max_commit_entities) is not int or max_commit_entities < 2:
        raise QueryError("invalid_options", "max_commit_entities must be an integer >= 2")


def _chunks(items: list[Any], size: int = _SQL_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


@dataclass(slots=True)
class _EntityMeta:
    eid: str
    path: str
    names: tuple[str, ...]
    kind: str
    language: str
    live: bool
    span: dict[str, int] | None = None

    @property
    def locator(self) -> str:
        return _format_locator(self.path, self.names)

    @property
    def category(self) -> str:
        return classify_category(self.path, self.kind)


def _commits_analyzed(session: IndexSession, up_to_seq: int) -> int:
    row = session._one(
        "SELECT COUNT(*) FROM effective_membership "
        "WHERE generation_id = ? AND sequence > 0 AND sequence <= ?",
        (session.generation, up_to_seq),
    )
    return int(row[0]) if row is not None else 0


def _sequence_commits(session: IndexSession, sequences: set[int]) -> dict[int, str]:
    """Map generation sequence numbers to full commit hex digests."""
    if not sequences:
        return {}
    out: dict[int, str] = {}
    conn = session._store.connection
    for batch in _chunks(sorted(sequences)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"SELECT sequence, commit_digest FROM effective_membership "
            f"WHERE generation_id = ? AND sequence IN ({ph})",
            (session.generation, *batch),
        )
        try:
            for row in cursor.fetchall():
                out[int(row["sequence"])] = bytes(row["commit_digest"]).hex()
        finally:
            cursor.close()
    return out


def _target_sequences(
    session: IndexSession, target_eids: set[str], up_to_seq: int,
) -> dict[str, set[int]]:
    """Find every non-anchor commit sequence <= up_to_seq touching each target EID."""
    if not target_eids or up_to_seq <= 0:
        return {}
    out: dict[str, set[int]] = defaultdict(set)
    conn = session._store.connection
    for batch in _chunks(sorted(target_eids)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"""
            SELECT DISTINCT e.eid, ge.sequence
            FROM event e
            CROSS JOIN generation_event ge ON ge.event_id = e.id
            CROSS JOIN generation_ancestor ga ON ga.ancestor_id = ge.generation_id
            WHERE ga.generation_id = ?
              AND e.eid IN ({ph})
              AND ge.sequence > 0
              AND ge.sequence <= ?
              AND e.material = 1
            """,
            (session.generation, *batch, up_to_seq),
        )
        try:
            for row in cursor.fetchall():
                out[row["eid"]].add(int(row["sequence"]))
        finally:
            cursor.close()
    return out


def _load_commit_touches(
    session: IndexSession, sequences: set[int],
) -> tuple[dict[int, set[str]], dict[str, _EntityMeta]]:
    """Load non-synthetic touched EIDs and fallback metadata for candidate sequences."""
    by_seq: dict[int, set[str]] = defaultdict(set)
    fallback_meta: dict[str, tuple[int, _EntityMeta]] = {}
    if not sequences:
        return by_seq, {}
    conn = session._store.connection
    for batch in _chunks(sorted(sequences)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"""
            SELECT ge.sequence, e.eid,
                   COALESCE(o_dst.path, o_src.path) AS path,
                   COALESCE(d_dst.names_json, d_src.names_json) AS names_json,
                   COALESCE(d_dst.kind, d_src.kind) AS kind,
                   COALESCE(d_dst.synthetic_root, d_src.synthetic_root) AS synth,
                   COALESCE(pr_dst.language, pr_src.language, '') AS language
            FROM generation_ancestor ga
            JOIN generation_event ge ON ge.generation_id = ga.ancestor_id
            JOIN event e ON e.id = ge.event_id
            LEFT JOIN occurrence o_dst ON o_dst.id = e.destination
            LEFT JOIN definition d_dst ON d_dst.id = o_dst.definition_id
            LEFT JOIN parse_result pr_dst ON pr_dst.id = d_dst.parse_id
            LEFT JOIN occurrence o_src ON o_src.id = e.source
            LEFT JOIN definition d_src ON d_src.id = o_src.definition_id
            LEFT JOIN parse_result pr_src ON pr_src.id = d_src.parse_id
            WHERE ga.generation_id = ?
              AND ge.sequence IN ({ph})
              AND e.material = 1
            """,
            (session.generation, *batch),
        )
        try:
            for row in cursor.fetchall():
                if row["synth"]:
                    continue
                names = tuple(_load(row["names_json"])) if row["names_json"] else ()
                if _is_ephemeral_name(names):
                    continue
                seq = int(row["sequence"])
                eid = row["eid"]
                by_seq[seq].add(eid)
                prev = fallback_meta.get(eid)
                if prev is None or seq >= prev[0]:
                    fallback_meta[eid] = (
                        seq,
                        _EntityMeta(
                            eid=eid,
                            path=_decode_path(row["path"]),
                            names=names,
                            kind=row["kind"] or "",
                            language=row["language"] or "",
                            live=False,
                        ),
                    )
        finally:
            cursor.close()
    return by_seq, {eid: meta for eid, (_, meta) in fallback_meta.items()}


def _resolve_live_metadata(
    session: IndexSession,
    eids: set[str],
    live_seq: int,
    fallback: dict[str, _EntityMeta],
    removed_eids: set[str] | None = None,
) -> dict[str, _EntityMeta]:
    """Resolve current locator, language, span, and liveness at ``live_seq`` in batch."""
    result: dict[str, _EntityMeta] = {}
    removed = removed_eids or set()
    if eids:
        conn = session._store.connection
        for batch in _chunks(sorted(eids)):
            ph = ",".join("?" for _ in batch)
            cursor = conn.execute(
                f"""
                SELECT b.eid, fs.path, d.names_json, d.kind, d.start_line, d.end_line,
                       pr.language
                FROM binding b
                CROSS JOIN file_state fs ON fs.binding_set_id = b.binding_set_id
                CROSS JOIN generation_ancestor ga ON ga.ancestor_id = fs.generation_id
                CROSS JOIN definition d ON d.id = b.definition_id
                CROSS JOIN parse_result pr ON pr.id = fs.parse_id
                WHERE ga.generation_id = ?
                  AND fs.status = 'present'
                  AND fs.from_seq <= ?
                  AND (fs.to_seq IS NULL OR fs.to_seq > ?)
                  AND b.eid IN ({ph})
                  AND NOT EXISTS (
                      SELECT 1
                      FROM file_state_close fc
                      JOIN generation_ancestor ga2 ON ga2.ancestor_id = fc.generation_id
                      WHERE ga2.generation_id = ?
                        AND fc.file_state_id = fs.id
                        AND fc.to_seq <= ?
                  )
                """,
                (session.generation, live_seq, live_seq, *batch, session.generation, live_seq),
            )
            try:
                for row in cursor.fetchall():
                    eid = row["eid"]
                    if eid in removed:
                        continue
                    names = tuple(_load(row["names_json"])) if row["names_json"] else ()
                    result[eid] = _EntityMeta(
                        eid=eid,
                        path=_decode_path(row["path"]),
                        names=names,
                        kind=row["kind"] or "",
                        language=row["language"] or "",
                        live=True,
                        span={"start_line": int(row["start_line"]), "end_line": int(row["end_line"])},
                    )
            finally:
                cursor.close()
    for eid in eids:
        if eid not in result and eid in fallback:
            meta = fallback[eid]
            result[eid] = _EntityMeta(
                eid=meta.eid, path=meta.path, names=meta.names,
                kind=meta.kind, language=meta.language, live=False,
            )
    return result


def _candidate_total_commits(
    session: IndexSession, eids: set[str], up_to_seq: int,
) -> dict[str, int]:
    """Count total non-anchor commits touching each candidate EID (for hub tie-breaking)."""
    if not eids or up_to_seq <= 0:
        return {}
    out: dict[str, int] = {}
    conn = session._store.connection
    for batch in _chunks(sorted(eids)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"""
            SELECT e.eid, COUNT(DISTINCT ge.sequence) AS n
            FROM event e
            CROSS JOIN generation_event ge ON ge.event_id = e.id
            CROSS JOIN generation_ancestor ga ON ga.ancestor_id = ge.generation_id
            WHERE ga.generation_id = ?
              AND e.eid IN ({ph})
              AND ge.sequence > 0
              AND ge.sequence <= ?
              AND e.material = 1
            GROUP BY e.eid
            """,
            (session.generation, *batch, up_to_seq),
        )
        try:
            for row in cursor.fetchall():
                out[row["eid"]] = int(row["n"])
        finally:
            cursor.close()
    return out


def related_entities(
    session: IndexSession,
    target_eid: str,
    *,
    at: GitOid | str | None = None,
    limit: int = DEFAULT_RELATED_LIMIT,
    min_co_changes: int = 1,
    min_confidence: float = 0.0,
    max_commit_entities: int = DEFAULT_MAX_COMMIT_ENTITIES,
    include_removed: bool = False,
) -> dict[str, Any]:
    """Compute top historically co-changed entities for one resolved persistent EID."""
    _validate_thresholds(
        limit=limit, min_co_changes=min_co_changes,
        min_confidence=min_confidence, max_commit_entities=max_commit_entities,
    )
    with session._reading():
        _, at_seq = session._at(at)
        commits_analyzed = _commits_analyzed(session, at_seq)
        target_seqs = _target_sequences(session, {target_eid}, at_seq).get(target_eid, set())
        by_seq, fallback_meta = _load_commit_touches(session, target_seqs)

        # Restrict to commits where target itself appeared as a non-synthetic entity.
        non_synth_target_seqs = {seq for seq in target_seqs if target_eid in by_seq.get(seq, ())}
        eligible_seqs: list[int] = []
        excluded_bulk = 0
        for seq in sorted(non_synth_target_seqs):
            if len(by_seq[seq]) > max_commit_entities:
                excluded_bulk += 1
            else:
                eligible_seqs.append(seq)

        # Resolve target metadata at `at_seq` (even if 0 eligible commits).
        target_meta_map = _resolve_live_metadata(session, {target_eid}, at_seq, fallback_meta)
        target_meta = target_meta_map.get(target_eid)
        if target_meta is None:
            state = session.state_at(target_eid, at)
            occ = state.get("occurrence") or state.get("last_known_occurrence")
            if occ is not None:
                target_meta = _EntityMeta(
                    eid=target_eid,
                    path=occ.get("path") or "",
                    names=tuple(occ.get("names") or ()),
                    kind="",
                    language="",
                    live=state.get("lifecycle") == "present",
                    span=occ.get("span"),
                )
            else:
                target_meta = _EntityMeta(eid=target_eid, path="", names=(), kind="", language="", live=False)

        support_a = len(eligible_seqs)
        target_summary: dict[str, Any] = {
            "eid": target_eid,
            "locator": target_meta.locator,
            "path": target_meta.path,
            "names": list(target_meta.names),
            "kind": target_meta.kind,
            "category": target_meta.category,
            "language": target_meta.language,
            "live": target_meta.live,
            "support": support_a,
        }
        if target_meta.span is not None:
            target_summary["span"] = target_meta.span

        analysis = {
            "kind": "historical_co_change",
            "note": "Derived from committed entity co-change history, not static call-graph analysis.",
            "commits_analyzed": commits_analyzed,
            "target_commits": len(non_synth_target_seqs),
            "eligible_commits": support_a,
            "excluded_bulk_commits": excluded_bulk,
            "max_commit_entities": max_commit_entities,
            "min_co_changes": min_co_changes,
            "min_confidence": float(min_confidence),
        }

        if support_a == 0:
            return {
                "status": "ok",
                "target": target_summary,
                "analysis": analysis,
                "results": [],
                "page": {"shown": 0, "total": 0, "next_cursor": None},
                "omitted": {"count": 0, "count_known": True},
            }

        seq_weights = {seq: _recency_weight(at_seq, seq) for seq in eligible_seqs}
        total_weight_a = sum(seq_weights.values())

        pair_seqs: dict[str, list[int]] = defaultdict(list)
        for seq in eligible_seqs:
            for other_eid in by_seq[seq]:
                if other_eid != target_eid:
                    pair_seqs[other_eid].append(seq)

        # Pre-filter by min_co_changes and min_confidence before resolving metadata.
        passing_eids = {
            eid for eid, seqs in pair_seqs.items()
            if len(seqs) >= min_co_changes and (len(seqs) / support_a) >= min_confidence
        }

        live_meta = _resolve_live_metadata(session, passing_eids, at_seq, fallback_meta)
        support_b_map = _candidate_total_commits(session, passing_eids, at_seq)
        needed_seqs = {seq for eid in passing_eids for seq in pair_seqs[eid]}
        seq_to_sha = _sequence_commits(session, needed_seqs)

        ranked: list[tuple[tuple, dict[str, Any]]] = []
        for eid in passing_eids:
            meta = live_meta.get(eid)
            if meta is None:
                continue
            if not include_removed and not meta.live:
                continue
            if _is_nested_pair(target_meta.path, target_meta.names, meta.path, meta.names):
                continue
            seqs_desc = sorted(pair_seqs[eid], reverse=True)
            co_count = len(seqs_desc)
            confidence = round(co_count / support_a, 4)
            recency = round(sum(seq_weights[s] for s in seqs_desc) / total_weight_a, 4) if total_weight_a > 0 else 0.0
            support_b = max(co_count, support_b_map.get(eid, co_count))
            jaccard = round(co_count / (support_a + support_b - co_count), 4) if (support_a + support_b - co_count) > 0 else 0.0
            cross_file = bool(target_meta.path and meta.path and meta.path != target_meta.path)
            cross_language = bool(target_meta.language and meta.language and meta.language != target_meta.language)
            commits = [seq_to_sha[s] for s in seqs_desc[:_MAX_COMMIT_SHAS_PER_PAIR] if s in seq_to_sha]

            item: dict[str, Any] = {
                "kind": "historical_co_change",
                "eid": eid,
                "locator": meta.locator,
                "path": meta.path,
                "names": list(meta.names),
                "entity_kind": meta.kind,
                "category": meta.category,
                "language": meta.language,
                "live": meta.live,
                "cross_file": cross_file,
                "cross_language": cross_language,
                "co_change_count": co_count,
                "support_a": support_a,
                "support_b": support_b,
                "confidence": confidence,
                "recency_score": recency,
                "commits": commits,
                "commits_truncated": len(seqs_desc) > _MAX_COMMIT_SHAS_PER_PAIR,
            }
            if meta.span is not None:
                item["span"] = meta.span

            sort_key = (
                -co_count,
                -recency,
                -jaccard,
                0 if meta.category != "doc" else 1,
                0 if cross_file else 1,
                meta.locator,
                eid,
            )
            ranked.append((sort_key, item))

        ranked.sort(key=lambda pair: pair[0])
        total = len(ranked)
        shown_items = [item for _, item in ranked[:limit]]
        return {
            "status": "ok",
            "target": target_summary,
            "analysis": analysis,
            "results": shown_items,
            "page": {"shown": len(shown_items), "total": total, "next_cursor": None},
            "omitted": {"count": max(0, total - len(shown_items)), "count_known": True},
        }


def _committed_changed_entities(
    session: IndexSession, base: GitOid | str, head: GitOid | str,
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int, set[str]]:
    """Extract non-synthetic net changed entities between committed ``base`` and ``head``."""
    base_oid, base_seq = session._at(base)
    head_oid, head_seq = session._at(head)
    history_seq = min(base_seq, head_seq)
    live_seq = head_seq

    if base_seq < head_seq:
        conn = session._store.connection
        cursor = conn.execute(
            """
            SELECT ge.sequence, e.eid, e.flags_json,
                   e.source IS NULL AS is_added,
                   e.destination IS NULL AS is_removed,
                   COALESCE(o_dst.path, o_src.path) AS path,
                   COALESCE(d_dst.names_json, d_src.names_json) AS names_json,
                   COALESCE(d_dst.kind, d_src.kind) AS kind,
                   COALESCE(d_dst.synthetic_root, d_src.synthetic_root) AS synth,
                   COALESCE(pr_dst.language, pr_src.language, '') AS language
            FROM generation_ancestor ga
            JOIN generation_event ge ON ge.generation_id = ga.ancestor_id
            JOIN event e ON e.id = ge.event_id
            LEFT JOIN occurrence o_dst ON o_dst.id = e.destination
            LEFT JOIN definition d_dst ON d_dst.id = o_dst.definition_id
            LEFT JOIN parse_result pr_dst ON pr_dst.id = d_dst.parse_id
            LEFT JOIN occurrence o_src ON o_src.id = e.source
            LEFT JOIN definition d_src ON d_src.id = o_src.definition_id
            LEFT JOIN parse_result pr_src ON pr_src.id = d_src.parse_id
            WHERE ga.generation_id = ?
              AND ge.sequence > ?
              AND ge.sequence <= ?
              AND e.material = 1
            ORDER BY ge.sequence ASC
            """,
            (session.generation, base_seq, head_seq),
        )
        by_eid: dict[str, dict[str, Any]] = {}
        born_in_range: set[str] = set()
        removed_eids: set[str] = set()
        try:
            for row in cursor.fetchall():
                if row["synth"]:
                    continue
                names = list(_load(row["names_json"])) if row["names_json"] else []
                if _is_ephemeral_name(tuple(names)):
                    continue
                eid = row["eid"]
                path = _decode_path(row["path"])
                flags = set(_load(row["flags_json"])) if row["flags_json"] else set()
                if row["is_added"]:
                    born_in_range.add(eid)
                    removed_eids.discard(eid)
                    change_kind = "added"
                elif row["is_removed"]:
                    if eid in born_in_range:
                        # Created and deleted within the same range -> no net change.
                        by_eid.pop(eid, None)
                        born_in_range.discard(eid)
                        continue
                    removed_eids.add(eid)
                    change_kind = "removed"
                else:
                    removed_eids.discard(eid)
                    if "renamed" in flags:
                        change_kind = "renamed"
                    elif "moved" in flags:
                        change_kind = "moved"
                    elif "signature_changed" in flags:
                        change_kind = "signature_changed"
                    else:
                        change_kind = "body_changed"
                by_eid[eid] = {
                    "eid": eid,
                    "locator": _format_locator(path, names),
                    "path": path,
                    "names": names,
                    "kind": row["kind"] or "",
                    "language": row["language"] or "",
                    "synthetic_root": False,
                    "change_kind": change_kind,
                    "material": True,
                }
        finally:
            cursor.close()
        coverage = session._coverage(head_seq)
        return list(by_eid.values()), coverage, history_seq, live_seq, removed_eids

    diff_result = session.endpoint_diff(base_oid, head_oid)
    coverage = diff_result.get("coverage") or {}
    changes = diff_result.get("changes") or []

    def_ids = {
        (c.get("destination") or c.get("source"))["definition_id"]
        for c in changes
        if (c.get("destination") or c.get("source")) is not None
    }
    def_info: dict[str, tuple[str, bool, str]] = {}
    if def_ids:
        conn = session._store.connection
        for batch in _chunks(sorted(def_ids)):
            ph = ",".join("?" for _ in batch)
            cursor = conn.execute(
                f"SELECT d.id, d.kind, d.synthetic_root, pr.language "
                f"FROM definition d JOIN parse_result pr ON pr.id = d.parse_id "
                f"WHERE d.id IN ({ph})",
                tuple(batch),
            )
            try:
                for row in cursor.fetchall():
                    def_info[row["id"]] = (row["kind"] or "", bool(row["synthetic_root"]), row["language"] or "")
            finally:
                cursor.close()

    changed_entries: list[dict[str, Any]] = []
    removed_eids = set()
    for c in changes:
        if not c.get("material", True):
            continue
        dst = c.get("destination")
        src = c.get("source")
        occ = dst or src
        if occ is None:
            continue
        kind, synth, lang = def_info.get(occ["definition_id"], ("", False, ""))
        if synth:
            continue
        path = occ.get("path") or ""
        names = list(occ.get("names") or ())
        if _is_ephemeral_name(tuple(names)):
            continue
        if dst is None:
            change_kind = "removed"
            removed_eids.add(c["eid"])
        elif src is None:
            change_kind = "added"
        else:
            flags = set(c.get("flags") or ())
            if "renamed" in flags:
                change_kind = "renamed"
            elif "moved" in flags:
                change_kind = "moved"
            elif "signature_changed" in flags:
                change_kind = "signature_changed"
            else:
                change_kind = "body_changed"
        changed_entries.append({
            "eid": c["eid"],
            "locator": _format_locator(path, names),
            "path": path,
            "names": names,
            "kind": kind,
            "language": lang,
            "synthetic_root": False,
            "change_kind": change_kind,
            "material": True,
        })

    return changed_entries, coverage, history_seq, live_seq, removed_eids


def impact_analysis(
    repo: Repo,
    committed: CommittedRepo,
    session: IndexSession,
    *,
    base: str = "HEAD",
    head: str | None = None,
    limit: int = DEFAULT_IMPACT_LIMIT,
    min_co_changes: int = DEFAULT_IMPACT_MIN_CO_CHANGES,
    min_confidence: float = DEFAULT_IMPACT_MIN_CONFIDENCE,
    max_commit_entities: int = DEFAULT_MAX_COMMIT_ENTITIES,
) -> dict[str, Any]:
    """Identify historically coupled live entities NOT modified in ``base..head`` or worktree."""
    _validate_thresholds(
        limit=limit, min_co_changes=min_co_changes,
        min_confidence=min_confidence, max_commit_entities=max_commit_entities,
    )
    with session._reading():
        if head is None:
            _, base_seq = session._at(base)
            raw_entries, coverage = overlay.worktree_changed_entities(repo, committed, session, base)
            changed_entries = [
                e for e in raw_entries if not _is_ephemeral_name(tuple(e.get("names") or ()))
            ]
            coverage = {**coverage, "working_tree": "included"}
            history_seq = base_seq
            live_seq = base_seq
            removed_eids = {e["eid"] for e in changed_entries if e["eid"] and e["change_kind"] == "removed"}
        else:
            changed_entries, coverage, history_seq, live_seq, removed_eids = _committed_changed_entities(
                session, base, head,
            )
            coverage = {**coverage, "working_tree": "out_of_scope"}

        commits_analyzed = _commits_analyzed(session, history_seq)
        history_cutoff = _sequence_commits(session, {history_seq}).get(history_seq) if history_seq >= 0 else None
        changed_by_eid: dict[str, dict[str, Any]] = {}
        unindexed_added = 0
        for entry in changed_entries:
            eid = entry.get("eid")
            if eid is None:
                unindexed_added += 1
            else:
                changed_by_eid[eid] = entry

        changed_summary = {
            "total": len(changed_entries),
            "tracked": len(changed_by_eid),
            "unindexed_added": unindexed_added,
            "entities": [
                {
                    "eid": e["eid"],
                    "locator": e["locator"],
                    "category": classify_category(e["path"], e["kind"]),
                    "change_kind": e["change_kind"],
                }
                for e in changed_entries[:50]
            ],
            "entities_truncated": len(changed_entries) > 50,
        }

        if not changed_by_eid or history_seq <= 0:
            return {
                "status": "ok",
                "coverage": coverage,
                "changed_entities": changed_summary,
                "analysis": {
                    "kind": "historical_co_change",
                    "note": "Derived from committed entity co-change history, not static call-graph analysis.",
                    "history_cutoff": history_cutoff,
                    "commits_analyzed": commits_analyzed,
                    "eligible_commits": 0,
                    "excluded_bulk_commits": 0,
                    "max_commit_entities": max_commit_entities,
                    "min_co_changes": min_co_changes,
                    "min_confidence": float(min_confidence),
                    "already_covered_coupled": 0,
                },
                "results": [],
                "page": {"shown": 0, "total": 0, "next_cursor": None},
                "omitted": {"count": 0, "count_known": True},
            }

        changed_eid_set = set(changed_by_eid)
        seqs_by_target = _target_sequences(session, changed_eid_set, history_seq)
        all_candidate_seqs = {seq for seqs in seqs_by_target.values() for seq in seqs}
        by_seq, fallback_meta = _load_commit_touches(session, all_candidate_seqs)

        bulk_seqs = {seq for seq, eids in by_seq.items() if len(eids) > max_commit_entities}
        eligible_all_seqs = {seq for seq in all_candidate_seqs if seq not in bulk_seqs and seq in by_seq}
        seq_weights = {seq: _recency_weight(history_seq, seq) for seq in eligible_all_seqs}

        # Aggregate triggers per unedited candidate entity B.
        triggers_by_candidate: dict[str, list[dict[str, Any]]] = defaultdict(list)
        already_covered: set[str] = set()
        needed_seqs: set[int] = set()

        for target_eid, raw_seqs in seqs_by_target.items():
            eligible_seqs = sorted(
                seq for seq in raw_seqs
                if seq not in bulk_seqs and target_eid in by_seq.get(seq, ())
            )
            support_a = len(eligible_seqs)
            if support_a == 0:
                continue
            total_weight_a = sum(seq_weights[s] for s in eligible_seqs)
            co_seqs: dict[str, list[int]] = defaultdict(list)
            for seq in eligible_seqs:
                for other_eid in by_seq[seq]:
                    if other_eid != target_eid:
                        co_seqs[other_eid].append(seq)
            for other_eid, shared in co_seqs.items():
                co_count = len(shared)
                conf = co_count / support_a
                if co_count < min_co_changes or conf < min_confidence:
                    continue
                if other_eid in changed_eid_set:
                    already_covered.add(other_eid)
                    continue
                shared_desc = sorted(shared, reverse=True)
                recency = round(sum(seq_weights[s] for s in shared_desc) / total_weight_a, 4) if total_weight_a > 0 else 0.0
                needed_seqs.update(shared_desc[:_MAX_COMMIT_SHAS_PER_PAIR])
                triggers_by_candidate[other_eid].append({
                    "eid": target_eid,
                    "locator": changed_by_eid[target_eid]["locator"],
                    "path": changed_by_eid[target_eid]["path"],
                    "names": tuple(changed_by_eid[target_eid]["names"]),
                    "language": changed_by_eid[target_eid].get("language", ""),
                    "co_change_count": co_count,
                    "support": support_a,
                    "confidence": round(conf, 4),
                    "recency_score": recency,
                    "seqs": shared_desc,
                })

        candidate_eids = set(triggers_by_candidate)
        live_meta = _resolve_live_metadata(
            session, candidate_eids, live_seq, fallback_meta, removed_eids=removed_eids,
        )
        seq_to_sha = _sequence_commits(session, needed_seqs)

        ranked: list[tuple[tuple, dict[str, Any]]] = []
        for cand_eid, raw_triggers in triggers_by_candidate.items():
            meta = live_meta.get(cand_eid)
            if meta is None or not meta.live:
                continue
            filtered_triggers = [
                t for t in raw_triggers
                if not _is_nested_pair(t["path"], t["names"], meta.path, meta.names)
            ]
            if not filtered_triggers:
                continue
            filtered_triggers.sort(
                key=lambda t: (-t["confidence"], -t["co_change_count"], -t["recency_score"], t["locator"], t["eid"])
            )
            best = filtered_triggers[0]
            cross_file = any(t["path"] and meta.path and t["path"] != meta.path for t in filtered_triggers)
            cross_language = any(t["language"] and meta.language and t["language"] != meta.language for t in filtered_triggers)
            action = "a test update" if meta.category == "test" else "an update"
            reason = (
                f"modified together with {best['locator']} in "
                f"{best['co_change_count']}/{best['support']} commits -- "
                f"check if {action} is needed"
            )
            formatted_triggers = [
                {
                    "eid": t["eid"],
                    "locator": t["locator"],
                    "co_change_count": t["co_change_count"],
                    "support": t["support"],
                    "confidence": t["confidence"],
                    "recency_score": t["recency_score"],
                    "commits": [seq_to_sha[s] for s in t["seqs"][:_MAX_COMMIT_SHAS_PER_PAIR] if s in seq_to_sha],
                }
                for t in filtered_triggers[:5]
            ]
            item: dict[str, Any] = {
                "kind": "historical_co_change",
                "eid": cand_eid,
                "locator": meta.locator,
                "path": meta.path,
                "names": list(meta.names),
                "entity_kind": meta.kind,
                "category": meta.category,
                "language": meta.language,
                "cross_file": cross_file,
                "cross_language": cross_language,
                "co_change_count": best["co_change_count"],
                "support": best["support"],
                "confidence": best["confidence"],
                "recency_score": best["recency_score"],
                "trigger_count": len(filtered_triggers),
                "triggers": formatted_triggers,
                "reason": reason,
            }
            if meta.span is not None:
                item["span"] = meta.span

            sort_key = (
                -best["confidence"],
                -best["co_change_count"],
                -best["recency_score"],
                -len(filtered_triggers),
                0 if meta.category != "doc" else 1,
                0 if cross_file else 1,
                meta.locator,
                cand_eid,
            )
            ranked.append((sort_key, item))

        ranked.sort(key=lambda pair: pair[0])
        total = len(ranked)
        shown_items = [item for _, item in ranked[:limit]]
        return {
            "status": "ok",
            "coverage": coverage,
            "changed_entities": changed_summary,
            "analysis": {
                "kind": "historical_co_change",
                "note": "Derived from committed entity co-change history, not static call-graph analysis.",
                "history_cutoff": history_cutoff,
                "commits_analyzed": commits_analyzed,
                "eligible_commits": len(eligible_all_seqs),
                "excluded_bulk_commits": len(bulk_seqs),
                "max_commit_entities": max_commit_entities,
                "min_co_changes": min_co_changes,
                "min_confidence": float(min_confidence),
                "already_covered_coupled": len(already_covered),
            },
            "results": shown_items,
            "page": {"shown": len(shown_items), "total": total, "next_cursor": None},
            "omitted": {"count": max(0, total - len(shown_items)), "count_known": True},
        }
