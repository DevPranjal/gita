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


# Include shallow-repo entity births (observed: source IS NULL) and departures
# (lineage_gap: destination IS NULL) at sequence > 0 alongside material=1, while
# strictly excluding sequence == 0 anchor snapshots and cosmetic/descendant noise.
_SUBSTANTIVE_EVENT_SQL = (
    "(e.material = 1 OR (ge.sequence > 0 AND (e.source IS NULL OR e.destination IS NULL)))"
)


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
              AND {_SUBSTANTIVE_EVENT_SQL}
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
              AND {_SUBSTANTIVE_EVENT_SQL}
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
              AND {_SUBSTANTIVE_EVENT_SQL}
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


def _ancestor_history_cutoff(
    session: IndexSession,
    committed: CommittedRepo,
    base_oid: GitOid,
    head_seq: int,
) -> int:
    """Find the latest indexed sequence on the spine strictly before ``base_oid..head``."""
    seq = head_seq
    while seq > 0:
        row = session._one(
            "SELECT commit_format, commit_digest FROM effective_membership "
            "WHERE generation_id = ? AND sequence = ?",
            (session.generation, seq),
        )
        if row is None:
            break
        commit_oid = GitOid(row["commit_format"], bytes(row["commit_digest"]))
        if not committed.is_ancestor(base_oid, commit_oid):
            mb = committed.merge_base(base_oid, commit_oid)
            if mb is not None:
                try:
                    _, mb_seq = session._at(mb)
                    return mb_seq
                except QueryError:
                    pass
            return seq
        seq -= 1
    return 0


