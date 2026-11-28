"""Read-only F4 integrity verifier for published index generations.

Checks SQLite integrity, stored content-addressed record IDs, relational and
temporal invariants, and (optionally) committed Git source bytes and slice
digests. Never mutates, repairs, or creates index storage.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import blake2b
import sqlite3
from typing import Any

from ..vcs.git import CommittedRepo, GitObjectError, Repo
from . import evidence, matching, model
from .model import (
    ChangeEvent, EntityOccurrence, GitOid, IdentityContext,
    IndexContractError, LineageSeed,
)
from .query import QueryError
from .store import IndexStore, IndexStoreError, _load

_MAX_REPORTED_FINDINGS = 50
_FAILURE_PRIORITY = (
    "corrupt",
    "digest_collision",
    "verification_failed",
    "invariant_failure",
    "source_unavailable",
)


@dataclass(frozen=True, slots=True)
class VerificationFinding:
    """One classified verification failure without mutating storage."""

    check: str
    code: str
    message: str
    table: str | None = None
    record_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"check": self.check, "code": self.code, "message": self.message}
        if self.table is not None:
            entry["table"] = self.table
        if self.record_id is not None:
            entry["record_id"] = self.record_id
        return entry


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Structured result of verifying one published generation."""

    status: str
    generation: str
    scope: str
    source_checked: bool
    policy_compatible: bool
    checks: dict[str, str]
    counts: dict[str, int]
    findings: tuple[VerificationFinding, ...]
    error_code: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "verified" and not self.findings

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.ok,
            "source_checked": self.source_checked,
            "policy_compatible": self.policy_compatible,
            "checks": dict(self.checks),
            "counts": dict(self.counts),
            "finding_count": len(self.findings),
            "findings": [f.to_dict() for f in self.findings[:_MAX_REPORTED_FINDINGS]],
        }


def _check_policy_compatibility(context: IdentityContext) -> bool:
    limits = dict(context.limits)
    required = {
        "max_blob_bytes", "max_definitions", "max_representation_bytes",
        "max_candidates", "max_pairs",
    }
    if set(limits) != required:
        return False
    try:
        parse_limits = evidence.EvidenceLimits(
            max_blob_bytes=limits["max_blob_bytes"],
            max_definitions=limits["max_definitions"],
            max_representation_bytes=limits["max_representation_bytes"],
        )
        if evidence.parse_fingerprint(parse_limits) != context.parse_fingerprint:
            return False
        if not (0 <= limits["max_candidates"] <= 64 and 0 <= limits["max_pairs"] <= 10000):
            return False
        manifest = matching.match_manifest(limits["max_candidates"], limits["max_pairs"])
        return matching.match_fingerprint(manifest) == context.match_fingerprint
    except (IndexContractError, ValueError, TypeError):
        return False


