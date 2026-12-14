"""Entity churn hotspots and one-shot pre-edit agent context packs (WI-16).

Both surfaces operate strictly on the pinned index generation's material
entity event ledger, with zero LLM/embedding dependencies and explicit
epistemic honesty for historical co-change and churn signals.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from datetime import datetime, timezone
import difflib
from hashlib import blake2b
import re
import threading
from typing import Any

from ..context.tokens import count_tokens
from ..vcs.git import CommittedRepo, GitError, GitObjectError, GitOid, Repo
from . import coupling, overlay
from .query import IndexSession, QueryError
from .store import _load

DEFAULT_HOTSPOTS_LIMIT = 20
DEFAULT_CONTEXT_HISTORY_LIMIT = 5
DEFAULT_CONTEXT_RELATED_LIMIT = 8
DEFAULT_CONTEXT_BUDGET = 3000
DEFAULT_MAX_SOURCE_LINES = 160
DEFAULT_MAX_PATCH_LINES = 30

_REVERT_RE = re.compile(r"\b(?:revert(?:ed|ing)?|rollback|roll\s+back|back\s*out)\b", re.IGNORECASE)
_REL_WINDOW_RE = re.compile(r"^(\d+)\s*([dwmy])$", re.IGNORECASE)
_COMMIT_COUNT_RE = re.compile(r"^(\d+)(?:\s*commits?)?$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_HEAD_TILDE_RE = re.compile(r"^HEAD~(\d+)$", re.IGNORECASE)
_VALID_CATEGORIES = frozenset({"code", "test", "config", "doc"})
_CONTAINER_KINDS = frozenset({
    "module", "file", "class", "struct", "interface", "trait", "impl", "enum", "namespace", "object",
})
_FULL_CHURN_SCAN_EVENT_LIMIT = 2500
_CHURN_CACHE_LOCK = threading.RLock()
_CHURN_CACHE_MAX = 8
_CHURN_STATS_CACHE: OrderedDict[tuple[str, str, int, int, int], dict[str, Any]] = OrderedDict()


def _single_entity_churn(
    session: IndexSession,
    eid: str,
    *,
    at_seq: int,
    max_commit_entities: int,
    seq_to_ts: dict[int, int],
) -> dict[str, Any]:
    """Fast O(events-of-eid) churn calculation avoiding a full-repo scan on large indexes."""
    conn = session._store.connection
    rows = conn.execute(
        """
        SELECT ge.sequence,
               e.flags_json,
               e.source IS NULL AS is_added,
               e.destination IS NULL AS is_removed,
               d_src.version_id AS src_version_id,
               d_dst.version_id AS dst_version_id
        FROM event e
        JOIN generation_event ge ON ge.event_id = e.id
        JOIN generation_ancestor ga ON ga.ancestor_id = ge.generation_id
        LEFT JOIN occurrence o_src ON o_src.id = e.source
        LEFT JOIN definition d_src ON d_src.id = o_src.definition_id
        LEFT JOIN occurrence o_dst ON o_dst.id = e.destination
        LEFT JOIN definition d_dst ON d_dst.id = o_dst.definition_id
        WHERE e.eid = ?
          AND ga.generation_id = ?
          AND ge.sequence <= ?
          AND (e.material = 1 OR (ge.sequence > 0 AND (e.source IS NULL OR e.destination IS NULL)))
        ORDER BY ge.sequence ASC
        """,
        (eid, session.generation, at_seq),
    ).fetchall()
    if not rows:
        return {
            "total_commits": 0,
            "commits_30d": 0 if seq_to_ts else None,
            "commits_90d": 0 if seq_to_ts else None,
            "signature_changes": 0,
            "renames": 0,
            "moves": 0,
            "oscillations": 0,
            "revert_commits": 0,
            "hotspot_percentile": 0.0,
            "hotspot_rank": None,
            "total_touched_entities": None,
            "risk_level": "low",
            "risk_reasons": [],
        }

    touched_seqs = sorted({int(r["sequence"]) for r in rows})
    bulk_seqs: set[int] = set()
    revert_seqs: set[int] = set()
    if touched_seqs:
        ph = ",".join("?" for _ in touched_seqs)
        cnt_rows = conn.execute(
            f"""
            SELECT ge.sequence, COUNT(DISTINCT e.eid) AS n
            FROM generation_ancestor ga
            CROSS JOIN generation_event ge ON ge.generation_id = ga.ancestor_id
            CROSS JOIN event e ON e.id = ge.event_id
            WHERE ga.generation_id = ?
              AND ge.sequence IN ({ph})
              AND (e.material = 1 OR (ge.sequence > 0 AND (e.source IS NULL OR e.destination IS NULL)))
            GROUP BY ge.sequence
            """,
            (session.generation, *touched_seqs),
        ).fetchall()
        bulk_seqs = {int(r["sequence"]) for r in cnt_rows if int(r["n"]) > max_commit_entities}

        msg_rows = conn.execute(
            f"""
            SELECT em.sequence, co.message
            FROM effective_membership em
            JOIN commit_object co
              ON co.object_format = em.commit_format AND co.digest = em.commit_digest
            WHERE em.generation_id = ? AND em.sequence IN ({ph})
            """,
            (session.generation, *touched_seqs),
        ).fetchall()
        for mr in msg_rows:
            if _REVERT_RE.search(_commit_subject(mr["message"])):
                revert_seqs.add(int(mr["sequence"]))

    ref_ts = seq_to_ts.get(at_seq)
    cutoff_30d = (ref_ts - 30 * 86400) if ref_ts is not None else None
    cutoff_90d = (ref_ts - 90 * 86400) if ref_ts is not None else None

    seqs: set[int] = set()
    seqs_30d: set[int] = set()
    seqs_90d: set[int] = set()
    rev_hits: set[int] = set()
    bd: dict[str, int] = defaultdict(int)
    versions_seen: set[str] = set()
    last_version: str | None = None
    osc = 0

    for row in rows:
        seq = int(row["sequence"])
        if seq in bulk_seqs:
            continue
        seqs.add(seq)
        ts = seq_to_ts.get(seq)
        if ts is not None and cutoff_30d is not None and ts >= cutoff_30d:
            seqs_30d.add(seq)
        if ts is not None and cutoff_90d is not None and ts >= cutoff_90d:
            seqs_90d.add(seq)
        if seq in revert_seqs:
            rev_hits.add(seq)
        flags = set(_load(row["flags_json"])) if row["flags_json"] else set()
        if row["is_added"]:
            bd["added"] += 1
        elif row["is_removed"]:
            bd["removed"] += 1
        else:
            if "renamed" in flags:
                bd["renamed"] += 1
            if "moved" in flags:
                bd["moved"] += 1
            if "signature_changed" in flags:
                bd["signature_changed"] += 1
            if "body_changed" in flags or "own_content_changed" in flags:
                bd["body_changed"] += 1
        src_ver = row["src_version_id"]
        dst_ver = row["dst_version_id"]
        if src_ver is not None and not versions_seen:
            versions_seen.add(src_ver)
            last_version = src_ver
        if dst_ver is not None:
            if dst_ver != last_version and dst_ver in versions_seen:
                osc += 1
            versions_seen.add(dst_ver)
            last_version = dst_ver

    churn_total = len(seqs)
    sig_changes = bd.get("signature_changed", 0)
    renames = bd.get("renamed", 0)
    moves = bd.get("moved", 0)
    reverts = len(rev_hits)
    risk_level, risk_reasons = _risk_assessment(
        churn_total, 0.0, sig_changes, osc, reverts, renames, moves,
    )
    return {
        "total_commits": churn_total,
        "commits_30d": len(seqs_30d) if seq_to_ts else None,
        "commits_90d": len(seqs_90d) if seq_to_ts else None,
        "signature_changes": sig_changes,
        "renames": renames,
        "moves": moves,
        "oscillations": osc,
        "revert_commits": reverts,
        "hotspot_percentile": 0.0,
        "hotspot_rank": None,
        "total_touched_entities": None,
        "risk_level": risk_level,
        "risk_reasons": risk_reasons,
    }


def _commit_subject(raw_message: bytes | None) -> str:
    if not raw_message:
        return ""
    text = raw_message.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return text.splitlines()[0].strip()


def _read_verified_source(
    session: IndexSession,
    occ: dict[str, Any],
    blob_cache: dict[tuple[str, bytes], bytes] | None = None,
) -> bytes:
    """Read committed entity source via batched object lookup and verify stored source_digest.

    Avoids per-call full ``git ls-tree -r`` traversals while preserving exact
    cryptographic verification against ``version.source_digest``.
    """
    blob_info = occ["blob"]
    blob_format = blob_info["object_format"]
    blob_digest = bytes.fromhex(blob_info["hex"])
    cache_key = (blob_format, blob_digest)
    data = blob_cache.get(cache_key) if blob_cache is not None else None
    if data is None:
        obj = session._repository.read_object(GitOid(blob_format, blob_digest))
        if obj is None or obj.object_type != "blob":
            raise QueryError("source_unavailable", "Committed source blob is unavailable")
        data = obj.data
        if blob_cache is not None:
            blob_cache[cache_key] = data
    span = occ["span"]
    start_byte = int(span["start_byte"])
    end_byte = int(span["end_byte"])
    if not 0 <= start_byte <= end_byte <= len(data):
        raise QueryError("source_unavailable", "Committed source bounds are invalid")
    raw = data[start_byte:end_byte]
    _, version = session._definition(occ["definition_id"])
    if blake2b(raw, digest_size=32).digest() != version.source_digest:
        raise QueryError("source_unavailable", "Committed bytes disagree with the stored source digest")
    return raw


_GLOBAL_TS_CACHE: OrderedDict[tuple[str, str, int], dict[int, int]] = OrderedDict()
_GLOBAL_TS_CACHE_LOCK = threading.Lock()
_GLOBAL_TS_CACHE_MAX = 64


def _commit_timestamps(
    repo: Repo | None,
    session: IndexSession,
    up_to_seq: int,
) -> dict[int, int]:
    """Map generation sequence -> UNIX commit timestamp via one bounded git log call."""
    if repo is None or up_to_seq < 0:
        return {}
    repo_key = str(getattr(repo, "root", ""))
    global_key = (repo_key, session.generation, up_to_seq)
    if repo_key:
        with _GLOBAL_TS_CACHE_LOCK:
            cached_global = _GLOBAL_TS_CACHE.get(global_key)
            if cached_global is not None:
                _GLOBAL_TS_CACHE.move_to_end(global_key)
                return cached_global
    cache: dict[tuple[str, int], dict[int, int]] | None = getattr(session, "_gita_ts_cache", None)
    cache_key = (session.generation, up_to_seq)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    conn = session._store.connection
    rows = conn.execute(
        "SELECT sequence, commit_digest FROM effective_membership "
        "WHERE generation_id = ? AND sequence <= ? ORDER BY sequence DESC",
        (session.generation, up_to_seq),
    ).fetchall()
    if not rows:
        return {}
    hex_to_seq = {bytes(r["commit_digest"]).hex(): int(r["sequence"]) for r in rows}
    seq_to_ts: dict[int, int] = {}
    committed_repo = getattr(session, "_repository", None)
    if committed_repo is not None and len(rows) <= 200 and getattr(committed_repo, "object_format", None) == "sha1":
        all_ok = True
        for r in rows:
            try:
                obj = committed_repo._fast_read_object(GitOid("sha1", bytes(r["commit_digest"])))
            except Exception:
                obj = None
            if obj is None or obj.object_type != "commit":
                all_ok = False
                break
            ts_val: int | None = None
            for raw_line in obj.data.split(b"\n"):
                if not raw_line:
                    break
                if raw_line.startswith(b"committer "):
                    parts = raw_line.rsplit(b" ", 2)
                    if len(parts) == 3 and parts[1].isdigit():
                        ts_val = int(parts[1])
                    break
            if ts_val is not None:
                seq_to_ts[int(r["sequence"])] = ts_val
        if not all_ok:
            seq_to_ts.clear()

    if not seq_to_ts:
        tip_hex = bytes(rows[0]["commit_digest"]).hex()
        count = len(rows)
        try:
            out = repo.text(
                "log", "--first-parent", "-n", str(count), "--format=%H%x00%ct", tip_hex,
                check=False,
            )
        except GitError:
            return {}
        for line in out.splitlines():
            if "\x00" not in line:
                continue
            sha, ts_str = line.split("\x00", 1)
            seq = hex_to_seq.get(sha)
            if seq is not None and ts_str.isdigit():
                seq_to_ts[seq] = int(ts_str)
    if cache is None:
        cache = {}
        try:
            setattr(session, "_gita_ts_cache", cache)
        except AttributeError:
            pass
    cache[cache_key] = seq_to_ts
    if repo_key and seq_to_ts:
        with _GLOBAL_TS_CACHE_LOCK:
            _GLOBAL_TS_CACHE[global_key] = seq_to_ts
            if len(_GLOBAL_TS_CACHE) > _GLOBAL_TS_CACHE_MAX:
                _GLOBAL_TS_CACHE.popitem(last=False)
    return seq_to_ts


def _iso_date(ts: int | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _parse_since_window(
    session: IndexSession,
    since: str | None,
    at_seq: int,
    seq_to_ts: dict[int, int],
) -> tuple[int, dict[str, Any]]:
    """Resolve ``since`` into an exclusive lower sequence bound ``after_seq`` (>= 0).

    Supported forms:
      - ``None``: all non-anchor indexed commits (``after_seq = 0``)
      - ``"30d"``, ``"12w"``, ``"6m"``, ``"1y"``: relative time window before ``at_seq`` timestamp
      - ``"YYYY-MM-DD"``: ISO UTC calendar date
      - ``"N"`` or ``"N commits"`` or ``"HEAD~N"``: last N indexed commits
      - indexed commit SHA / revision: commits strictly after that revision
    """
    if since is None or not since.strip():
        return 0, {"kind": "all_indexed", "requested": None, "after_sequence": 0}

    spec = since.strip()
    m_count = _COMMIT_COUNT_RE.match(spec) or _HEAD_TILDE_RE.match(spec)
    if m_count:
        n = int(m_count.group(1))
        if n <= 0:
            raise QueryError("invalid_options", "--since commit count must be >= 1")
        after_seq = max(0, at_seq - n)
        return after_seq, {"kind": "commit_count", "requested": spec, "commits": n, "after_sequence": after_seq}

    m_rel = _REL_WINDOW_RE.match(spec)
    if m_rel:
        amount = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        if amount <= 0:
            raise QueryError("invalid_options", "--since duration must be positive")
        days = {"d": 1, "w": 7, "m": 30, "y": 365}[unit] * amount
        ref_ts = seq_to_ts.get(at_seq)
        if ref_ts is None:
            return 0, {"kind": "duration_fallback_all", "requested": spec, "days": days, "after_sequence": 0}
        cutoff_ts = ref_ts - days * 86400
        # Include every sequence s > 0 whose timestamp >= cutoff_ts
        matching = [s for s, ts in seq_to_ts.items() if 0 < s <= at_seq and ts >= cutoff_ts]
        after_seq = (min(matching) - 1) if matching else at_seq
        return after_seq, {
            "kind": "duration",
            "requested": spec,
            "days": days,
            "cutoff_date": _iso_date(cutoff_ts),
            "after_sequence": after_seq,
        }

    m_date = _ISO_DATE_RE.match(spec)
    if m_date:
        try:
            dt = datetime(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)), tzinfo=timezone.utc)
        except ValueError as error:
            raise QueryError("invalid_options", f"Invalid ISO date for --since: {spec}") from error
        cutoff_ts = int(dt.timestamp())
        matching = [s for s, ts in seq_to_ts.items() if 0 < s <= at_seq and ts >= cutoff_ts]
        after_seq = (min(matching) - 1) if matching else at_seq
        return after_seq, {
            "kind": "date",
            "requested": spec,
            "cutoff_date": spec,
            "after_sequence": after_seq,
        }

    # Try resolving as an indexed commit SHA / revision
    try:
        _, rev_seq = session._at(spec)
    except (QueryError, GitObjectError) as error:
        raise QueryError(
            "invalid_options",
            f"Unsupported --since value {spec!r}; use e.g. '30d', '90d', '2025-01-01', '50', or an indexed commit",
        ) from error
    if rev_seq > at_seq:
        raise QueryError("invalid_options", "--since revision is newer than --at")
    return rev_seq, {"kind": "revision", "requested": spec, "after_sequence": rev_seq}


def _collect_churn_stats(
    session: IndexSession,
    *,
    after_seq: int,
    at_seq: int,
    max_commit_entities: int,
    seq_to_ts: dict[int, int],
) -> dict[str, Any]:
    """Aggregate per-entity churn, breakdown, oscillation, and recency in one SQL scan."""
    cache: dict[tuple[str, int, int, int], dict[str, Any]] | None = getattr(session, "_gita_churn_cache", None)
    cache_key = (session.generation, after_seq, at_seq, max_commit_entities)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    conn = session._store.connection
    # Preload revert-commit sequences once per commit (O(commits), not O(events)).
    revert_seqs: set[int] = set()
    msg_rows = conn.execute(
        """
        SELECT em.sequence, co.message
        FROM effective_membership em
        JOIN commit_object co
          ON co.object_format = em.commit_format AND co.digest = em.commit_digest
        WHERE em.generation_id = ? AND em.sequence > ? AND em.sequence <= ?
        """,
        (session.generation, after_seq, at_seq),
    ).fetchall()
    for mr in msg_rows:
        if _REVERT_RE.search(_commit_subject(mr["message"])):
            revert_seqs.add(int(mr["sequence"]))

    cursor = conn.execute(
        """
        SELECT ge.sequence,
               e.eid,
               e.flags_json,
               e.source IS NULL AS is_added,
               e.destination IS NULL AS is_removed,
               COALESCE(o_dst.path, o_src.path) AS path,
               COALESCE(d_dst.names_json, d_src.names_json) AS names_json,
               COALESCE(d_dst.kind, d_src.kind) AS kind,
               COALESCE(d_dst.synthetic_root, d_src.synthetic_root) AS synth,
               d_src.version_id AS src_version_id,
               d_dst.version_id AS dst_version_id
        FROM generation_ancestor ga
        CROSS JOIN generation_event ge ON ge.generation_id = ga.ancestor_id
        CROSS JOIN event e ON e.id = ge.event_id
        LEFT JOIN occurrence o_dst ON o_dst.id = e.destination
        LEFT JOIN definition d_dst ON d_dst.id = o_dst.definition_id
        LEFT JOIN occurrence o_src ON o_src.id = e.source
        LEFT JOIN definition d_src ON d_src.id = o_src.definition_id
        WHERE ga.generation_id = ?
          AND ge.sequence > ?
          AND ge.sequence <= ?
          AND (e.material = 1 OR (ge.sequence > 0 AND (e.source IS NULL OR e.destination IS NULL)))
        ORDER BY ge.sequence ASC
        """,
        (session.generation, after_seq, at_seq),
    )

    seq_events: dict[int, list[tuple[str, set[str], bool, bool, str | None, str | None, str, tuple[str, ...], str, str, bool]]] = defaultdict(list)
    seq_eids: dict[int, set[str]] = defaultdict(set)
    try:
        for row in cursor.fetchall():
            if row["synth"]:
                continue
            names = tuple(_load(row["names_json"])) if row["names_json"] else ()
            if coupling._is_ephemeral_name(names):
                continue
            seq = int(row["sequence"])
            eid = row["eid"]
            flags = set(_load(row["flags_json"])) if row["flags_json"] else set()
            is_revert = seq in revert_seqs
            seq_eids[seq].add(eid)
            seq_events[seq].append((
                eid,
                flags,
                bool(row["is_added"]),
                bool(row["is_removed"]),
                row["src_version_id"],
                row["dst_version_id"],
                coupling._decode_path(row["path"]),
                names,
                row["kind"] or "",
                "",
                is_revert,
            ))
    finally:
        cursor.close()

    bulk_seqs = {seq for seq, eids in seq_eids.items() if len(eids) > max_commit_entities}
    ref_ts = seq_to_ts.get(at_seq)
    cutoff_30d = (ref_ts - 30 * 86400) if ref_ts is not None else None
    cutoff_90d = (ref_ts - 90 * 86400) if ref_ts is not None else None

    per_eid: dict[str, dict[str, Any]] = {}
    fallback_meta: dict[str, coupling._EntityMeta] = {}

    for seq in sorted(seq_events):
        if seq in bulk_seqs:
            continue
        ts = seq_to_ts.get(seq)
        weight = coupling._recency_weight(at_seq, seq)
        for eid, flags, is_added, is_removed, src_ver, dst_ver, path, names, kind, lang, is_revert in seq_events[seq]:
            rec = per_eid.get(eid)
            if rec is None:
                rec = {
                    "seqs": set(),
                    "seqs_30d": set(),
                    "seqs_90d": set(),
                    "revert_seqs": set(),
                    "recency_weight": 0.0,
                    "breakdown": defaultdict(int),
                    "versions_seen": set(),
                    "last_version": None,
                    "oscillations": 0,
                    "last_seq": seq,
                }
                per_eid[eid] = rec

            if seq not in rec["seqs"]:
                rec["seqs"].add(seq)
                rec["recency_weight"] += weight
                if cutoff_30d is not None and ts is not None and ts >= cutoff_30d:
                    rec["seqs_30d"].add(seq)
                if cutoff_90d is not None and ts is not None and ts >= cutoff_90d:
                    rec["seqs_90d"].add(seq)
                if is_revert:
                    rec["revert_seqs"].add(seq)

            if seq > rec["last_seq"]:
                rec["last_seq"] = seq

            if is_added:
                rec["breakdown"]["added"] += 1
            elif is_removed:
                rec["breakdown"]["removed"] += 1
            else:
                if "renamed" in flags:
                    rec["breakdown"]["renamed"] += 1
                if "moved" in flags:
                    rec["breakdown"]["moved"] += 1
                if "signature_changed" in flags:
                    rec["breakdown"]["signature_changed"] += 1
                if "body_changed" in flags or "own_content_changed" in flags:
                    rec["breakdown"]["body_changed"] += 1

            # Structural oscillation: seed initial source version so returning to pre-window/anchor AST counts.
            if src_ver is not None and not rec["versions_seen"]:
                rec["versions_seen"].add(src_ver)
                rec["last_version"] = src_ver
            if dst_ver is not None:
                if dst_ver != rec["last_version"] and dst_ver in rec["versions_seen"]:
                    rec["oscillations"] += 1
                rec["versions_seen"].add(dst_ver)
                rec["last_version"] = dst_ver

            fallback_meta[eid] = coupling._EntityMeta(
                eid=eid, path=path, names=names, kind=kind, language=lang, live=False,
            )

    result = {
        "per_eid": per_eid,
        "fallback_meta": fallback_meta,
        "bulk_seqs": bulk_seqs,
        "eligible_commits_with_changes": len(seq_events) - len(bulk_seqs),
    }
    if cache is None:
        cache = {}
        try:
            setattr(session, "_gita_churn_cache", cache)
        except AttributeError:
            pass
    cache[cache_key] = result
    return result


def _hotspot_score(rec: dict[str, Any]) -> float:
    churn = len(rec["seqs"])
    sig_changes = rec["breakdown"].get("signature_changed", 0)
    osc = rec["oscillations"] + len(rec["revert_seqs"])
    return round(rec["recency_weight"] + 0.35 * churn + 0.5 * sig_changes + 1.0 * osc, 4)


def _percentiles(per_eid: dict[str, dict[str, Any]]) -> tuple[dict[str, float], dict[str, int]]:
    """Compute exact 0-100 hotspot percentile and 1-based rank for every touched EID."""
    if not per_eid:
        return {}, {}
    ordered = sorted(
        per_eid.keys(),
        key=lambda eid: (-len(per_eid[eid]["seqs"]), -_hotspot_score(per_eid[eid]), eid),
    )
    total = len(ordered)
    ranks: dict[str, int] = {}
    pcts: dict[str, float] = {}
    if total == 1:
        eid = ordered[0]
        ranks[eid] = 1
        pcts[eid] = 100.0
        return pcts, ranks
    # Compute percentile by churn_count (fraction of entities with <= this churn)
    churn_counts = [len(per_eid[eid]["seqs"]) for eid in ordered]
    for idx, eid in enumerate(ordered):
        ranks[eid] = idx + 1
        c = churn_counts[idx]
        at_or_below = sum(1 for x in churn_counts if x <= c)
        pcts[eid] = round(100.0 * at_or_below / total, 1)
    return pcts, ranks


def _risk_assessment(
    churn: int,
    percentile: float,
    sig_changes: int,
    oscillations: int,
    revert_commits: int,
    renames: int,
    moves: int,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if churn >= 5 or (churn >= 3 and percentile >= 90.0):
        reasons.append(f"high churn ({churn} commits, P{percentile:.0f})")
    elif churn >= 3 or (churn >= 2 and percentile >= 75.0):
        reasons.append(f"moderate churn ({churn} commits, P{percentile:.0f})")
    if sig_changes > 0:
        reasons.append(f"{sig_changes} signature change{'s' if sig_changes != 1 else ''}")
    if oscillations > 0:
        reasons.append(f"{oscillations} structural oscillation{'s' if oscillations != 1 else ''}")
    if revert_commits > 0:
        reasons.append(f"{revert_commits} revert commit{'s' if revert_commits != 1 else ''}")
    if renames + moves > 0:
        reasons.append(f"{renames + moves} rename/move event{'s' if (renames + moves) != 1 else ''}")

    if oscillations > 0 or revert_commits > 0 or churn >= 6 or (churn >= 4 and sig_changes >= 2):
        level = "high"
    elif churn >= 3 or sig_changes >= 1 or (churn >= 2 and percentile >= 80.0):
        level = "medium"
    else:
        level = "low"
    return level, reasons


def hotspots(
    session: IndexSession,
    *,
    repo: Repo | None = None,
    at: GitOid | str | None = None,
    since: str | None = None,
    limit: int = DEFAULT_HOTSPOTS_LIMIT,
    path_filter: str | None = None,
    category: str | None = None,
    include_removed: bool = False,
    max_commit_entities: int = coupling.DEFAULT_MAX_COMMIT_ENTITIES,
) -> dict[str, Any]:
    """Rank high-churn, fragile entities across the indexed generation."""
    IndexSession._limit(limit)
    if type(max_commit_entities) is not int or max_commit_entities < 2:
        raise QueryError("invalid_options", "max_commit_entities must be an integer >= 2")
    if category is not None and category not in _VALID_CATEGORIES:
        raise QueryError(
            "invalid_options",
            f"category must be one of {sorted(_VALID_CATEGORIES)}",
        )

    with session._reading():
        _, at_seq = session._at(at)
        seq_to_ts = _commit_timestamps(repo, session, at_seq)
        after_seq, window_info = _parse_since_window(session, since, at_seq, seq_to_ts)
        commits_in_window = max(0, at_seq - after_seq)

        stats = _collect_churn_stats(
            session,
            after_seq=after_seq,
            at_seq=at_seq,
            max_commit_entities=max_commit_entities,
            seq_to_ts=seq_to_ts,
        )
        per_eid: dict[str, dict[str, Any]] = stats["per_eid"]
        fallback_meta: dict[str, coupling._EntityMeta] = stats["fallback_meta"]
        bulk_seqs: set[int] = stats["bulk_seqs"]

        pcts, ranks = _percentiles(per_eid)
        live_meta = coupling._resolve_live_metadata(session, set(per_eid.keys()), at_seq, fallback_meta)

        needle = path_filter.lower() if path_filter else None
        ranked: list[tuple[tuple, dict[str, Any]]] = []
        last_seqs_needed: set[int] = set()

        for eid, rec in per_eid.items():
            meta = live_meta.get(eid)
            if meta is None:
                continue
            if not include_removed and not meta.live:
                continue
            if category is not None and meta.category != category:
                continue
            if needle is not None and needle not in meta.path.lower() and needle not in meta.locator.lower():
                continue

            churn = len(rec["seqs"])
            score = _hotspot_score(rec)
            pct = pcts.get(eid, 0.0)
            rank = ranks.get(eid, 0)
            bd = dict(rec["breakdown"])
            sig_changes = bd.get("signature_changed", 0)
            osc = rec["oscillations"]
            reverts = len(rec["revert_seqs"])
            risk_level, risk_reasons = _risk_assessment(
                churn, pct, sig_changes, osc, reverts,
                bd.get("renamed", 0), bd.get("moved", 0),
            )
            last_seqs_needed.add(rec["last_seq"])

            item: dict[str, Any] = {
                "eid": eid,
                "locator": meta.locator,
                "path": meta.path,
                "names": list(meta.names),
                "entity_kind": meta.kind,
                "category": meta.category,
                "language": meta.language,
                "live": meta.live,
                "churn_count": churn,
                "commits_30d": len(rec["seqs_30d"]) if seq_to_ts else None,
                "commits_90d": len(rec["seqs_90d"]) if seq_to_ts else None,
                "hotspot_score": score,
                "hotspot_percentile": pct,
                "hotspot_rank": rank,
                "oscillations": osc,
                "revert_commits": reverts,
                "risk_level": risk_level,
                "risk_reasons": risk_reasons,
                "breakdown": {
                    "body_changed": bd.get("body_changed", 0),
                    "signature_changed": sig_changes,
                    "renamed": bd.get("renamed", 0),
                    "moved": bd.get("moved", 0),
                    "added": bd.get("added", 0),
                    "removed": bd.get("removed", 0),
                },
                "_last_seq": rec["last_seq"],
            }
            if meta.span is not None:
                item["span"] = meta.span
            ranked.append(((-churn, -score, meta.locator, eid), item))

        ranked.sort(key=lambda pair: pair[0])
        total = len(ranked)
        shown_items = [item for _, item in ranked[:limit]]
        shown_last_seqs = {item["_last_seq"] for item in shown_items}
        seq_to_sha = coupling._sequence_commits(session, shown_last_seqs)
        for item in shown_items:
            lseq = item.pop("_last_seq")
            item["last_commit"] = seq_to_sha.get(lseq)
            item["last_date"] = _iso_date(seq_to_ts.get(lseq))

        return {
            "status": "ok",
            "analysis": {
                "kind": "entity_churn_hotspots",
                "window": window_info,
                "commits_analyzed": commits_in_window,
                "excluded_bulk_commits": len(bulk_seqs),
                "max_commit_entities": max_commit_entities,
                "total_touched_entities": len(per_eid),
                "timestamps_available": bool(seq_to_ts),
            },
            "results": shown_items,
            "page": {"shown": len(shown_items), "total": total, "next_cursor": None},
            "omitted": {"count": max(0, total - len(shown_items)), "count_known": True},
        }


def _unified_patch(
    before_text: str,
    after_text: str,
    label_a: str,
    label_b: str,
    *,
    max_lines: int = DEFAULT_MAX_PATCH_LINES,
) -> tuple[str, bool]:
    lines = list(difflib.unified_diff(
        before_text.splitlines(keepends=True),
        after_text.splitlines(keepends=True),
        fromfile=label_a,
        tofile=label_b,
        n=2,
    ))
    if not lines:
        return "", False
    truncated = len(lines) > max_lines
    body = "".join(lines[:max_lines])
    if truncated:
        body += f"... ({len(lines) - max_lines} more patch lines omitted)\n"
    return body, truncated


def _truncate_lines(text: str, max_lines: int) -> tuple[str, int, int, bool]:
    lines = text.splitlines(keepends=True)
    total = len(lines)
    if total <= max_lines:
        return text, total, total, False
    shown = "".join(lines[:max_lines])
    return shown, max_lines, total, True


def _recent_material_history(
    session: IndexSession,
    eid: str,
    *,
    at_seq: int,
    history_limit: int,
    include_patches: bool,
    max_patch_lines: int,
    seq_to_ts: dict[int, int],
) -> tuple[list[dict[str, Any]], int, int]:
    """Fetch last ``history_limit`` material events (plus any candidate leads) for ``eid``."""
    conn = session._store.connection
    rows = conn.execute(
        """
        SELECT ge.sequence, e.id AS event_id, e.material, co.message AS commit_message
        FROM event e
        CROSS JOIN generation_event ge ON ge.event_id = e.id
        CROSS JOIN generation_ancestor ga ON ga.ancestor_id = ge.generation_id
        LEFT JOIN commit_object co
               ON co.object_format = e.commit_format AND co.digest = e.commit_digest
        WHERE ga.generation_id = ?
          AND e.context_id = ?
          AND e.eid = ?
          AND ge.sequence <= ?
        ORDER BY ge.sequence DESC, e.id DESC
        """,
        (session.generation, session.context.id, eid, at_seq),
    ).fetchall()

    total_events = len(rows)
    material_rows = [r for r in rows if r["material"]]
    total_material = len(material_rows)

    # Include material events first; also preserve post-anchor (seq > 0) boundary
    # events (observed births / lineage_gap departures) and candidate leads.
    selected_rows = list(material_rows[:history_limit])
    selected_ids = {r["event_id"] for r in selected_rows}
    if len(selected_rows) < history_limit:
        for r in rows:
            if r["event_id"] in selected_ids or int(r["sequence"]) == 0:
                continue
            selected_rows.append(r)
            selected_ids.add(r["event_id"])
            if len(selected_rows) >= history_limit:
                break
    selected_rows.sort(key=lambda r: (-int(r["sequence"]), r["event_id"]))

    events_out: list[dict[str, Any]] = []
    blob_cache: dict[tuple[str, bytes], bytes] = {}
    for row in selected_rows:
        seq = int(row["sequence"])
        ev = session._event_json(row["event_id"], seq)
        is_shallow_lifecycle = seq > 0 and (ev.get("source") is None or ev.get("destination") is None)
        if not ev["material"] and not ev.get("candidates") and not is_shallow_lifecycle:
            continue
        commit_hex = ev["commit"]["hex"]
        src_occ = ev.get("source")
        dst_occ = ev.get("destination")
        flags = ev.get("flags") or []
        if dst_occ is None:
            change_kind = "removed"
        elif src_occ is None:
            change_kind = "added" if ev["material"] else "observed"
        elif "renamed" in flags:
            change_kind = "renamed"
        elif "moved" in flags:
            change_kind = "moved"
        elif "signature_changed" in flags:
            change_kind = "signature_changed"
        else:
            change_kind = "body_changed"

        entry: dict[str, Any] = {
            "commit": commit_hex,
            "short_commit": commit_hex[:8],
            "date": _iso_date(seq_to_ts.get(seq)),
            "subject": _commit_subject(row["commit_message"]),
            "change_kind": change_kind,
            "flags": flags,
            "material": bool(ev["material"]),
        }
        if src_occ is not None:
            entry["before_locator"] = coupling._format_locator(src_occ["path"], src_occ["names"])
        if dst_occ is not None:
            entry["after_locator"] = coupling._format_locator(dst_occ["path"], dst_occ["names"])
        if ev.get("origin"):
            entry["origin"] = ev["origin"]
        if ev.get("candidates"):
            entry["candidates"] = [
                {
                    "direction": c["direction"],
                    "status": c["status"],
                    "method": c["method"],
                    "reason": c["reason"],
                    "similarity": c["similarity"],
                    "eid": c["eid"],
                    "locator": coupling._format_locator(c["occurrence"]["path"], c["occurrence"]["names"]),
                }
                for c in ev["candidates"][:3]
            ]

        if include_patches and src_occ is not None and dst_occ is not None and ev["material"]:
            try:
                before_raw = _read_verified_source(session, src_occ, blob_cache)
                after_raw = _read_verified_source(session, dst_occ, blob_cache)
                before_text = before_raw.decode("utf-8", errors="strict")
                after_text = after_raw.decode("utf-8", errors="strict")
                patch_text, patch_trunc = _unified_patch(
                    before_text,
                    after_text,
                    f"a/{src_occ['path']}",
                    f"b/{dst_occ['path']}",
                    max_lines=max_patch_lines,
                )
                if patch_text:
                    entry["patch"] = patch_text
                    if patch_trunc:
                        entry["patch_truncated"] = True
            except (QueryError, UnicodeDecodeError, GitObjectError):
                entry["patch_status"] = "unavailable"
        events_out.append(entry)

    return events_out, total_material, total_events


def _aggregated_container_history(
    session: IndexSession,
    path_str: str,
    container_names: tuple[str, ...],
    kind: str,
    *,
    at_seq: int,
    history_limit: int,
    include_patches: bool,
    max_patch_lines: int,
    seq_to_ts: dict[int, int],
) -> tuple[list[dict[str, Any]], int, dict[str, Any] | None]:
    """Aggregate indexed descendant/file commits when a module or container has 0 direct commits.

    Strictly operates on committed index tables at ``0 < seq <= at_seq`` (zero future leakage).
    """
    if at_seq <= 0:
        return [], 0, None
    conn = session._store.connection
    path_bytes = path_str.encode("utf-8", errors="strict")

    # O(log N) via file_state_path index to find all commits touching this file up to at_seq.
    fs_rows = conn.execute(
        """
        SELECT DISTINCT fs.from_seq
        FROM generation_ancestor ga
        JOIN file_state fs ON fs.generation_id = ga.ancestor_id
        WHERE ga.generation_id = ?
          AND fs.path = ?
          AND fs.from_seq > 0
          AND fs.from_seq <= ?
        ORDER BY fs.from_seq DESC
        """,
        (session.generation, path_bytes, at_seq),
    ).fetchall()
    file_seqs = [int(r["from_seq"]) for r in fs_rows]
    if not file_seqs:
        return [], 0, None

    is_file_scope = kind in ("module", "file") or container_names in ((), ("<module>",))
    ph = ",".join("?" for _ in file_seqs)
    ev_rows = conn.execute(
        f"""
        SELECT ge.sequence, e.id AS event_id, e.flags_json, e.material,
               e.source IS NULL AS is_added,
               e.destination IS NULL AS is_removed,
               COALESCE(d_dst.names_json, d_src.names_json) AS names_json,
               COALESCE(d_dst.synthetic_root, d_src.synthetic_root, 0) AS synth,
               co.message AS commit_message
        FROM generation_ancestor ga
        JOIN generation_event ge ON ge.generation_id = ga.ancestor_id
        JOIN event e ON e.id = ge.event_id
        LEFT JOIN occurrence o_dst ON o_dst.id = e.destination
        LEFT JOIN definition d_dst ON d_dst.id = o_dst.definition_id
        LEFT JOIN occurrence o_src ON o_src.id = e.source
        LEFT JOIN definition d_src ON d_src.id = o_src.definition_id
        LEFT JOIN commit_object co
               ON co.object_format = e.commit_format AND co.digest = e.commit_digest
        WHERE ga.generation_id = ?
          AND e.context_id = ?
          AND ge.sequence IN ({ph})
          AND (e.material = 1 OR e.flags_json LIKE '%"descendant_changed"%')
          AND COALESCE(o_dst.path, o_src.path) = ?
        ORDER BY ge.sequence DESC, e.material DESC, e.id DESC
        """,
        (session.generation, session.context.id, *file_seqs, path_bytes),
    ).fetchall()

    by_seq: dict[int, list[Any]] = defaultdict(list)
    desc_only_by_seq: dict[int, list[Any]] = defaultdict(list)
    for row in ev_rows:
        if row["synth"]:
            continue
        row_names = tuple(_load(row["names_json"])) if row["names_json"] else ()
        if not is_file_scope:
            if len(row_names) < len(container_names) or row_names[: len(container_names)] != container_names:
                continue
        if row["material"]:
            by_seq[int(row["sequence"])].append((row, row_names))
        elif row_names == container_names:
            desc_only_by_seq[int(row["sequence"])].append((row, row_names))
    for seq, items in desc_only_by_seq.items():
        if seq not in by_seq:
            by_seq[seq].extend(items)

    now_ts = seq_to_ts.get(at_seq)
    cutoff_30 = (now_ts - 30 * 86400) if now_ts is not None else None
    cutoff_90 = (now_ts - 90 * 86400) if now_ts is not None else None

    if by_seq:
        sorted_seqs = sorted(by_seq.keys(), reverse=True)
        total_commits = len(sorted_seqs)
        sig_changes = 0
        renames = 0
        moves = 0
        revert_seqs: set[int] = set()
        seqs_30d: set[int] = set()
        seqs_90d: set[int] = set()
        for seq in sorted_seqs:
            ts = seq_to_ts.get(seq)
            if ts is not None:
                if cutoff_30 is not None and ts >= cutoff_30:
                    seqs_30d.add(seq)
                if cutoff_90 is not None and ts >= cutoff_90:
                    seqs_90d.add(seq)
            for row, _ in by_seq[seq]:
                flags = set(_load(row["flags_json"])) if row["flags_json"] else set()
                if "signature_changed" in flags:
                    sig_changes += 1
                if "renamed" in flags:
                    renames += 1
                if "moved" in flags:
                    moves += 1
                if _REVERT_RE.search(_commit_subject(row["commit_message"])):
                    revert_seqs.add(seq)

        events_out: list[dict[str, Any]] = []
        blob_cache: dict[tuple[str, bytes], bytes] = {}
        for seq in sorted_seqs[:history_limit]:
            items = by_seq[seq]
            primary_row, _ = items[0]
            ev = session._event_json(primary_row["event_id"], seq)
            commit_hex = ev["commit"]["hex"]
            src_occ = ev.get("source")
            dst_occ = ev.get("destination")
            flags = ev.get("flags") or []
            if dst_occ is None:
                change_kind = "removed"
            elif src_occ is None:
                change_kind = "added"
            elif "renamed" in flags:
                change_kind = "renamed"
            elif "moved" in flags:
                change_kind = "moved"
            elif "signature_changed" in flags:
                change_kind = "signature_changed"
            elif "descendant_changed" in flags and not primary_row["material"]:
                change_kind = "descendant_changed"
            else:
                change_kind = "body_changed"

            affected = list(dict.fromkeys(
                "::".join(rn) for _, rn in items if rn and rn != container_names
            ))[:4]
            entry: dict[str, Any] = {
                "commit": commit_hex,
                "short_commit": commit_hex[:8],
                "date": _iso_date(seq_to_ts.get(seq)),
                "subject": _commit_subject(primary_row["commit_message"]),
                "change_kind": change_kind,
                "flags": flags,
                "material": True,
            }
            if affected:
                entry["affected_entities"] = affected
            if include_patches and src_occ is not None and dst_occ is not None:
                try:
                    before_text = _read_verified_source(session, src_occ, blob_cache).decode("utf-8", errors="strict")
                    after_text = _read_verified_source(session, dst_occ, blob_cache).decode("utf-8", errors="strict")
                    patch_text, patch_trunc = _unified_patch(
                        before_text,
                        after_text,
                        f"a/{src_occ['path']}",
                        f"b/{dst_occ['path']}",
                        max_lines=max_patch_lines,
                    )
                    if patch_text:
                        entry["patch"] = patch_text
                        if patch_trunc:
                            entry["patch_truncated"] = True
                except (QueryError, UnicodeDecodeError, GitObjectError):
                    pass
            events_out.append(entry)

        risk_level, risk_reasons = _risk_assessment(
            total_commits, 0.0, sig_changes, 0, len(revert_seqs), renames, moves,
        )
        churn_out = {
            "total_commits": total_commits,
            "commits_30d": len(seqs_30d) if seq_to_ts else None,
            "commits_90d": len(seqs_90d) if seq_to_ts else None,
            "signature_changes": sig_changes,
            "renames": renames,
            "moves": moves,
            "oscillations": 0,
            "revert_commits": len(revert_seqs),
            "hotspot_percentile": 0.0,
            "hotspot_rank": None,
            "total_touched_entities": 0,
            "risk_level": risk_level,
            "risk_reasons": risk_reasons,
            "aggregated_from": "file_children" if is_file_scope else "container_children",
        }
        return events_out, total_commits, churn_out

    # File-level commit fallback (strictly indexed file_state + effective_membership)
    if not is_file_scope:
        return [], 0, None
    meta_rows = conn.execute(
        f"""
        SELECT em.sequence, em.commit_digest, co.message AS commit_message
        FROM effective_membership em
        LEFT JOIN commit_object co
               ON co.object_format = em.commit_format AND co.digest = em.commit_digest
        WHERE em.generation_id = ?
          AND em.sequence IN ({ph})
        ORDER BY em.sequence DESC
        """,
        (session.generation, *file_seqs),
    ).fetchall()
    if not meta_rows:
        return [], 0, None

    total_commits = len(meta_rows)
    revert_count = 0
    seqs_30d_f = 0
    seqs_90d_f = 0
    events_out = []
    for row in meta_rows:
        seq = int(row["sequence"])
        subj = _commit_subject(row["commit_message"])
        if _REVERT_RE.search(subj):
            revert_count += 1
        ts = seq_to_ts.get(seq)
        if ts is not None:
            if cutoff_30 is not None and ts >= cutoff_30:
                seqs_30d_f += 1
            if cutoff_90 is not None and ts >= cutoff_90:
                seqs_90d_f += 1
        if len(events_out) < history_limit:
            commit_hex = bytes(row["commit_digest"]).hex()
            events_out.append({
                "commit": commit_hex,
                "short_commit": commit_hex[:8],
                "date": _iso_date(ts),
                "subject": subj,
                "change_kind": "file_modified",
                "flags": [],
                "material": True,
            })

    risk_level, risk_reasons = _risk_assessment(
        total_commits, 0.0, 0, 0, revert_count, 0, 0,
    )
    churn_out = {
        "total_commits": total_commits,
        "commits_30d": seqs_30d_f if seq_to_ts else None,
        "commits_90d": seqs_90d_f if seq_to_ts else None,
        "signature_changes": 0,
        "renames": 0,
        "moves": 0,
        "oscillations": 0,
        "revert_commits": revert_count,
        "hotspot_percentile": 0.0,
        "hotspot_rank": None,
        "total_touched_entities": 0,
        "risk_level": risk_level,
        "risk_reasons": risk_reasons,
        "aggregated_from": "file_commits",
    }
    return events_out, total_commits, churn_out


def _file_level_coupled_items(
    session: IndexSession,
    path_str: str,
    at_seq: int,
    *,
    related_limit: int,
) -> list[dict[str, Any]]:
    """Indexed file_state co-change fallback for context_pack when entity co-change is empty."""
    if at_seq <= 0 or not path_str:
        return []
    fc_items, _, _, _ = coupling._file_level_co_change_fallback(
        session,
        {path_str},
        at_seq,
        at_seq,
        min_confidence=0.2,
        limit=related_limit,
    )
    out: list[dict[str, Any]] = []
    for item in fc_items[:related_limit]:
        triggers = item.get("triggers") or []
        commits = [c[:8] for c in (triggers[0].get("commits") or [])[:3]] if triggers else []
        out.append({
            "eid": None,
            "locator": item["locator"],
            "category": item["category"],
            "language": item.get("language", ""),
            "co_change_count": item["co_change_count"],
            "support_a": item["support"],
            "confidence": item["confidence"],
            "recency_score": item["recency_score"],
            "cross_file": True,
            "cross_language": False,
            "commits": commits,
        })
    return out


def _file_context_fallback(
    repo: Repo,
    committed: CommittedRepo,
    session: IndexSession,
    path_str: str,
    *,
    at: GitOid | str | None,
    at_seq: int,
    history_limit: int,
    related_limit: int,
    include_source: bool,
    include_patches: bool,
    include_worktree: bool,
    max_source_lines: int,
    max_patch_lines: int,
    budget: int,
) -> dict[str, Any] | None:
    """Return an indexed file-level context pack when a plain file path is live in file_state."""
    norm_path = path_str.strip().replace("\\", "/").lstrip("./")
    if not norm_path or "::" in norm_path:
        return None
    row = session._store.connection.execute(
        """
        SELECT id, status, blob_format, blob_digest
        FROM effective_file_state
        WHERE generation_id = ?
          AND path = ?
          AND from_seq <= ?
          AND (to_seq IS NULL OR to_seq >= ?)
        ORDER BY from_seq DESC
        LIMIT 1
        """,
        (session.generation, norm_path.encode("utf-8", errors="strict"), at_seq, at_seq),
    ).fetchone()
    if row is None:
        return None

    source_block: dict[str, Any] | None = None
    total_lines = 0
    if include_source and row["blob_format"] and row["blob_digest"]:
        try:
            blob_oid = GitOid(row["blob_format"], bytes(row["blob_digest"]))
            raw = committed.blob(blob_oid)
            text = raw.decode("utf-8", errors="strict")
            shown_text, lines_shown, total_lines, truncated = _truncate_lines(text, max_source_lines)
            source_block = {
                "content": shown_text,
                "encoding": "utf-8",
                "byte_length": len(raw),
                "lines_shown": lines_shown,
                "total_lines": total_lines,
                "truncated": truncated,
            }
        except (QueryError, UnicodeDecodeError, GitObjectError):
            source_block = {"status": "unavailable"}

    seq_to_ts = _commit_timestamps(repo, session, at_seq)
    recent_events, total_material, agg_churn = _aggregated_container_history(
        session,
        norm_path,
        (),
        "file",
        at_seq=at_seq,
        history_limit=history_limit,
        include_patches=include_patches,
        max_patch_lines=max_patch_lines,
        seq_to_ts=seq_to_ts,
    )
    churn_block = agg_churn or {
        "total_commits": 0,
        "commits_30d": 0 if seq_to_ts else None,
        "commits_90d": 0 if seq_to_ts else None,
        "signature_changes": 0,
        "renames": 0,
        "moves": 0,
        "oscillations": 0,
        "revert_commits": 0,
        "hotspot_percentile": 0.0,
        "hotspot_rank": None,
        "total_touched_entities": 0,
        "risk_level": "low",
        "risk_reasons": [],
    }
    coupled_items = _file_level_coupled_items(session, norm_path, at_seq, related_limit=related_limit)
    coupled_tests = [
        {
            "locator": c["locator"],
            "co_change_count": c["co_change_count"],
            "support_a": c["support_a"],
            "confidence": c["confidence"],
        }
        for c in coupled_items
        if c["category"] == "test"
    ]

    identity: dict[str, Any] = {
        "eid": None,
        "locator": norm_path,
        "path": norm_path,
        "names": [],
        "kind": "file",
        "category": coupling.classify_category(norm_path, "file"),
        "language": "",
        "lifecycle": "present",
        "occurrence_id": None,
        "span": {"start_line": 1, "end_line": max(1, total_lines)},
    }
    pack: dict[str, Any] = {
        "identity": identity,
        "worktree": {"status": "out_of_scope"},
        "churn": churn_block,
        "recent_history": {
            "shown": len(recent_events),
            "total_material_events": total_material,
            "total_events": total_material,
            "events": recent_events,
        },
        "coupled": coupled_items,
        "coupled_tests": coupled_tests,
        "coupling_analysis": {"kind": "file_co_change"},
    }
    if source_block is not None:
        pack["source"] = source_block
    pack = _fit_context_budget(pack, budget)
    return {
        "status": "unique",
        "working_tree": "included" if (include_worktree and at is None) else "out_of_scope",
        "results": [pack],
        "page": {"shown": 1, "total": 1, "next_cursor": None},
        "omitted": {"count": 0, "count_known": True},
    }


def _fit_context_budget(pack: dict[str, Any], budget: int) -> dict[str, Any]:
    """Progressively trim verbose fields (older patches, long source, coupled tail) to fit ``budget``."""
    trimmed: list[str] = []

    def _tokens() -> int:
        import json
        return count_tokens(json.dumps(pack, ensure_ascii=False, separators=(",", ":")))

    if _tokens() <= budget:
        pack["budget"] = {"limit": budget, "estimated_tokens": _tokens(), "trimmed": trimmed}
        return pack

    # 1. Drop patches from oldest events first
    events = pack.get("recent_history", {}).get("events") or []
    for ev in reversed(events):
        if "patch" in ev:
            ev.pop("patch", None)
            ev.pop("patch_truncated", None)
            ev["patch_status"] = "omitted_budget"
            if "older_patches" not in trimmed:
                trimmed.append("older_patches")
            if _tokens() <= budget:
                pack["budget"] = {"limit": budget, "estimated_tokens": _tokens(), "trimmed": trimmed}
                return pack

    # 2. Trim worktree patch if present
    wt = pack.get("worktree")
    if isinstance(wt, dict) and "patch" in wt:
        wt.pop("patch", None)
        wt.pop("patch_truncated", None)
        wt["patch_status"] = "omitted_budget"
        src_blk = pack.get("source")
        if isinstance(src_blk, dict) and "note" in src_blk:
            src_blk["note"] = "Committed HEAD source; working tree has uncommitted edits (patch omitted for token budget)."
        trimmed.append("worktree_patch")
        if _tokens() <= budget:
            pack["budget"] = {"limit": budget, "estimated_tokens": _tokens(), "trimmed": trimmed}
            return pack

    # 3. Progressively shorten source lines
    src = pack.get("source")
    if isinstance(src, dict) and isinstance(src.get("content"), str):
        for cap in (80, 40, 20):
            if src.get("lines_shown", 0) > cap:
                short, shown, total, is_trunc = _truncate_lines(src["content"], cap)
                src["content"] = short
                src["lines_shown"] = shown
                src["truncated"] = is_trunc or (shown < src.get("total_lines", total))
                if "source_lines" not in trimmed:
                    trimmed.append("source_lines")
                if _tokens() <= budget:
                    pack["budget"] = {"limit": budget, "estimated_tokens": _tokens(), "trimmed": trimmed}
                    return pack
        if _tokens() > budget:
            src.pop("content", None)
            src["omitted_budget"] = True
            trimmed.append("source_omitted")
            if _tokens() <= budget:
                pack["budget"] = {"limit": budget, "estimated_tokens": _tokens(), "trimmed": trimmed}
                return pack

    # 4. Trim coupled tail & history tail (preserve tests when possible)
    coupled_list = pack.get("coupled") or []
    while len(coupled_list) > 3 and _tokens() > budget:
        drop_idx = next(
            (i for i in range(len(coupled_list) - 1, -1, -1) if coupled_list[i].get("category") != "test"),
            len(coupled_list) - 1,
        )
        coupled_list.pop(drop_idx)
        pack["coupled_tests"] = [
            {
                "locator": c["locator"],
                "co_change_count": c["co_change_count"],
                "support_a": c["support_a"],
                "confidence": c["confidence"],
            }
            for c in coupled_list
            if c.get("category") == "test"
        ]
        if "coupled_tail" not in trimmed:
            trimmed.append("coupled_tail")
    while len(events) > 2 and _tokens() > budget:
        events.pop()
        if "history_tail" not in trimmed:
            trimmed.append("history_tail")

    # 5. Ultra-tight budget: drop coupling_analysis metadata and trim coupled/events further
    if _tokens() > budget and "coupling_analysis" in pack:
        pack.pop("coupling_analysis", None)
        trimmed.append("coupling_analysis")
    while coupled_list and _tokens() > budget:
        drop_idx = next(
            (i for i in range(len(coupled_list) - 1, -1, -1) if coupled_list[i].get("category") != "test"),
            len(coupled_list) - 1,
        )
        coupled_list.pop(drop_idx)
        pack["coupled_tests"] = [
            {
                "locator": c["locator"],
                "co_change_count": c["co_change_count"],
                "support_a": c["support_a"],
                "confidence": c["confidence"],
            }
            for c in coupled_list
            if c.get("category") == "test"
        ]
        if "coupled_tail" not in trimmed:
            trimmed.append("coupled_tail")
    while events and _tokens() > budget:
        events.pop()
        if "history_tail" not in trimmed:
            trimmed.append("history_tail")

    pack["budget"] = {"limit": budget, "estimated_tokens": _tokens(), "trimmed": trimmed}
    return pack


def entity_context(
    repo: Repo,
    committed: CommittedRepo,
    session: IndexSession,
    entity: str,
    *,
    at: GitOid | str | None = None,
    history_limit: int = DEFAULT_CONTEXT_HISTORY_LIMIT,
    related_limit: int = DEFAULT_CONTEXT_RELATED_LIMIT,
    include_source: bool = True,
    include_patches: bool = True,
    include_worktree: bool = True,
    max_source_lines: int = DEFAULT_MAX_SOURCE_LINES,
    max_patch_lines: int = DEFAULT_MAX_PATCH_LINES,
    max_commit_entities: int = coupling.DEFAULT_MAX_COMMIT_ENTITIES,
    budget: int = DEFAULT_CONTEXT_BUDGET,
) -> dict[str, Any]:
    """Build a single-call, token-budgeted pre-edit briefing for one entity."""
    if not entity or not isinstance(entity, str):
        raise QueryError("invalid_query", "An entity name, locator, EID prefix, or occ1_ ID is required")
    IndexSession._limit(history_limit)
    IndexSession._limit(related_limit)
    if type(max_commit_entities) is not int or max_commit_entities < 2:
        raise QueryError("invalid_options", "max_commit_entities must be an integer >= 2")
    if type(budget) is not int or budget < 200:
        raise QueryError("invalid_options", "budget must be an integer >= 200")

    with session._reading():
        commit_oid, at_seq = session._at(at)

        # 1. Honest resolution (never guess on ambiguity)
        if entity.startswith("occ1_"):
            occ, eid = session.resolve_occurrence(entity, at=commit_oid)
            state_info = session._state(eid, commit_oid, at_seq)
            lifecycle = state_info["state"]
            target_occ = occ
        else:
            resolved = session.resolve(entity, at=commit_oid, historical=False, limit=20)
            if resolved["status"] != "unique":
                if resolved["status"] == "not_found" and "::" not in entity:
                    file_pack = _file_context_fallback(
                        repo,
                        committed,
                        session,
                        entity,
                        at=at,
                        at_seq=at_seq,
                        history_limit=history_limit,
                        related_limit=related_limit,
                        include_source=include_source,
                        include_patches=include_patches,
                        include_worktree=include_worktree,
                        max_source_lines=max_source_lines,
                        max_patch_lines=max_patch_lines,
                        budget=budget,
                    )
                    if file_pack is not None:
                        return file_pack
                return resolved
            match = resolved["results"][0]
            eid = match["eid"]
            lifecycle = match["lifecycle"]
            target_occ = match["occurrence"] or match["last_known_occurrence"]

        if target_occ is None:
            return {"status": "not_found", "results": [], "page": {"shown": 0, "total": 0, "next_cursor": None},
                    "omitted": {"count": 0, "count_known": True}}

        path_str = target_occ["path"]
        names = tuple(target_occ["names"])
        def_row = session._store.connection.execute(
            "SELECT d.kind, COALESCE(pr.language, '') AS language "
            "FROM definition d LEFT JOIN parse_result pr ON pr.id = d.parse_id "
            "WHERE d.id = ?",
            (target_occ["definition_id"],),
        ).fetchone()
        kind = (def_row["kind"] if def_row is not None else "") or ""
        language = (def_row["language"] if def_row is not None else "") or ""
        locator = coupling._format_locator(path_str, names)
        category = coupling.classify_category(path_str, kind)
        origin = session._seed_origin(eid)

        identity: dict[str, Any] = {
            "eid": eid,
            "locator": locator,
            "path": path_str,
            "names": list(names),
            "kind": kind,
            "category": category,
            "language": language,
            "lifecycle": lifecycle,
            "occurrence_id": target_occ.get("id"),
            "span": {
                "start_line": target_occ["span"]["start_line"],
                "end_line": target_occ["span"]["end_line"],
            },
        }
        if origin is not None:
            identity["origin"] = origin

        # 2. Source & live working-tree overlay (single-file fast path)
        source_block: dict[str, Any] | None = None
        if include_source:
            try:
                raw = _read_verified_source(session, target_occ)
                text = raw.decode("utf-8", errors="strict")
                shown_text, lines_shown, total_lines, truncated = _truncate_lines(text, max_source_lines)
                source_block = {
                    "content": shown_text,
                    "encoding": "utf-8",
                    "byte_length": len(raw),
                    "lines_shown": lines_shown,
                    "total_lines": total_lines,
                    "truncated": truncated,
                }
            except (QueryError, UnicodeDecodeError, GitObjectError):
                source_block = {"status": "unavailable"}

        worktree_block: dict[str, Any]
        working_tree_mode = "out_of_scope"
        if include_worktree and at is None:
            working_tree_mode = "included"
            wt_delta = overlay.worktree_entity_delta(repo, committed, session, eid, path_str, commit_oid)
            worktree_block = {"status": wt_delta["status"]}
            if wt_delta.get("file_dirty"):
                worktree_block["file_dirty"] = True
            if wt_delta.get("change_kind"):
                worktree_block["change_kind"] = wt_delta["change_kind"]
            if wt_delta.get("flags"):
                worktree_block["flags"] = wt_delta["flags"]
            if wt_delta.get("span"):
                worktree_block["span"] = wt_delta["span"]
            if wt_delta["status"] == "modified":
                wt_patch, wt_trunc = _unified_patch(
                    wt_delta["before_source"],
                    wt_delta["after_source"],
                    f"HEAD/{path_str}",
                    f"worktree/{path_str}",
                    max_lines=max_patch_lines,
                )
                if wt_patch:
                    worktree_block["patch"] = wt_patch
                    if wt_trunc:
                        worktree_block["patch_truncated"] = True
                # If source was requested, reflect live worktree source lines note
                if source_block is not None and "content" in source_block:
                    source_block["note"] = "Committed HEAD source; see worktree.patch for uncommitted edits."
        else:
            worktree_block = {"status": "out_of_scope"}

        # 3. Commit timestamps + Recent material evolution
        seq_to_ts = _commit_timestamps(repo, session, at_seq)
        recent_events, total_material, total_events = _recent_material_history(
            session,
            eid,
            at_seq=at_seq,
            history_limit=history_limit,
            include_patches=include_patches,
            max_patch_lines=max_patch_lines,
            seq_to_ts=seq_to_ts,
        )
        agg_churn: dict[str, Any] | None = None
        has_container_edits = any(ev.get("change_kind") != "added" for ev in recent_events)
        if (
            not has_container_edits
            and (kind in _CONTAINER_KINDS or names == ("<module>",))
        ):
            agg_events, agg_total, agg_churn = _aggregated_container_history(
                session,
                path_str,
                names,
                kind,
                at_seq=at_seq,
                history_limit=history_limit,
                include_patches=include_patches,
                max_patch_lines=max_patch_lines,
                seq_to_ts=seq_to_ts,
            )
            if agg_events:
                seen_commits = {ev["commit"] for ev in agg_events}
                tail_added = [ev for ev in recent_events if ev["commit"] not in seen_commits]
                recent_events = (agg_events + tail_added)[:history_limit]
                total_material = agg_total + len(tail_added)
                total_events = max(total_events, total_material)

        # 4. Churn, oscillation & repo hotspot percentile
        db_key = str(getattr(session._store, "path", ""))
        global_key = (db_key, session.generation, 0, at_seq, max_commit_entities)
        cached_stats = None
        with _CHURN_CACHE_LOCK:
            cached_stats = _CHURN_STATS_CACHE.get(global_key)
            if cached_stats is not None:
                _CHURN_STATS_CACHE.move_to_end(global_key)

        if cached_stats is None:
            ev_count_row = session._store.connection.execute(
                """
                SELECT COUNT(*) AS n
                FROM generation_ancestor ga
                CROSS JOIN generation_event ge ON ge.generation_id = ga.ancestor_id
                WHERE ga.generation_id = ? AND ge.sequence <= ?
                """,
                (session.generation, at_seq),
            ).fetchone()
            ev_count = int(ev_count_row["n"]) if ev_count_row is not None else 0
            if ev_count <= _FULL_CHURN_SCAN_EVENT_LIMIT:
                cached_stats = _collect_churn_stats(
                    session,
                    after_seq=0,
                    at_seq=at_seq,
                    max_commit_entities=max_commit_entities,
                    seq_to_ts=seq_to_ts,
                )
                with _CHURN_CACHE_LOCK:
                    _CHURN_STATS_CACHE[global_key] = cached_stats
                    _CHURN_STATS_CACHE.move_to_end(global_key)
                    while len(_CHURN_STATS_CACHE) > _CHURN_CACHE_MAX:
                        _CHURN_STATS_CACHE.popitem(last=False)

        if cached_stats is not None:
            per_eid = cached_stats["per_eid"]
            pcts, ranks = _percentiles(per_eid)
            rec = per_eid.get(eid)
            if rec is not None:
                churn_total = len(rec["seqs"])
                bd = dict(rec["breakdown"])
                sig_changes = bd.get("signature_changed", 0)
                renames = bd.get("renamed", 0)
                moves = bd.get("moved", 0)
                osc = rec["oscillations"]
                reverts = len(rec["revert_seqs"])
                pct = pcts.get(eid, 0.0)
                rank = ranks.get(eid, 0)
                risk_level, risk_reasons = _risk_assessment(
                    churn_total, pct, sig_changes, osc, reverts, renames, moves,
                )
                churn_block = {
                    "total_commits": churn_total,
                    "commits_30d": len(rec["seqs_30d"]) if seq_to_ts else None,
                    "commits_90d": len(rec["seqs_90d"]) if seq_to_ts else None,
                    "signature_changes": sig_changes,
                    "renames": renames,
                    "moves": moves,
                    "oscillations": osc,
                    "revert_commits": reverts,
                    "hotspot_percentile": pct,
                    "hotspot_rank": rank,
                    "total_touched_entities": len(per_eid),
                    "risk_level": risk_level,
                    "risk_reasons": risk_reasons,
                }
            else:
                churn_block = {
                    "total_commits": 0,
                    "commits_30d": 0 if seq_to_ts else None,
                    "commits_90d": 0 if seq_to_ts else None,
                    "signature_changes": 0,
                    "renames": 0,
                    "moves": 0,
                    "oscillations": 0,
                    "revert_commits": 0,
                    "hotspot_percentile": 0.0,
                    "hotspot_rank": None,
                    "total_touched_entities": len(per_eid),
                    "risk_level": "low",
                    "risk_reasons": [],
                }
        else:
            churn_block = _single_entity_churn(
                session,
                eid,
                at_seq=at_seq,
                max_commit_entities=max_commit_entities,
                seq_to_ts=seq_to_ts,
            )

        if agg_churn is not None and (churn_block.get("total_commits") or 0) == 0:
            churn_block = agg_churn

        # 5. Coupled siblings & tests (reusing WI-15 co-change engine)
        rel = coupling.related_entities(
            session,
            eid,
            at=commit_oid,
            limit=related_limit,
            min_co_changes=1,
            min_confidence=0.0,
            max_commit_entities=max_commit_entities,
            include_removed=False,
        )
        coupled_items = [
            {
                "eid": item["eid"],
                "locator": item["locator"],
                "category": item["category"],
                "language": item["language"],
                "co_change_count": item["co_change_count"],
                "support_a": item["support_a"],
                "confidence": item["confidence"],
                "recency_score": item["recency_score"],
                "cross_file": item["cross_file"],
                "cross_language": item["cross_language"],
                "commits": [c[:8] for c in item["commits"][:3]],
            }
            for item in rel["results"]
        ]
        if not coupled_items and at_seq > 0 and (
            kind in _CONTAINER_KINDS or names == ("<module>",) or agg_churn is not None
        ):
            coupled_items = _file_level_coupled_items(
                session,
                path_str,
                at_seq,
                related_limit=related_limit,
            )
        coupled_tests = [
            {
                "locator": c["locator"],
                "co_change_count": c["co_change_count"],
                "support_a": c["support_a"],
                "confidence": c["confidence"],
            }
            for c in coupled_items
            if c["category"] == "test"
        ]

        pack: dict[str, Any] = {
            "identity": identity,
            "worktree": worktree_block,
            "churn": churn_block,
            "recent_history": {
                "shown": len(recent_events),
                "total_material_events": total_material,
                "total_events": total_events,
                "events": recent_events,
            },
            "coupled": coupled_items,
            "coupled_tests": coupled_tests,
            "coupling_analysis": rel["analysis"],
        }
        if source_block is not None:
            pack["source"] = source_block

        pack = _fit_context_budget(pack, budget)

        return {
            "status": "unique",
            "working_tree": working_tree_mode,
            "results": [pack],
            "page": {"shown": 1, "total": 1, "next_cursor": None},
            "omitted": {"count": 0, "count_known": True},
        }