def _committed_changed_entities(
    session: IndexSession,
    base: GitOid | str,
    head: GitOid | str,
    *,
    committed: CommittedRepo | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int, set[str]]:
    """Extract non-synthetic net changed entities between committed ``base`` and ``head``."""
    head_oid, head_seq = session._at(head)
    try:
        base_oid, base_seq = session._at(base)
    except QueryError as exc:
        if exc.code != "outside_scope" or committed is None:
            raise
        try:
            base_oid = committed.resolve(base) if isinstance(base, str) else base
        except Exception:
            raise exc from None
        if not committed.is_ancestor(base_oid, head_oid):
            raise exc from None
        raw_entries, coverage = overlay.committed_overlay_changed_entities(
            committed, session, base_oid, head_oid, head_seq,
        )
        changed_entries = [
            e for e in raw_entries if not _is_ephemeral_name(tuple(e.get("names") or ()))
        ]
        history_seq = _ancestor_history_cutoff(session, committed, base_oid, head_seq)
        removed_eids = {e["eid"] for e in changed_entries if e.get("eid") and e["change_kind"] == "removed"}
        return changed_entries, coverage, history_seq, head_seq, removed_eids
    history_seq = min(base_seq, head_seq)
    live_seq = head_seq

    if base_seq < head_seq:
        conn = session._store.connection
        cursor = conn.execute(
            f"""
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
              AND {_SUBSTANTIVE_EVENT_SQL}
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


_FIX_SUBJECT_RE = re.compile(
    r"\b(fix(?:e[ds]|ing)?|bug|revert|regression|race|deadlock|leak|crash|panic|hotfix|nil|null)\b",
    re.IGNORECASE,
)


def _changed_entity_history(
    session: IndexSession,
    changed_by_eid: dict[str, dict[str, Any]],
    seqs_by_target: dict[str, list[int]],
    bulk_seqs: set[int],
    *,
    max_entities: int = 6,
    max_commits_per_entity: int = 2,
) -> list[dict[str, Any]]:
    """Summarize prior (pre-PR) commit history for changed entities in one SQLite query."""
    # Sequence 0 is the index anchor commit; exclude it and bulk formatting commits.
    per_eid_seqs: dict[str, list[int]] = {}
    needed_seqs: set[int] = set()
    for eid, raw_seqs in seqs_by_target.items():
        if eid not in changed_by_eid:
            continue
        elig = sorted((s for s in raw_seqs if s > 0 and s not in bulk_seqs), reverse=True)
        if not elig:
            continue
        per_eid_seqs[eid] = elig
        # Fetch subjects for the most recent 6 commits per entity so we catch recent fixes too.
        needed_seqs.update(elig[:6])

    if not needed_seqs:
        return []

    conn = session._store.connection
    seq_meta: dict[int, tuple[str, str, bool]] = {}
    for batch in _chunks(sorted(needed_seqs)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"SELECT em.sequence, em.commit_digest, co.message "
            f"FROM effective_membership em "
            f"JOIN commit_object co ON co.object_format = em.commit_format "
            f"AND co.digest = em.commit_digest "
            f"WHERE em.generation_id = ? AND em.sequence IN ({ph})",
            (session.generation, *batch),
        )
        try:
            for row in cursor.fetchall():
                sha = bytes(row["commit_digest"]).hex()[:8]
                raw_msg = row["message"] or b""
                first_line = raw_msg.decode("utf-8", errors="replace").strip().splitlines()[0].strip() if raw_msg else ""
                if len(first_line) > 72:
                    first_line = first_line[:69] + "..."
                is_fix = bool(_FIX_SUBJECT_RE.search(first_line))
                seq_meta[int(row["sequence"])] = (sha, first_line, is_fix)
        finally:
            cursor.close()

    ranked: list[tuple[tuple, dict[str, Any]]] = []
    for eid, elig in per_eid_seqs.items():
        entry = changed_by_eid[eid]
        # Skip test files in the changed-entity history radar to keep focus on production risk.
        if classify_category(entry["path"], entry["kind"]) == "test":
            continue
        recent_meta = [seq_meta[s] for s in elig[:6] if s in seq_meta and seq_meta[s][1]]
        fix_count = sum(1 for _, _, is_fix in recent_meta if is_fix)
        # Pick up to max_commits_per_entity: prefer latest commit + most recent fix commit if different.
        chosen: list[dict[str, Any]] = []
        seen_shas: set[str] = set()
        if recent_meta:
            sha, subj, is_fix = recent_meta[0]
            chosen.append({"sha": sha, "subject": subj, "is_fix": is_fix})
            seen_shas.add(sha)
        for sha, subj, is_fix in recent_meta[1:]:
            if len(chosen) >= max_commits_per_entity:
                break
            if is_fix and sha not in seen_shas:
                chosen.append({"sha": sha, "subject": subj, "is_fix": True})
                seen_shas.add(sha)
        for sha, subj, is_fix in recent_meta[1:]:
            if len(chosen) >= max_commits_per_entity:
                break
            if sha not in seen_shas:
                chosen.append({"sha": sha, "subject": subj, "is_fix": is_fix})
                seen_shas.add(sha)
        if not chosen:
            continue
        item = {
            "eid": eid,
            "locator": entry["locator"],
            "change_kind": entry["change_kind"],
            "prior_commits": len(elig),
            "recent_fixes": fix_count,
            "commits": chosen,
        }
        sort_key = (
            -fix_count,
            -len(elig),
            0 if entry["change_kind"] == "signature_changed" else 1,
            entry["locator"],
        )
        ranked.append((sort_key, item))

    ranked.sort(key=lambda pair: pair[0])
    return [item for _, item in ranked[:max_entities]]


_DEFAULT_MAX_COMMIT_FILES = 25


def _file_level_co_change_fallback(
    session: IndexSession,
    changed_paths: set[str],
    history_seq: int,
    live_seq: int,
    *,
    min_confidence: float,
    limit: int,
    max_commit_files: int = _DEFAULT_MAX_COMMIT_FILES,
    max_history_files: int = 4,
    max_commits_per_file: int = 2,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Indexed file_state co-change + prior-commit fallback when entity history is sparse.

    Operates strictly on committed ``file_state`` rows at ``0 < from_seq <= history_seq``
    (zero raw git calls, zero future leakage).
    """
    if not changed_paths or history_seq <= 0:
        return [], [], 0, 0

    conn = session._store.connection
    seqs_by_path: dict[str, set[int]] = defaultdict(set)
    for batch in _chunks(sorted(changed_paths)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"""
            SELECT DISTINCT fs.from_seq, fs.path
            FROM generation_ancestor ga
            JOIN file_state fs ON fs.generation_id = ga.ancestor_id
            WHERE ga.generation_id = ?
              AND fs.from_seq > 0
              AND fs.from_seq <= ?
              AND fs.path IN ({ph})
            """,
            (session.generation, history_seq, *[p.encode("utf-8") for p in batch]),
        )
        try:
            for row in cursor.fetchall():
                seqs_by_path[_decode_path(row["path"])].add(int(row["from_seq"]))
        finally:
            cursor.close()

    all_seqs = {seq for seqs in seqs_by_path.values() for seq in seqs}
    if not all_seqs:
        return [], [], 0, 0

    files_by_seq: dict[int, set[str]] = defaultdict(set)
    for batch in _chunks(sorted(all_seqs)):
        ph = ",".join("?" for _ in batch)
        cursor = conn.execute(
            f"""
            SELECT DISTINCT fs.from_seq, fs.path
            FROM generation_ancestor ga
            JOIN file_state fs ON fs.generation_id = ga.ancestor_id
            WHERE ga.generation_id = ?
              AND fs.from_seq IN ({ph})
            """,
            (session.generation, *batch),
        )
        try:
            for row in cursor.fetchall():
                files_by_seq[int(row["from_seq"])].add(_decode_path(row["path"]))
        finally:
            cursor.close()

    bulk_seqs = {seq for seq, paths in files_by_seq.items() if len(paths) > max_commit_files}
    eligible_all_seqs = {seq for seq in all_seqs if seq not in bulk_seqs and seq in files_by_seq}
    if not eligible_all_seqs:
        return [], [], 0, len(bulk_seqs)

    seq_weights = {seq: _recency_weight(history_seq, seq) for seq in eligible_all_seqs}
    eff_min_conf = min(float(min_confidence), 0.25)

    triggers_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    needed_seqs: set[int] = set()
    per_path_elig: dict[str, list[int]] = {}
    for src_path, raw_seqs in seqs_by_path.items():
        elig = sorted((s for s in raw_seqs if s not in bulk_seqs and src_path in files_by_seq.get(s, ())), reverse=True)
        if not elig:
            continue
        per_path_elig[src_path] = elig
        support = len(elig)
        total_w = sum(seq_weights[s] for s in elig)
        co_seqs: dict[str, list[int]] = defaultdict(list)
        for seq in elig:
            for other_path in files_by_seq[seq]:
                if other_path not in changed_paths:
                    co_seqs[other_path].append(seq)
        for other_path, shared in co_seqs.items():
            co_count = len(shared)
            conf = co_count / support
            if conf < eff_min_conf:
                continue
            shared_desc = sorted(shared, reverse=True)
            recency = round(sum(seq_weights[s] for s in shared_desc) / total_w, 4) if total_w > 0 else 0.0
            needed_seqs.update(shared_desc[:_MAX_COMMIT_SHAS_PER_PAIR])
            triggers_by_file[other_path].append({
                "locator": src_path,
                "path": src_path,
                "co_change_count": co_count,
                "support": support,
                "confidence": round(conf, 4),
                "recency_score": recency,
                "seqs": shared_desc,
            })

    live_paths: set[str] = set()
    if triggers_by_file:
        for batch in _chunks(sorted(triggers_by_file)):
            ph = ",".join("?" for _ in batch)
            cursor = conn.execute(
                f"""
                SELECT DISTINCT fs.path
                FROM generation_ancestor ga
                JOIN file_state fs ON fs.generation_id = ga.ancestor_id
                WHERE ga.generation_id = ?
                  AND fs.path IN ({ph})
                  AND fs.from_seq <= ?
                  AND (fs.to_seq IS NULL OR fs.to_seq >= ?)
                """,
                (session.generation, *[p.encode("utf-8") for p in batch], live_seq, live_seq),
            )
            try:
                for row in cursor.fetchall():
                    live_paths.add(_decode_path(row["path"]))
            finally:
                cursor.close()

    seq_to_sha = _sequence_commits(session, needed_seqs) if needed_seqs else {}
    ranked: list[tuple[tuple, dict[str, Any]]] = []
    for cand_path, raw_triggers in triggers_by_file.items():
        if cand_path not in live_paths:
            continue
        raw_triggers.sort(
            key=lambda t: (-t["co_change_count"], -t["confidence"], -t["recency_score"], t["path"])
        )
        best = raw_triggers[0]
        cat = classify_category(cand_path, "file")
        action = "a test update" if cat == "test" else "an update"
        item: dict[str, Any] = {
            "kind": "historical_file_co_change",
            "eid": None,
            "locator": cand_path,
            "path": cand_path,
            "names": [],
            "entity_kind": "file",
            "category": cat,
            "language": "",
            "cross_file": True,
            "cross_language": False,
            "co_change_count": best["co_change_count"],
            "support": best["support"],
            "confidence": best["confidence"],
            "recency_score": best["recency_score"],
            "trigger_count": len(raw_triggers),
            "triggers": [
                {
                    "eid": None,
                    "locator": t["locator"],
                    "co_change_count": t["co_change_count"],
                    "support": t["support"],
                    "confidence": t["confidence"],
                    "recency_score": t["recency_score"],
                    "commits": [seq_to_sha[s] for s in t["seqs"][:_MAX_COMMIT_SHAS_PER_PAIR] if s in seq_to_sha],
                }
                for t in raw_triggers[:5]
            ],
            "reason": (
                f"file co-changed with {best['locator']} in "
                f"{best['co_change_count']}/{best['support']} commits -- check if {action} is needed"
            ),
        }
        sort_key = (
            0 if best["co_change_count"] >= 2 else 1,
            0 if cat != "doc" else 1,
            -best["confidence"],
            -best["co_change_count"],
            -best["recency_score"],
            -len(raw_triggers),
            cand_path,
        )
        ranked.append((sort_key, item))
    ranked.sort(key=lambda pair: pair[0])
    shown_items = [item for _, item in ranked[:min(limit, 8)]]

    # Build file-level prior commit radar for non-test changed files.
    hist_needed_seqs: set[int] = set()
    for src_path, elig in per_path_elig.items():
        if classify_category(src_path, "file") == "test":
            continue
        hist_needed_seqs.update(elig[:6])

    file_history: list[dict[str, Any]] = []
    if hist_needed_seqs:
        seq_meta: dict[int, tuple[str, str, bool]] = {}
        for batch in _chunks(sorted(hist_needed_seqs)):
            ph = ",".join("?" for _ in batch)
            cursor = conn.execute(
                f"SELECT em.sequence, em.commit_digest, co.message "
                f"FROM effective_membership em "
                f"JOIN commit_object co ON co.object_format = em.commit_format "
                f"AND co.digest = em.commit_digest "
                f"WHERE em.generation_id = ? AND em.sequence IN ({ph})",
                (session.generation, *batch),
            )
            try:
                for row in cursor.fetchall():
                    sha = bytes(row["commit_digest"]).hex()[:8]
                    raw_msg = row["message"] or b""
                    first_line = raw_msg.decode("utf-8", errors="replace").strip().splitlines()[0].strip() if raw_msg else ""
                    if len(first_line) > 72:
                        first_line = first_line[:69] + "..."
                    seq_meta[int(row["sequence"])] = (sha, first_line, bool(_FIX_SUBJECT_RE.search(first_line)))
            finally:
                cursor.close()

        hist_ranked: list[tuple[tuple, dict[str, Any]]] = []
        for src_path, elig in per_path_elig.items():
            if classify_category(src_path, "file") == "test":
                continue
            recent_meta = [seq_meta[s] for s in elig[:6] if s in seq_meta and seq_meta[s][1]]
            fix_count = sum(1 for _, _, is_fix in recent_meta if is_fix)
            chosen: list[dict[str, Any]] = []
            seen_shas: set[str] = set()
            if recent_meta:
                sha, subj, is_fix = recent_meta[0]
                chosen.append({"sha": sha, "subject": subj, "is_fix": is_fix})
                seen_shas.add(sha)
            for sha, subj, is_fix in recent_meta[1:]:
                if len(chosen) >= max_commits_per_file:
                    break
                if is_fix and sha not in seen_shas:
                    chosen.append({"sha": sha, "subject": subj, "is_fix": True})
                    seen_shas.add(sha)
            for sha, subj, is_fix in recent_meta[1:]:
                if len(chosen) >= max_commits_per_file:
                    break
                if sha not in seen_shas:
                    chosen.append({"sha": sha, "subject": subj, "is_fix": is_fix})
                    seen_shas.add(sha)
            if not chosen:
                continue
            hist_ranked.append((
                (-fix_count, -len(elig), src_path),
                {
                    "eid": None,
                    "locator": src_path,
                    "change_kind": "file_changed",
                    "prior_commits": len(elig),
                    "recent_fixes": fix_count,
                    "commits": chosen,
                },
            ))
        hist_ranked.sort(key=lambda pair: pair[0])
        file_history = [item for _, item in hist_ranked[:max_history_files]]

    return shown_items, file_history, len(eligible_all_seqs), len(bulk_seqs)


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
    relax_if_empty: bool = False,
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
                session, base, head, committed=committed,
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

        changed_paths = {e["path"] for e in changed_entries if e.get("path")}
        if head is not None and not changed_paths and history_seq < live_seq:
            conn = session._store.connection
            cursor = conn.execute(
                """
                SELECT DISTINCT fs.path
                FROM generation_ancestor ga
                JOIN file_state fs ON fs.generation_id = ga.ancestor_id
                WHERE ga.generation_id = ?
                  AND fs.from_seq > ?
                  AND fs.from_seq <= ?
                """,
                (session.generation, history_seq, live_seq),
            )
            try:
                changed_paths = {_decode_path(r["path"]) for r in cursor.fetchall()}
            finally:
                cursor.close()

        if (not changed_by_eid and not (relax_if_empty and changed_paths)) or history_seq <= 0:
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

        def _collect(eff_min_co: int, eff_min_conf: float) -> tuple[list[tuple[tuple, dict[str, Any]]], set[str]]:
            triggers_by_candidate: dict[str, list[dict[str, Any]]] = defaultdict(list)
            covered: set[str] = set()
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
                    if co_count < eff_min_co or conf < eff_min_conf:
                        continue
                    if other_eid in changed_eid_set:
                        covered.add(other_eid)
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

            out_ranked: list[tuple[tuple, dict[str, Any]]] = []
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
                out_ranked.append((sort_key, item))
            out_ranked.sort(key=lambda pair: pair[0])
            return out_ranked, covered

        ranked, already_covered = _collect(min_co_changes, min_confidence)
        relaxed = False
        fallback_level: str | None = None
        effective_limit = limit
        if relax_if_empty and not ranked and min_co_changes > 1 and eligible_all_seqs:
            ranked, already_covered = _collect(1, min(min_confidence, 0.25))
            if ranked:
                relaxed = True
                effective_limit = min(limit, 8)

        total = len(ranked)
        shown_items = [item for _, item in ranked[:effective_limit]]
        changed_history = _changed_entity_history(
            session, changed_by_eid, seqs_by_target, bulk_seqs,
        )
        file_elig_count = 0
        file_bulk_count = 0
        if relax_if_empty and (not shown_items or not changed_history) and changed_paths:
            file_items, file_hist, file_elig_count, file_bulk_count = _file_level_co_change_fallback(
                session,
                changed_paths,
                history_seq,
                live_seq,
                min_confidence=min_confidence,
                limit=limit,
            )
            if not shown_items and file_items:
                shown_items = file_items
                total = len(file_items)
                fallback_level = "file_co_change"
            if not changed_history and file_hist:
                changed_history = file_hist

        analysis_dict: dict[str, Any] = {
            "kind": "historical_co_change",
            "note": "Derived from committed entity co-change history, not static call-graph analysis.",
            "history_cutoff": history_cutoff,
            "commits_analyzed": commits_analyzed,
            "eligible_commits": len(eligible_all_seqs) or file_elig_count,
            "excluded_bulk_commits": len(bulk_seqs) if eligible_all_seqs else file_bulk_count,
            "max_commit_entities": max_commit_entities,
            "min_co_changes": min_co_changes,
            "min_confidence": float(min_confidence),
            "already_covered_coupled": len(already_covered),
        }
        if relaxed:
            analysis_dict["relaxed_min_co_changes"] = True
            analysis_dict["effective_min_co_changes"] = 1
        if fallback_level is not None:
            analysis_dict["fallback_level"] = fallback_level
        return {
            "status": "ok",
            "coverage": coverage,
            "changed_entities": changed_summary,
            "changed_history": changed_history,
            "analysis": analysis_dict,
            "results": shown_items,
            "page": {"shown": len(shown_items), "total": total, "next_cursor": None},
            "omitted": {"count": max(0, total - len(shown_items)), "count_known": True},
        }