class _GenerationVerifier:
    """Read-only verifier bound to an active IndexStore snapshot."""

    def __init__(
        self,
        store: IndexStore,
        generation_id: str,
        *,
        repository: CommittedRepo | None = None,
        source_check: bool = False,
    ) -> None:
        self._store = store
        self._conn = store.connection
        self._generation_id = generation_id
        self._repository = repository
        self._source_check = source_check
        self._findings: list[VerificationFinding] = []
        self._counts: dict[str, int] = {
            "interpretations": 0, "commits": 0, "versions": 0, "parse_results": 0,
            "definitions": 0, "occurrences": 0, "lineages": 0, "binding_sets": 0,
            "file_states": 0, "links": 0, "events": 0, "departures": 0,
            "commits_source_checked": 0, "blobs_checked": 0, "slices_checked": 0,
        }
        self._context: IdentityContext | None = None
        self._parses: dict[str, model.ParseResult] = {}
        self._versions: dict[str, model.EntityVersion] = {}
        self._reachable_by_kind: dict[str, list[str]] | None = None

    def _add(self, check: str, code: str, message: str, *,
             table: str | None = None, record_id: str | None = None) -> None:
        self._findings.append(
            VerificationFinding(check=check, code=code, message=message, table=table, record_id=record_id),
        )

    def _reachable(self, kind: str) -> list[str]:
        if self._reachable_by_kind is None:
            grouped: dict[str, set[str]] = {}
            for row in self._conn.execute(
                "SELECT kind, id FROM generation_evidence WHERE generation_id = ?",
                (self._generation_id,),
            ):
                grouped.setdefault(row[0], set()).add(row[1])
            self._reachable_by_kind = {k: sorted(v) for k, v in grouped.items()}
        return self._reachable_by_kind.get(kind, [])

    def _check_sqlite_integrity(self) -> str:
        before = len(self._findings)
        for row in self._conn.execute("PRAGMA integrity_check"):
            if row[0] != "ok":
                self._add("sqlite_integrity", "corrupt", f"integrity_check: {row[0]}")
        for row in self._conn.execute("PRAGMA foreign_key_check"):
            self._add("sqlite_integrity", "corrupt",
                      f"foreign_key_check: table={row[0]} rowid={row[1]} parent={row[2]} key={row[3]}",
                      table=str(row[0]))
        if self._conn.execute("SELECT 1 FROM gc_guard LIMIT 1").fetchone() is not None:
            self._add("sqlite_integrity", "corrupt", "Unfinished gc_guard row present", table="gc_guard")
        return "pass" if len(self._findings) == before else "fail"

    def _check_canonical_records(self, record: dict[str, Any]) -> str:
        before = len(self._findings)
        try:
            self._context = self._store._context(record["context_id"])
        except (IndexStoreError, IndexContractError, ValueError) as error:
            self._add("canonical_records", "corrupt", str(error), table="context", record_id=record["context_id"])

        self._counts["interpretations"] = len(self._reachable("interpretation"))
        self._counts["binding_sets"] = len(self._reachable("binding_set"))

        for ver_id in self._reachable("version"):
            try:
                ver = self._store.get_version(ver_id)
                if ver is None:
                    self._add("canonical_records", "verification_failed", "Missing version row", table="version", record_id=ver_id)
                else:
                    self._versions[ver_id] = ver
                    self._counts["versions"] += 1
            except (IndexStoreError, IndexContractError, ValueError) as error:
                self._add("canonical_records", "verification_failed", str(error), table="version", record_id=ver_id)

        for parse_id in self._reachable("parse_result"):
            try:
                parsed = self._store.get_parse(parse_id)
                if parsed is None:
                    self._add("canonical_records", "verification_failed", "Missing parse_result row",
                              table="parse_result", record_id=parse_id)
                else:
                    self._parses[parse_id] = parsed
                    self._counts["parse_results"] += 1
                    self._counts["definitions"] += len(parsed.definitions)
            except (IndexStoreError, IndexContractError, ValueError) as error:
                self._add("canonical_records", "verification_failed", str(error), table="parse_result", record_id=parse_id)

        for occ_id in self._reachable("occurrence"):
            try:
                row = self._store._required("occurrence", occ_id)
                occ = EntityOccurrence(
                    self._store._row_oid(row, "commit"), row["path"], self._store._row_oid(row, "blob"),
                    row["object_type"], row["mode"], row["definition_id"],
                )
                if occ.id != occ_id:
                    self._add("canonical_records", "verification_failed", "occurrence ID disagrees with stored columns",
                              table="occurrence", record_id=occ_id)
                self._counts["occurrences"] += 1
            except (IndexStoreError, IndexContractError, ValueError) as error:
                self._add("canonical_records", "verification_failed", str(error), table="occurrence", record_id=occ_id)

        for eid in self._reachable("lineage"):
            try:
                row = self._store._required("lineage", eid)
                seed = LineageSeed(
                    row["context_id"], self._store._row_oid(row, "commit"),
                    row["occurrence_id"], row["reason"], row["evidence_digest"],
                )
                if seed.id != eid:
                    self._add("canonical_records", "verification_failed", "lineage ID disagrees with stored columns",
                              table="lineage", record_id=eid)
                if seed.reason == "merged_from_side_parent" and len(self._store._parents(seed.commit)) < 2:
                    self._add("canonical_records", "invariant_failure",
                              "merged_from_side_parent lineage seed attached to non-merge commit",
                              table="lineage", record_id=eid)
                self._counts["lineages"] += 1
            except (IndexStoreError, IndexContractError, ValueError) as error:
                self._add("canonical_records", "verification_failed", str(error), table="lineage", record_id=eid)

        for link_id in self._reachable("lineage_link"):
            try:
                self._store._link(link_id)
                self._counts["links"] += 1
            except (IndexStoreError, IndexContractError, ValueError) as error:
                self._add("canonical_records", "verification_failed", str(error), table="lineage_link", record_id=link_id)

        for event_id in self._reachable("event"):
            try:
                row = self._store._required("event", event_id)
                event = ChangeEvent(
                    row["context_id"], row["eid"],
                    self._store._row_oid(row, "parent"), self._store._row_oid(row, "commit"),
                    row["source"], row["destination"], _load(row["flags_json"]), row["decision_id"],
                )
                if event.id != event_id or int(event.material) != row["material"]:
                    self._add("canonical_records", "verification_failed", "event ID or materiality disagrees with columns",
                              table="event", record_id=event_id)
                self._counts["events"] += 1
            except (IndexStoreError, IndexContractError, ValueError) as error:
                self._add("canonical_records", "verification_failed", str(error), table="event", record_id=event_id)

        return "pass" if len(self._findings) == before else "fail"

    def _check_relational_invariants(self, record: dict[str, Any]) -> str:
        before = len(self._findings)
        gen_id = self._generation_id
        expected_seq = 0
        previous_commit: GitOid | None = None
        for member in self._conn.execute(
            "SELECT * FROM membership WHERE generation_id = ? ORDER BY sequence", (gen_id,),
        ):
            commit = GitOid(member["commit_format"], member["commit_digest"])
            parents = self._store._parents(commit)
            if member["sequence"] != expected_seq:
                self._add("relational_invariants", "invariant_failure", "Membership sequence is not contiguous",
                          table="membership")
            if self._store._row_oid(member, "parent") != (parents[0] if parents else None):
                self._add("relational_invariants", "invariant_failure", "Membership parent disagrees with commit",
                          table="membership")
            if expected_seq == 0 and self._context is not None and commit != self._context.anchor:
                self._add("relational_invariants", "invariant_failure", "First member is not context anchor",
                          table="membership")
            elif expected_seq > 0 and (not parents or parents[0] != previous_commit):
                self._add("relational_invariants", "invariant_failure", "Membership breaks first-parent chain",
                          table="membership")
            previous_commit = commit
            expected_seq += 1
        self._counts["commits"] = expected_seq
        if expected_seq == 0 or previous_commit != record["tip"]:
            self._add("relational_invariants", "invariant_failure", "Membership does not reach generation tip",
                      table="membership")

        self._counts["file_states"] = self._conn.execute(
            "SELECT count(*) FROM file_state WHERE generation_id = ?", (gen_id,),
        ).fetchone()[0]
        self._counts["departures"] = self._conn.execute(
            "SELECT count(*) FROM departure WHERE generation_id = ?", (gen_id,),
        ).fetchone()[0]

        sql_checks = (
            ("file_state", "File intervals have gaps, overlap, or closed final state",
             "SELECT 1 FROM (SELECT to_seq, lead(from_seq) OVER (PARTITION BY path ORDER BY from_seq) AS next_seq "
             "FROM file_state WHERE generation_id = ?) WHERE to_seq IS NOT next_seq LIMIT 1", (gen_id,)),
            ("frontier", "Frontier missing open file_state interval",
             "SELECT 1 FROM file_state LEFT JOIN frontier ON frontier.generation_id = file_state.generation_id "
             "AND frontier.path = file_state.path AND frontier.file_state_id = file_state.id "
             "WHERE file_state.generation_id = ? AND file_state.to_seq IS NULL "
             "AND frontier.file_state_id IS NULL LIMIT 1", (gen_id,)),
            ("frontier", "Frontier points to closed or mismatched file_state",
             "SELECT 1 FROM frontier LEFT JOIN file_state ON file_state.id = frontier.file_state_id "
             "WHERE frontier.generation_id = ? AND (file_state.id IS NULL OR file_state.generation_id != ? "
             "OR file_state.path != frontier.path OR file_state.to_seq IS NOT NULL OR file_state.from_seq >= ?) LIMIT 1",
             (gen_id, gen_id, expected_seq)),
            ("coverage", "File interval missing extraction coverage record",
             "SELECT 1 FROM file_state WHERE generation_id = ? AND NOT EXISTS (SELECT 1 FROM coverage "
             "WHERE coverage.generation_id = file_state.generation_id AND coverage.sequence = file_state.from_seq "
             "AND coverage.path = file_state.path AND category = 'extraction') LIMIT 1", (gen_id,)),
            ("binding", "One EID occupies multiple active locations",
             "SELECT 1 FROM file_state earlier JOIN binding old_b ON old_b.binding_set_id = earlier.binding_set_id "
             "JOIN binding new_b ON new_b.eid = old_b.eid JOIN file_state later ON later.binding_set_id = new_b.binding_set_id "
             "WHERE earlier.generation_id = ? AND later.generation_id = earlier.generation_id AND later.id > earlier.id "
             "AND (earlier.to_seq IS NULL OR earlier.to_seq > later.from_seq) "
             "AND (later.to_seq IS NULL OR later.to_seq > earlier.from_seq) LIMIT 1", (gen_id,)),
            ("lineage", "Lineage must first appear at its exact seed occurrence in membership",
             "WITH presence AS (SELECT binding.eid, min(file_state.from_seq) AS first_seq "
             "FROM file_state JOIN binding ON binding.binding_set_id = file_state.binding_set_id "
             "WHERE file_state.generation_id = ? AND file_state.status = 'present' GROUP BY binding.eid) "
             "SELECT 1 FROM presence JOIN lineage seed ON seed.id = presence.eid "
             "LEFT JOIN membership member ON member.generation_id = ? "
             "AND member.commit_format = seed.commit_format AND member.commit_digest = seed.commit_digest "
             "WHERE member.sequence IS NULL OR presence.first_seq != member.sequence LIMIT 1",
             (gen_id, gen_id)),
            ("lineage", "Lineage presence resumes after a gap",
             "SELECT 1 FROM (SELECT file_state.from_seq, lag(file_state.to_seq, 1, file_state.from_seq) "
             "OVER (PARTITION BY binding.eid ORDER BY file_state.from_seq, file_state.id) AS prev_end "
             "FROM file_state JOIN binding ON binding.binding_set_id = file_state.binding_set_id "
             "WHERE file_state.generation_id = ? AND file_state.status = 'present') "
             "WHERE prev_end IS NOT from_seq LIMIT 1", (gen_id,)),
            ("departure", "Closed lineage presence missing terminal departure",
             "WITH closed AS (SELECT binding.eid, max(file_state.to_seq) AS end_seq "
             "FROM file_state JOIN binding ON binding.binding_set_id = file_state.binding_set_id "
             "WHERE file_state.generation_id = ? AND file_state.status = 'present' "
             "GROUP BY binding.eid HAVING count(file_state.to_seq) = count(*)) "
             "SELECT 1 FROM closed WHERE NOT EXISTS (SELECT 1 FROM departure "
             "WHERE departure.generation_id = ? AND departure.eid = closed.eid "
             "AND departure.sequence = closed.end_seq) LIMIT 1", (gen_id, gen_id)),
        )
        for table, message, query_sql, params in sql_checks:
            if self._conn.execute(query_sql, params).fetchone() is not None:
                self._add("relational_invariants", "invariant_failure", message, table=table)

        return "pass" if len(self._findings) == before else "fail"

    def _check_sources(self) -> str:
        if not self._source_check:
            return "skipped"
        if self._repository is None:
            self._add("source_check", "source_unavailable", "CommittedRepo is required for source_check")
            return "fail"
        before = len(self._findings)
        for row in self._conn.execute(
            "SELECT commit_format, commit_digest FROM membership WHERE generation_id = ? ORDER BY sequence",
            (self._generation_id,),
        ):
            oid = GitOid(row["commit_format"], row["commit_digest"])
            try:
                self._repository.commit(oid)
                self._counts["commits_source_checked"] += 1
            except GitObjectError as error:
                self._add("source_check", "source_unavailable", f"Commit {oid.digest.hex()} unavailable: {error}",
                          table="membership", record_id=oid.digest.hex())

        by_blob: dict[tuple[str, bytes], list[model.ParseResult]] = {}
        for parsed in self._parses.values():
            by_blob.setdefault(parsed.blob.fields(), []).append(parsed)

        for (fmt, digest_bytes), parse_list in by_blob.items():
            blob_oid = GitOid(fmt, digest_bytes)
            blob_hex = digest_bytes.hex()
            needs_bytes = any(p.complete and p.definitions for p in parse_list)
            try:
                if needs_bytes:
                    obj = self._repository.read_object(blob_oid)
                    if obj is None:
                        self._add("source_check", "source_unavailable",
                                  f"Committed blob {blob_hex} is missing from local Git repository",
                                  table="parse_result", record_id=blob_hex)
                        continue
                    if obj.object_type != "blob":
                        self._add("source_check", "verification_failed",
                                  f"Git object {blob_hex} has type {obj.object_type!r}, expected 'blob'",
                                  table="parse_result", record_id=blob_hex)
                        continue
                    raw = obj.data
                    self._counts["blobs_checked"] += 1
                    for parsed in parse_list:
                        if len(raw) != parsed.byte_length:
                            self._add("source_check", "verification_failed",
                                      f"parse_result byte_length ({parsed.byte_length}) != Git blob ({len(raw)})",
                                      table="parse_result", record_id=parsed.id)
                            continue
                        for defn in parsed.definitions:
                            ver = self._versions.get(defn.version_id)
                            if ver is None:
                                continue
                            slice_digest = blake2b(raw[defn.span.start_byte:defn.span.end_byte], digest_size=32).digest()
                            self._counts["slices_checked"] += 1
                            if slice_digest != ver.source_digest:
                                self._add("source_check", "verification_failed",
                                          f"Definition slice digest disagrees with Git blob {blob_hex}",
                                          table="version", record_id=defn.version_id)
                else:
                    info = self._repository.object_info(blob_oid)
                    if info is None or info.object_type != "blob":
                        self._add("source_check", "source_unavailable" if info is None else "verification_failed",
                                  f"Committed blob {blob_hex} missing or wrong type", table="parse_result", record_id=blob_hex)
                        continue
                    self._counts["blobs_checked"] += 1
                    for parsed in parse_list:
                        if info.size != parsed.byte_length:
                            self._add("source_check", "verification_failed",
                                      f"parse_result byte_length ({parsed.byte_length}) != Git blob ({info.size})",
                                      table="parse_result", record_id=parsed.id)
            except GitObjectError as error:
                self._add("source_check", "source_unavailable", f"Committed blob {blob_hex} unavailable: {error}",
                          table="parse_result", record_id=blob_hex)

        return "pass" if len(self._findings) == before else "fail"

    def _run_layer(self, name: str, fn: Any) -> str:
        try:
            return fn()
        except sqlite3.DatabaseError as error:
            self._add(name, "corrupt", f"SQLite database error: {error}")
            return "fail"

    def run(self, record: dict[str, Any]) -> VerificationReport:
        checks = {
            "sqlite_integrity": self._run_layer("sqlite_integrity", self._check_sqlite_integrity),
            "canonical_records": self._run_layer("canonical_records", lambda: self._check_canonical_records(record)),
            "relational_invariants": self._run_layer("relational_invariants", lambda: self._check_relational_invariants(record)),
            "source_check": self._run_layer("source_check", self._check_sources),
        }
        policy_ok = _check_policy_compatibility(self._context) if self._context is not None else False
        error_code: str | None = None
        if self._findings:
            present = {f.code for f in self._findings}
            error_code = next((c for c in _FAILURE_PRIORITY if c in present), self._findings[0].code)
            status = "source_unavailable" if error_code == "source_unavailable" else "verification_failed"
        else:
            status = "verified"
        return VerificationReport(
            status=status, generation=self._generation_id, scope=record["scope"],
            source_checked=self._source_check, policy_compatible=policy_ok,
            checks=checks, counts=dict(self._counts), findings=tuple(self._findings),
            error_code=error_code,
        )


def verify_store_generation(
    store: IndexStore,
    generation_id: str,
    *,
    repository: CommittedRepo | None = None,
    source_check: bool = False,
) -> VerificationReport:
    """Verify one generation inside an already-open IndexStore snapshot."""
    record = store.generation(generation_id)
    if record["state"] != "published":
        raise QueryError("not_built", "Generation has not been published")
    return _GenerationVerifier(store, generation_id, repository=repository, source_check=source_check).run(record)


def _coverage_summary(
    connection: sqlite3.Connection,
    generation_id: str,
    context: IdentityContext | None,
    *,
    source_checked: bool,
    source_status: str,
) -> dict[str, Any]:
    row = connection.execute(
        f"SELECT count(*) AS records, coalesce(sum({model.GAP_SQL}), 0) AS gaps, "
        f"coalesce(sum(CASE WHEN {model.UNCOVERED_SQL} THEN 1 ELSE 0 END), 0) AS uncovered, "
        f"coalesce(sum(CASE WHEN {model.EXCLUDED_SQL} THEN 1 ELSE 0 END), 0) AS excluded "
        "FROM coverage WHERE generation_id = ?",
        (generation_id,),
    ).fetchone()
    assert row is not None
    availability = "unchecked" if not source_checked else ("verified" if source_status == "pass" else "failed")
    return {
        "working_tree": "out_of_scope",
        "source_availability": availability,
        "population": "indexed_evidence",
        "boundary": context.boundary if context is not None else "unknown",
        "status": "partial" if row["uncovered"] else "complete",
        "records": row["records"],
        "gaps": row["gaps"],
        "uncovered": row["uncovered"],
        "excluded": row["excluded"],
    }


def format_failure_message(report: VerificationReport) -> str:
    """Return a concise single-line summary of verification findings."""
    if not report.findings:
        return "Verification passed."
    first = report.findings[0]
    extra = f" (+{len(report.findings) - 1} more)" if len(report.findings) > 1 else ""
    location = f" [{first.table}]" if first.table else ""
    return f"{first.check}{location}: {first.message}{extra}"


def verify_generation(
    repository: CommittedRepo,
    scope: str = "default",
    generation: str | None = None,
    *,
    source_check: bool = False,
) -> tuple[VerificationReport, dict[str, Any], IdentityContext | None, dict[str, Any]]:
    """Open the index read-only, pin a snapshot, and verify the target generation."""
    if type(scope) is not str or not scope:
        raise QueryError("not_built", "Select a nonempty published scope")
    if generation is not None and (type(generation) is not str or not generation):
        raise QueryError("generation_gone", "Select an existing generation")

    with ExitStack() as stack:
        store = stack.enter_context(
            IndexStore.open(IndexStore.locate(Repo(repository.root)), read_only=True),
        )
        stack.enter_context(store.snapshot())
        selected = generation if generation is not None else store.published_generation(scope)
        if selected is None:
            raise QueryError("not_built", "The selected scope has no published index")
        record = store.generation(selected)
        if record["scope"] != scope:
            raise QueryError("outside_scope", "Generation belongs to a different scope")
        if record["state"] != "published":
            raise QueryError("not_built", "Generation has not been published")
        verifier = _GenerationVerifier(store, selected, repository=repository, source_check=source_check)
        report = verifier.run(record)
        coverage = _coverage_summary(
            store.connection, selected, verifier._context,
            source_checked=source_check, source_status=report.checks["source_check"],
        )
        return report, record, verifier._context, coverage
