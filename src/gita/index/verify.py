"""Standalone read-only F4 verifier for published index generations.

Independently checks SQLite structural integrity, canonical BLAKE2b-256 IDs and
payloads across all generation-reachable evidence records, relational/temporal
invariants, and (optionally) committed Git source bytes and slice digests.
Never mutates, repairs, or creates index storage.
"""

from __future__ import annotations

from bisect import bisect_right
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import blake2b
import sqlite3
from typing import Any

from ..vcs.git import CommittedRepo, GitObjectError, Repo
from . import evidence, matching, model
from .model import (
    ChangeEvent, EntityDefinition, EntityOccurrence, GitOid,
    IdentityContext, IndexContractError, LineageLink, LineageSeed, LinkStatus,
    ParseResult, ParseStatus, SourceSpan, _named_pairs, canonical_encode,
    content_id_from_payload, decode_stored_fields, decompress_payload,
    validate_version_payload,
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
        entry: dict[str, Any] = {
            "check": self.check,
            "code": self.code,
            "message": self.message,
        }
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


def _row_oid(row: sqlite3.Row, prefix: str) -> GitOid | None:
    fmt = row[prefix + "_format"]
    if fmt is None:
        return None
    return GitOid(fmt, row[prefix + "_digest"])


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
            "interpretations": 0,
            "commits": 0,
            "versions": 0,
            "parse_results": 0,
            "definitions": 0,
            "occurrences": 0,
            "lineages": 0,
            "binding_sets": 0,
            "file_states": 0,
            "links": 0,
            "events": 0,
            "departures": 0,
            "commits_source_checked": 0,
            "blobs_checked": 0,
            "slices_checked": 0,
        }
        self._versions: dict[str, tuple[bytes, str, str, bytes]] = {}
        self._parses: dict[str, ParseResult] = {}
        self._definitions_by_id: dict[str, tuple[EntityDefinition, ParseResult]] = {}
        self._commits: dict[tuple[str, bytes], tuple[GitOid, tuple[GitOid, ...], bytes]] = {}
        self._occurrences: dict[str, EntityOccurrence] = {}
        self._lineages: dict[str, LineageSeed] = {}
        self._binding_sets: dict[str, tuple[str, dict[str, str]]] = {}
        self._links: dict[str, LineageLink] = {}
        self._events: dict[str, ChangeEvent] = {}
        self._reachable: dict[str, list[str]] | None = None
        self._context: IdentityContext | None = None

    def _add(
        self,
        check: str,
        code: str,
        message: str,
        *,
        table: str | None = None,
        record_id: str | None = None,
    ) -> None:
        self._findings.append(
            VerificationFinding(check=check, code=code, message=message,
                                table=table, record_id=record_id),
        )

    def _check_sqlite_integrity(self) -> str:
        before = len(self._findings)
        for row in self._conn.execute("PRAGMA integrity_check"):
            if row[0] != "ok":
                self._add("sqlite_integrity", "corrupt", f"integrity_check: {row[0]}")
        for row in self._conn.execute("PRAGMA foreign_key_check"):
            self._add(
                "sqlite_integrity",
                "corrupt",
                f"foreign_key_check: table={row[0]} rowid={row[1]} parent={row[2]} key={row[3]}",
                table=str(row[0]),
            )
        if self._conn.execute("SELECT 1 FROM gc_guard LIMIT 1").fetchone() is not None:
            self._add("sqlite_integrity", "corrupt", "Unfinished gc_guard row present", table="gc_guard")
        return "pass" if len(self._findings) == before else "fail"

    def _reachable_ids(self, kind: str) -> list[str]:
        if self._reachable is None:
            gen_id = self._generation_id
            conn = self._conn
            contexts: set[str] = {
                r[0] for r in conn.execute("SELECT context_id FROM generation WHERE id = ?", (gen_id,))
            }
            parse_results: set[str] = {
                r[0] for r in conn.execute(
                    "SELECT DISTINCT fs.parse_id FROM generation_ancestor ga "
                    "JOIN file_state fs ON fs.generation_id = ga.ancestor_id "
                    "WHERE ga.generation_id = ? AND fs.parse_id IS NOT NULL", (gen_id,),
                )
            }
            binding_sets: set[str] = {
                r[0] for r in conn.execute(
                    "SELECT DISTINCT fs.binding_set_id FROM generation_ancestor ga "
                    "JOIN file_state fs ON fs.generation_id = ga.ancestor_id "
                    "WHERE ga.generation_id = ? AND fs.binding_set_id IS NOT NULL", (gen_id,),
                )
            }
            events: set[str] = {
                r[0] for r in conn.execute(
                    "SELECT DISTINCT ge.event_id FROM generation_ancestor ga "
                    "JOIN generation_event ge ON ge.generation_id = ga.ancestor_id "
                    "WHERE ga.generation_id = ?", (gen_id,),
                )
            }
            links: set[str] = {
                r[0] for r in conn.execute(
                    "SELECT DISTINCT gl.link_id FROM generation_ancestor ga "
                    "JOIN generation_link gl ON gl.generation_id = ga.ancestor_id "
                    "WHERE ga.generation_id = ?", (gen_id,),
                )
            }
            lineages: set[str] = set()
            occurrences: set[str] = set()
            for eid, occ_id in conn.execute(
                "SELECT d.eid, d.occurrence_id FROM generation_ancestor ga "
                "JOIN departure d ON d.generation_id = ga.ancestor_id "
                "WHERE ga.generation_id = ?", (gen_id,),
            ):
                lineages.add(eid)
                occurrences.add(occ_id)

            def _chunks(items: set[str]):
                ordered = list(items)
                for i in range(0, len(ordered), 500):
                    yield ordered[i:i + 500]

            # binding_set -> parse_result, binding -> lineage
            for chunk in _chunks(binding_sets):
                ph = ",".join("?" for _ in chunk)
                for (pid,) in conn.execute(f"SELECT parse_id FROM binding_set WHERE id IN ({ph})", chunk):
                    parse_results.add(pid)
                for (eid,) in conn.execute(f"SELECT DISTINCT eid FROM binding WHERE binding_set_id IN ({ph})", chunk):
                    lineages.add(eid)

            # event -> lineage, occurrence, lineage_link
            for chunk in _chunks(events):
                ph = ",".join("?" for _ in chunk)
                for eid, src, dst, dec in conn.execute(
                    f"SELECT eid, source, destination, decision_id FROM event WHERE id IN ({ph})", chunk,
                ):
                    lineages.add(eid)
                    if src is not None:
                        occurrences.add(src)
                    if dst is not None:
                        occurrences.add(dst)
                    if dec is not None:
                        links.add(dec)

            # lineage_link -> context, occurrence
            for chunk in _chunks(links):
                ph = ",".join("?" for _ in chunk)
                for cid, src, dst in conn.execute(
                    f"SELECT context_id, source, destination FROM lineage_link WHERE id IN ({ph})", chunk,
                ):
                    contexts.add(cid)
                    occurrences.add(src)
                    occurrences.add(dst)

            # lineage -> context, occurrence
            for chunk in _chunks(lineages):
                ph = ",".join("?" for _ in chunk)
                for cid, occ_id in conn.execute(
                    f"SELECT context_id, occurrence_id FROM lineage WHERE id IN ({ph})", chunk,
                ):
                    contexts.add(cid)
                    occurrences.add(occ_id)

            # occurrence -> definition -> parse_result
            definitions: set[str] = set()
            for chunk in _chunks(occurrences):
                ph = ",".join("?" for _ in chunk)
                for (did,) in conn.execute(f"SELECT DISTINCT definition_id FROM occurrence WHERE id IN ({ph})", chunk):
                    definitions.add(did)
            for chunk in _chunks(definitions):
                ph = ",".join("?" for _ in chunk)
                for (pid,) in conn.execute(f"SELECT DISTINCT parse_id FROM definition WHERE id IN ({ph})", chunk):
                    parse_results.add(pid)

            # parse_result -> definition -> version
            versions: set[str] = set()
            for chunk in _chunks(parse_results):
                ph = ",".join("?" for _ in chunk)
                for did, vid in conn.execute(
                    f"SELECT id, version_id FROM definition WHERE parse_id IN ({ph})", chunk,
                ):
                    definitions.add(did)
                    versions.add(vid)
            # In case a definition had a missing parse_result, also grab its version_id directly
            extra_defs = definitions
            if extra_defs:
                for chunk in _chunks(extra_defs):
                    ph = ",".join("?" for _ in chunk)
                    for (vid,) in conn.execute(
                        f"SELECT DISTINCT version_id FROM definition WHERE id IN ({ph})", chunk,
                    ):
                        versions.add(vid)

            # context -> interpretation
            interpretations: set[str] = set()
            for chunk in _chunks(contexts):
                ph = ",".join("?" for _ in chunk)
                for pid, mid in conn.execute(
                    f"SELECT parse_id, match_id FROM context WHERE id IN ({ph})", chunk,
                ):
                    interpretations.add(pid)
                    interpretations.add(mid)

            self._reachable = {
                "context": sorted(contexts),
                "interpretation": sorted(interpretations),
                "parse_result": sorted(parse_results),
                "binding_set": sorted(binding_sets),
                "event": sorted(events),
                "lineage_link": sorted(links),
                "lineage": sorted(lineages),
                "occurrence": sorted(occurrences),
                "definition": sorted(definitions),
                "version": sorted(versions),
            }
        return self._reachable.get(kind, [])

    def _fetch_by_ids(self, table: str, ids: list[str]) -> dict[str, sqlite3.Row]:
        rows: dict[str, sqlite3.Row] = {}
        chunk_size = 500
        for start in range(0, len(ids), chunk_size):
            chunk = ids[start:start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT * FROM {table} WHERE id IN ({placeholders})", chunk,
            ):
                rows[row["id"]] = row
        return rows

    def _check_canonical_records(self, record: dict[str, Any]) -> str:
        before = len(self._findings)
        gen_id = self._generation_id

        # 1. Context
        ctx_row = self._conn.execute(
            "SELECT * FROM context WHERE id = ?", (record["context_id"],),
        ).fetchone()
        if ctx_row is None:
            self._add("canonical_records", "corrupt", "Generation references missing context",
                      table="context", record_id=record["context_id"])
            return "fail"
        try:
            raw, fields = decode_stored_fields(ctx_row["canonical_payload"], "ctx1")
            context = IdentityContext(
                GitOid(*fields[0]), fields[1],
                tuple(GitOid(*p) for p in fields[2]), *fields[3:],
            )
            if context.id != ctx_row["id"]:
                raise ValueError("context id disagrees with canonical fields")
            if canonical_encode("ctx1", context.fields()) != raw:
                raise ValueError("context canonical_payload disagrees with fields")
            expected_parse_id = "parse_" + context.parse_fingerprint.hex()
            expected_match_id = "match_" + context.match_fingerprint.hex()
            if (
                _row_oid(ctx_row, "anchor") != context.anchor
                or ctx_row["boundary"] != context.boundary
                or ctx_row["parse_id"] != expected_parse_id
                or ctx_row["match_id"] != expected_match_id
            ):
                raise ValueError("context columns disagree with canonical fields")
            self._context = context
        except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
            self._add("canonical_records", "verification_failed", f"Invalid context record: {error}",
                      table="context", record_id=ctx_row["id"])

        # 2. Interpretations referenced by context
        interp_ids = set(self._reachable_ids("interpretation"))
        if self._context is not None:
            interp_ids.add("parse_" + self._context.parse_fingerprint.hex())
            interp_ids.add("match_" + self._context.match_fingerprint.hex())
        for interp_id in sorted(interp_ids):
            row = self._conn.execute(
                "SELECT * FROM interpretation WHERE id = ?", (interp_id,),
            ).fetchone()
            if row is None:
                self._add("canonical_records", "corrupt", "Missing interpretation record",
                          table="interpretation", record_id=interp_id)
                continue
            self._counts["interpretations"] += 1
            try:
                raw, fields = decode_stored_fields(row["canonical_payload"], "evd1")
                if len(fields) != 3:
                    raise ValueError("unexpected interpretation field count")
                category, fingerprint, manifest = fields
                if category not in ("parse", "match"):
                    raise ValueError("unknown interpretation category")
                _named_pairs(manifest)
                expected_id = f"{category}_{fingerprint.hex()}"
                if (
                    expected_id != row["id"]
                    or category != row["category"]
                    or fingerprint != row["fingerprint"]
                ):
                    raise ValueError("interpretation id/columns disagree with fields")
                if canonical_encode("evd1", fields) != raw:
                    raise ValueError("interpretation canonical_payload disagrees with fields")
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid interpretation record: {error}",
                          table="interpretation", record_id=interp_id)

        # 3. Commit objects referenced by generation
        commit_keys: set[tuple[str, bytes]] = {
            (record["tip_format"], record["tip_digest"]),
        }
        if self._context is not None:
            commit_keys.add(self._context.anchor.fields())
        for row in self._conn.execute(
            "SELECT sequence, commit_format, commit_digest, parent_format, parent_digest "
            "FROM effective_membership WHERE generation_id = ?", (gen_id,),
        ):
            commit_keys.add((row["commit_format"], row["commit_digest"]))
            if row["sequence"] > 0 and row["parent_format"] is not None:
                commit_keys.add((row["parent_format"], row["parent_digest"]))
        for fmt, digest in sorted(commit_keys):
            row = self._conn.execute(
                "SELECT * FROM commit_object WHERE object_format = ? AND digest = ?",
                (fmt, digest),
            ).fetchone()
            commit_hex = digest.hex() if isinstance(digest, (bytes, bytearray)) else str(digest)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing commit_object record",
                          table="commit_object", record_id=commit_hex)
                continue
            self._counts["commits"] += 1
            try:
                commit_oid = GitOid(row["object_format"], row["digest"])
                tree_oid = GitOid(row["tree_format"], row["tree_digest"])
                parent_fields = _load(row["parents_json"])
                parents = tuple(GitOid(*p) for p in parent_fields)
                message = row["message"]
                if type(message) is not bytes:
                    raise ValueError("commit message must be bytes")
                if commit_oid in parents:
                    raise ValueError("commit cannot parent itself")
                expected_payload = canonical_encode(
                    "evd1",
                    (commit_oid.fields(), tree_oid.fields(),
                     tuple(p.fields() for p in parents), message),
                )
                if expected_payload != decompress_payload(row["canonical_payload"]):
                    raise ValueError("commit_object canonical_payload disagrees with columns")
                self._commits[(fmt, digest)] = (tree_oid, parents, message)
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid commit_object record: {error}",
                          table="commit_object", record_id=commit_hex)

        # 4. Versions
        version_ids = self._reachable_ids("version")
        version_rows = self._fetch_by_ids("version", version_ids)
        for ver_id in version_ids:
            row = version_rows.get(ver_id)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing version record",
                          table="version", record_id=ver_id)
                continue
            self._counts["versions"] += 1
            try:
                parse_fp, language, kind, source_digest = validate_version_payload(
                    row["canonical_payload"], ver_id, row["repr_meta"],
                )
                if parse_fp != row["parse_fp"] or kind != row["kind"]:
                    raise ValueError("version columns disagree with fields")
                self._versions[ver_id] = (parse_fp, language, kind, source_digest)
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid version record: {error}",
                          table="version", record_id=ver_id)

        # 5. Parse results & definitions
        parse_ids = self._reachable_ids("parse_result")
        parse_rows = self._fetch_by_ids("parse_result", parse_ids)
        defs_by_parse: dict[str, list[sqlite3.Row]] = {}
        for start in range(0, len(parse_ids), 500):
            chunk = parse_ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for def_row in self._conn.execute(
                f"SELECT * FROM definition WHERE parse_id IN ({placeholders}) ORDER BY parse_id, ordinal",
                chunk,
            ):
                defs_by_parse.setdefault(def_row["parse_id"], []).append(def_row)
        for parse_id in parse_ids:
            row = parse_rows.get(parse_id)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing parse_result record",
                          table="parse_result", record_id=parse_id)
                continue
            self._counts["parse_results"] += 1
            try:
                raw, fields = decode_stored_fields(row["canonical_payload"], "par1")
                if len(fields) != 8:
                    raise ValueError("invalid parse_result field count")
                definitions: list[EntityDefinition] = []
                def_rows = defs_by_parse.get(parse_id, [])
                for ordinal, def_row in enumerate(def_rows):
                    self._counts["definitions"] += 1
                    if def_row["ordinal"] != ordinal:
                        raise ValueError("definition ordinals are not contiguous")
                    if def_row["synthetic_root"] not in (0, 1):
                        raise ValueError("invalid synthetic_root flag")
                    definition = EntityDefinition(
                        def_row["parse_id"],
                        def_row["version_id"],
                        SourceSpan(
                            def_row["start_byte"], def_row["end_byte"],
                            def_row["start_line"], def_row["end_line"],
                        ),
                        def_row["kind"],
                        _load(def_row["names_json"]),
                        def_row["parent_id"],
                        _load(def_row["discriminator_json"]),
                        bool(def_row["synthetic_root"]),
                    )
                    if definition.id != def_row["id"]:
                        raise ValueError(f"definition {def_row['id']} id disagrees with columns")
                    if definition.names[-1] != def_row["terminal_name"]:
                        raise ValueError(f"definition {def_row['id']} terminal_name disagrees with names")
                    version = self._versions.get(definition.version_id)
                    if version is None:
                        raise ValueError(f"definition {def_row['id']} references unverified/missing version")
                    ver_parse_fp, ver_language, ver_kind, _ = version
                    if (
                        ver_kind != definition.kind
                        or ver_parse_fp != row["parse_fp"]
                        or ver_language != fields[3]
                    ):
                        raise ValueError(f"definition {def_row['id']} version metadata disagrees")
                    definitions.append(definition)
                result = ParseResult(
                    fields[0], GitOid(*fields[1]), fields[2], fields[3],
                    ParseStatus(fields[4]), fields[5], tuple(definitions), fields[7],
                )
                if result.id != parse_id:
                    raise ValueError("parse_result id disagrees with key fields")
                result_fields = result.fields()
                if result_fields != fields:
                    raise ValueError("parse_result canonical payload disagrees with relational definitions")
                if canonical_encode("par1", result_fields) != raw:
                    raise ValueError("parse_result canonical_payload disagrees with reconstructed record")
                if (
                    result.parse_fingerprint, result.blob.object_format, result.blob.digest,
                    result.path, result.language, result.status.value, result.byte_length,
                ) != (
                    row["parse_fp"], row["blob_format"], row["blob_digest"],
                    row["path"], row["language"], row["status"], row["byte_length"],
                ):
                    raise ValueError("parse_result columns disagree with fields")
                self._parses[parse_id] = result
                for definition in definitions:
                    self._definitions_by_id[definition.id] = (definition, result)
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid parse_result/definition record: {error}",
                          table="parse_result", record_id=parse_id)

        # 6. Occurrences
        occ_ids = self._reachable_ids("occurrence")
        occ_rows = self._fetch_by_ids("occurrence", occ_ids)
        for occ_id in occ_ids:
            row = occ_rows.get(occ_id)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing occurrence record",
                          table="occurrence", record_id=occ_id)
                continue
            self._counts["occurrences"] += 1
            try:
                raw, fields = decode_stored_fields(row["canonical_payload"], "occ1")
                occ = EntityOccurrence(
                    GitOid(*fields[0]), fields[1], GitOid(*fields[2]),
                    fields[3], fields[4], fields[5],
                )
                reencoded = canonical_encode("occ1", occ.fields())
                if reencoded != raw:
                    raise ValueError("occurrence canonical_payload disagrees with fields")
                if content_id_from_payload("occ1", reencoded) != occ_id:
                    raise ValueError("occurrence id disagrees with fields")
                if (
                    occ.commit != _row_oid(row, "commit")
                    or occ.path != row["path"]
                    or occ.blob != _row_oid(row, "blob")
                    or occ.object_type != row["object_type"]
                    or occ.mode != row["mode"]
                    or occ.definition_id != row["definition_id"]
                ):
                    raise ValueError("occurrence columns disagree with fields")
                def_entry = self._definitions_by_id.get(occ.definition_id)
                if def_entry is None:
                    raise ValueError("occurrence references unverified/missing definition")
                _, parse_res = def_entry
                if (
                    not parse_res.complete
                    or parse_res.path != occ.path
                    or parse_res.blob != occ.blob
                    or occ.object_type != "blob"
                    or occ.mode not in (0o100644, 0o100755)
                ):
                    raise ValueError("occurrence disagrees with its parsed blob entry")
                self._occurrences[occ_id] = occ
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid occurrence record: {error}",
                          table="occurrence", record_id=occ_id)

        # 7. Lineages
        lineage_ids = self._reachable_ids("lineage")
        lineage_rows = self._fetch_by_ids("lineage", lineage_ids)
        for eid in lineage_ids:
            row = lineage_rows.get(eid)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing lineage record",
                          table="lineage", record_id=eid)
                continue
            self._counts["lineages"] += 1
            try:
                expected_domain = eid.split("_")[0]
                if expected_domain not in ("eid1", "oeid1"):
                    raise ValueError("unknown lineage identifier domain")
                raw, fields = decode_stored_fields(row["canonical_payload"], expected_domain)
                if len(fields) == 4:
                    seed = LineageSeed(fields[0], GitOid(*fields[1]), fields[2], fields[3])
                elif len(fields) == 5:
                    seed = LineageSeed(fields[0], GitOid(*fields[1]), fields[2], fields[3], fields[4])
                else:
                    raise ValueError("unexpected lineage field count")
                domain = "eid1" if seed.reason in ("root", "observed_addition_with_complete_predecessor") else "oeid1"
                reencoded = canonical_encode(domain, seed.fields())
                if reencoded != raw:
                    raise ValueError("lineage canonical_payload disagrees with fields")
                if content_id_from_payload(domain, reencoded) != eid:
                    raise ValueError("lineage id disagrees with fields")
                if (
                    seed.context_id != row["context_id"]
                    or seed.commit != _row_oid(row, "commit")
                    or seed.occurrence_id != row["occurrence_id"]
                    or seed.reason != row["reason"]
                ):
                    raise ValueError("lineage columns disagree with fields")
                if self._context is not None:
                    if seed.context_id != self._context.id:
                        raise ValueError("lineage belongs to another context")
                    if seed.reason == "root" and not (
                        self._context.boundary == "root" and seed.commit == self._context.anchor
                    ):
                        raise ValueError("root seed disagrees with context anchor")
                    if domain == "eid1" and self._context.boundary != "root":
                        raise ValueError("genesis seed requires root context")
                    if seed.reason in ("bounded", "shallow", "missing_parent") and not (
                        seed.reason == self._context.boundary and seed.commit == self._context.anchor
                    ):
                        raise ValueError("boundary seed disagrees with context")
                    if seed.reason == "merged_from_side_parent":
                        commit_info = self._commits.get(seed.commit.fields())
                        if commit_info is None or len(commit_info[1]) < 2:
                            raise ValueError("merged_from_side_parent seed requires a merge commit")
                self._lineages[eid] = seed
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid lineage record: {error}",
                          table="lineage", record_id=eid)

        # 8. Binding sets & bindings
        bnd_ids = self._reachable_ids("binding_set")
        bnd_rows = self._fetch_by_ids("binding_set", bnd_ids)
        bindings_by_set: dict[str, list[tuple[str, str]]] = {}
        for start in range(0, len(bnd_ids), 500):
            chunk = bnd_ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for b in self._conn.execute(
                f"SELECT binding_set_id, definition_id, eid FROM binding "
                f"WHERE binding_set_id IN ({placeholders}) ORDER BY binding_set_id, definition_id, eid",
                chunk,
            ):
                bindings_by_set.setdefault(b["binding_set_id"], []).append((b["definition_id"], b["eid"]))
        for bnd_id in bnd_ids:
            row = bnd_rows.get(bnd_id)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing binding_set record",
                          table="binding_set", record_id=bnd_id)
                continue
            self._counts["binding_sets"] += 1
            try:
                pairs = tuple(bindings_by_set.get(bnd_id, ()))
                fields = (row["parse_id"], pairs)
                expected_payload = canonical_encode("bnd1", fields)
                if (
                    content_id_from_payload("bnd1", expected_payload) != bnd_id
                    or expected_payload != decompress_payload(row["canonical_payload"])
                ):
                    raise ValueError("binding_set id or canonical_payload disagrees with bindings")
                parse_res = self._parses.get(row["parse_id"])
                if parse_res is None or not parse_res.complete:
                    raise ValueError("binding_set parse_result is missing or incomplete")
                expected_defs = {d.id for d in parse_res.definitions}
                bound_defs = {p[0] for p in pairs}
                if bound_defs != expected_defs or len(bound_defs) != len(pairs):
                    raise ValueError("binding_set does not form a bijection with parse definitions")
                if len({p[1] for p in pairs}) != len(pairs):
                    raise ValueError("binding_set assigns duplicate EID")
                self._binding_sets[bnd_id] = (row["parse_id"], dict(pairs))
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid binding_set record: {error}",
                          table="binding_set", record_id=bnd_id)

        # 9. Lineage links attached to generation
        link_ids = self._reachable_ids("lineage_link")
        link_rows = self._fetch_by_ids("lineage_link", link_ids)
        for link_id in link_ids:
            row = link_rows.get(link_id)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing lineage_link record",
                          table="lineage_link", record_id=link_id)
                continue
            self._counts["links"] += 1
            try:
                raw, fields = decode_stored_fields(row["canonical_payload"], "lnk1")
                link = LineageLink(
                    fields[0], GitOid(*fields[1]), GitOid(*fields[2]),
                    fields[3], fields[4], LinkStatus(fields[5]), *fields[6:],
                )
                reencoded = canonical_encode("lnk1", link.fields())
                if reencoded != raw:
                    raise ValueError("lineage_link canonical_payload disagrees with fields")
                if content_id_from_payload("lnk1", reencoded) != link_id:
                    raise ValueError("lineage_link id disagrees with fields")
                if (
                    link.context_id, link.parent, link.commit, link.source,
                    link.destination, link.status.value, link.method, link.reason,
                ) != (
                    row["context_id"], _row_oid(row, "parent"), _row_oid(row, "commit"),
                    row["source"], row["destination"], row["status"], row["method"], row["reason"],
                ):
                    raise ValueError("lineage_link columns disagree with fields")
                self._links[link_id] = link
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid lineage_link record: {error}",
                          table="lineage_link", record_id=link_id)

        # 10. Events attached to generation
        event_ids = self._reachable_ids("event")
        event_rows = self._fetch_by_ids("event", event_ids)
        for event_id in event_ids:
            row = event_rows.get(event_id)
            if row is None:
                self._add("canonical_records", "corrupt", "Missing event record",
                          table="event", record_id=event_id)
                continue
            self._counts["events"] += 1
            try:
                raw, fields = decode_stored_fields(row["canonical_payload"], "evt1")
                event = ChangeEvent(
                    fields[0], fields[1],
                    None if fields[2] is None else GitOid(*fields[2]),
                    GitOid(*fields[3]), *fields[4:],
                )
                reencoded = canonical_encode("evt1", event.fields())
                if reencoded != raw:
                    raise ValueError("event canonical_payload disagrees with fields")
                if content_id_from_payload("evt1", reencoded) != event_id:
                    raise ValueError("event id disagrees with fields")
                if (
                    event.context_id, event.eid, event.parent, event.commit,
                    event.source, event.destination, tuple(sorted(event.flags)),
                    int(event.material), event.decision_id,
                ) != (
                    row["context_id"], row["eid"], _row_oid(row, "parent"), _row_oid(row, "commit"),
                    row["source"], row["destination"], _load(row["flags_json"]),
                    row["material"], row["decision_id"],
                ):
                    raise ValueError("event columns disagree with fields")
                self._events[event_id] = event
            except (IndexContractError, ValueError, TypeError, KeyError, IndexError) as error:
                self._add("canonical_records", "verification_failed",
                          f"Invalid event record: {error}",
                          table="event", record_id=event_id)

        return "pass" if len(self._findings) == before else "fail"

    def _check_relational_invariants(self, record: dict[str, Any]) -> str:
        before = len(self._findings)
        gen_id = self._generation_id
        context = self._context

        # 0. Delta ancestor chain and file_state_close integrity
        expected_ancestors: dict[str, int] = {}
        cursor_id: str | None = gen_id
        depth = 0
        while cursor_id is not None:
            if cursor_id in expected_ancestors:
                self._add("relational_invariants", "invariant_failure",
                          "generation predecessor chain contains a cycle",
                          table="generation", record_id=cursor_id)
                break
            expected_ancestors[cursor_id] = depth
            gen_row = self._conn.execute(
                "SELECT predecessor, state FROM generation WHERE id = ?", (cursor_id,),
            ).fetchone()
            if gen_row is None:
                self._add("relational_invariants", "corrupt",
                          "generation predecessor is missing",
                          table="generation", record_id=cursor_id)
                break
            if depth > 0 and gen_row["state"] != "published":
                self._add("relational_invariants", "invariant_failure",
                          "delta ancestor generation is not published",
                          table="generation", record_id=cursor_id)
            cursor_id = gen_row["predecessor"]
            depth += 1
        actual_ancestors = {
            row["ancestor_id"]: row["depth"]
            for row in self._conn.execute(
                "SELECT ancestor_id, depth FROM generation_ancestor WHERE generation_id = ?",
                (gen_id,),
            )
        }
        if actual_ancestors != expected_ancestors:
            self._add("relational_invariants", "invariant_failure",
                      "generation_ancestor table disagrees with predecessor chain",
                      table="generation_ancestor", record_id=gen_id)

        bad_close = self._conn.execute(
            "WITH anc AS (SELECT ancestor_id, depth FROM generation_ancestor WHERE generation_id = ?), "
            "closes AS ("
            "SELECT fc.generation_id AS close_gen, fc.file_state_id, fc.to_seq, a.depth AS close_depth "
            "FROM file_state_close fc JOIN anc a ON a.ancestor_id = fc.generation_id) "
            "SELECT file_state_id FROM ("
            "SELECT file_state_id FROM closes GROUP BY file_state_id HAVING count(*) > 1 "
            "UNION ALL "
            "SELECT c.file_state_id FROM closes c "
            "LEFT JOIN file_state fs ON fs.id = c.file_state_id "
            "LEFT JOIN anc owner ON owner.ancestor_id = fs.generation_id "
            "WHERE fs.id IS NULL OR owner.ancestor_id IS NULL OR owner.depth <= c.close_depth "
            "OR fs.to_seq IS NOT NULL OR fs.from_seq >= c.to_seq) LIMIT 1",
            (gen_id,),
        ).fetchone()
        if bad_close is not None:
            self._add("relational_invariants", "invariant_failure",
                      f"invalid or duplicate file_state_close for file_state {bad_close['file_state_id']}",
                      table="file_state_close", record_id=str(bad_close["file_state_id"]))

        # 1. Contiguous membership 0..N-1 & first-parent chain
        expected_seq = 0
        previous_commit: GitOid | None = None
        member_by_seq: dict[int, GitOid] = {}
        seq_by_commit: dict[tuple[str, bytes], int] = {}
        for member in self._conn.execute(
            "SELECT * FROM effective_membership WHERE generation_id = ? ORDER BY sequence", (gen_id,),
        ):
            commit = GitOid(member["commit_format"], member["commit_digest"])
            member_by_seq[member["sequence"]] = commit
            seq_by_commit[commit.fields()] = member["sequence"]
            stored = self._commits.get(commit.fields())
            parents = stored[1] if stored is not None else None
            if member["sequence"] != expected_seq:
                self._add("relational_invariants", "invariant_failure",
                          f"membership sequence gap: expected {expected_seq}, got {member['sequence']}",
                          table="membership")
                expected_seq = member["sequence"] + 1
                previous_commit = commit
                continue
            if parents is not None:
                expected_parent = parents[0] if parents else None
                if _row_oid(member, "parent") != expected_parent:
                    self._add("relational_invariants", "invariant_failure",
                              f"membership parent at seq {expected_seq} disagrees with commit parents",
                              table="membership", record_id=commit.digest.hex())
            if expected_seq == 0:
                if context is not None:
                    if commit != context.anchor:
                        self._add("relational_invariants", "invariant_failure",
                                  "first member is not context anchor",
                                  table="membership", record_id=commit.digest.hex())
                    if parents is not None and parents != context.parents:
                        self._add("relational_invariants", "invariant_failure",
                                  "anchor commit parents disagree with context",
                                  table="membership", record_id=commit.digest.hex())
                    if context.boundary == "root" and context.parents:
                        self._add("relational_invariants", "invariant_failure",
                                  "root context cannot have parents", table="context",
                                  record_id=context.id)
            else:
                if parents is not None and (not parents or parents[0] != previous_commit):
                    self._add("relational_invariants", "invariant_failure",
                              f"membership at seq {expected_seq} is not first-parent child of seq {expected_seq - 1}",
                              table="membership", record_id=commit.digest.hex())
            previous_commit = commit
            expected_seq += 1

        if expected_seq == 0 or previous_commit != record["tip"]:
            self._add("relational_invariants", "invariant_failure",
                      "generation membership does not reach pinned tip",
                      table="membership", record_id=gen_id)

        # 2. Non-overlapping, gap-free effective file_state intervals
        fs_count = self._conn.execute(
            "SELECT count(*) FROM effective_file_state WHERE generation_id = ?", (gen_id,),
        ).fetchone()[0]
        self._counts["file_states"] = fs_count

        bad_interval = self._conn.execute(
            "SELECT path, from_seq, to_seq, next_seq FROM ("
            "SELECT path, from_seq, to_seq, "
            "lead(from_seq) OVER (PARTITION BY path ORDER BY from_seq) AS next_seq "
            "FROM effective_file_state WHERE generation_id = ?) "
            "WHERE to_seq IS NOT next_seq LIMIT 1",
            (gen_id,),
        ).fetchone()
        if bad_interval is not None:
            self._add("relational_invariants", "invariant_failure",
                      f"file_state interval gap/overlap/closed tail for {bad_interval['path']!r} "
                      f"(from_seq={bad_interval['from_seq']}, to_seq={bad_interval['to_seq']}, "
                      f"next_seq={bad_interval['next_seq']})",
                      table="file_state")

        # 3. Open frontier exact alignment
        missing_frontier = self._conn.execute(
            "SELECT fs.id, fs.path FROM effective_file_state fs "
            "LEFT JOIN effective_frontier ef ON ef.generation_id = fs.generation_id "
            "AND ef.path = fs.path AND ef.file_state_id = fs.id "
            "WHERE fs.generation_id = ? AND fs.to_seq IS NULL "
            "AND ef.file_state_id IS NULL LIMIT 1",
            (gen_id,),
        ).fetchone()
        if missing_frontier is not None:
            self._add("relational_invariants", "invariant_failure",
                      f"open file_state {missing_frontier['id']} missing from frontier",
                      table="frontier", record_id=str(missing_frontier["id"]))

        invalid_frontier = self._conn.execute(
            "SELECT ef.path, ef.file_state_id FROM effective_frontier ef "
            "LEFT JOIN effective_file_state fs ON fs.generation_id = ef.generation_id "
            "AND fs.id = ef.file_state_id "
            "WHERE ef.generation_id = ? AND (fs.id IS NULL "
            "OR fs.path != ef.path OR fs.to_seq IS NOT NULL OR fs.from_seq >= ?) LIMIT 1",
            (gen_id, expected_seq),
        ).fetchone()
        if invalid_frontier is not None:
            self._add("relational_invariants", "invariant_failure",
                      f"frontier points to closed or mismatched file_state {invalid_frontier['file_state_id']}",
                      table="frontier", record_id=str(invalid_frontier["file_state_id"]))

        # 4. Extraction coverage completeness
        missing_cov = self._conn.execute(
            "SELECT id, path, from_seq FROM effective_file_state fs WHERE fs.generation_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM effective_coverage cov WHERE cov.generation_id = fs.generation_id "
            "AND cov.sequence = fs.from_seq AND cov.path = fs.path "
            "AND cov.category = 'extraction') LIMIT 1",
            (gen_id,),
        ).fetchone()
        if missing_cov is not None:
            self._add("relational_invariants", "invariant_failure",
                      f"file_state {missing_cov['id']} at seq {missing_cov['from_seq']} lacks extraction coverage",
                      table="coverage", record_id=str(missing_cov["id"]))

        # 5. Unique active binding per EID per sequence & contiguous presence (O(K log K) window check)
        duplicate_eid = self._conn.execute(
            "SELECT eid FROM (SELECT b.eid, fs.from_seq, "
            "lag(fs.to_seq, 1, fs.from_seq) OVER (PARTITION BY b.eid ORDER BY fs.from_seq, fs.id) AS prev_end "
            "FROM effective_file_state fs JOIN binding b ON b.binding_set_id = fs.binding_set_id "
            "WHERE fs.generation_id = ? AND fs.status = 'present') "
            "WHERE prev_end IS NULL OR prev_end > from_seq LIMIT 1",
            (gen_id,),
        ).fetchone()
        if duplicate_eid is not None:
            self._add("relational_invariants", "invariant_failure",
                      "EID occupies multiple active locations concurrently",
                      table="binding", record_id=duplicate_eid["eid"])

        # 6. Lineage seed first-appearance & contiguous presence
        invalid_seed = self._conn.execute(
            "WITH presence AS (SELECT binding.eid, min(fs.from_seq) AS first_seq "
            "FROM effective_file_state fs JOIN binding ON binding.binding_set_id = fs.binding_set_id "
            "WHERE fs.generation_id = ? AND fs.status = 'present' GROUP BY binding.eid) "
            "SELECT presence.eid FROM presence JOIN lineage seed ON seed.id = presence.eid "
            "LEFT JOIN effective_membership member ON member.generation_id = ? "
            "AND member.commit_format = seed.commit_format AND member.commit_digest = seed.commit_digest "
            "WHERE member.sequence IS NULL OR presence.first_seq != member.sequence OR NOT EXISTS ("
            "SELECT 1 FROM occurrence JOIN effective_file_state fs ON fs.generation_id = member.generation_id "
            "AND fs.path = occurrence.path AND fs.blob_format = occurrence.blob_format "
            "AND fs.blob_digest = occurrence.blob_digest AND fs.object_type = occurrence.object_type "
            "AND fs.mode = occurrence.mode "
            "JOIN binding ON binding.binding_set_id = fs.binding_set_id "
            "AND binding.definition_id = occurrence.definition_id AND binding.eid = seed.id "
            "WHERE occurrence.id = seed.occurrence_id AND occurrence.commit_format = member.commit_format "
            "AND occurrence.commit_digest = member.commit_digest AND fs.status = 'present' "
            "AND fs.from_seq <= member.sequence "
            "AND (fs.to_seq IS NULL OR fs.to_seq > member.sequence)) LIMIT 1",
            (gen_id, gen_id),
        ).fetchone()
        if invalid_seed is not None:
            self._add("relational_invariants", "invariant_failure",
                      "lineage does not first appear at its exact seed occurrence",
                      table="lineage", record_id=invalid_seed["eid"])

        lineage_gap = self._conn.execute(
            "SELECT eid FROM (SELECT binding.eid, fs.from_seq, "
            "lag(fs.to_seq, 1, fs.from_seq) OVER (PARTITION BY binding.eid "
            "ORDER BY fs.from_seq, fs.id) AS previous_end "
            "FROM effective_file_state fs JOIN binding ON binding.binding_set_id = fs.binding_set_id "
            "WHERE fs.generation_id = ? AND fs.status = 'present') "
            "WHERE previous_end IS NOT NULL AND previous_end < from_seq LIMIT 1",
            (gen_id,),
        ).fetchone()
        if lineage_gap is not None:
            self._add("relational_invariants", "invariant_failure",
                      "lineage presence resumes after a gap",
                      table="file_state", record_id=lineage_gap["eid"])

        # 7. Terminal departure alignment
        missing_departure = self._conn.execute(
            "WITH closed_presence AS (SELECT binding.eid, max(fs.to_seq) AS end_seq "
            "FROM effective_file_state fs JOIN binding ON binding.binding_set_id = fs.binding_set_id "
            "WHERE fs.generation_id = ? AND fs.status = 'present' "
            "GROUP BY binding.eid HAVING count(fs.to_seq) = count(*)) "
            "SELECT eid FROM closed_presence WHERE NOT EXISTS (SELECT 1 FROM effective_departure dep "
            "WHERE dep.generation_id = ? AND dep.eid = closed_presence.eid "
            "AND dep.sequence = closed_presence.end_seq) LIMIT 1",
            (gen_id, gen_id),
        ).fetchone()
        if missing_departure is not None:
            self._add("relational_invariants", "invariant_failure",
                      "closed lineage presence lacks exact terminal departure",
                      table="departure", record_id=missing_departure["eid"])

        all_states = self._conn.execute(
            "SELECT * FROM effective_file_state WHERE generation_id = ? ORDER BY path, from_seq", (gen_id,),
        ).fetchall()
        # Build fast in-memory interval lookup for present states + per-EID open/max_end tracking
        present_by_path: dict[bytes, tuple[list[int], list[tuple[int, int | None, str, bytes, str, int, str]]]] = {}
        eid_still_open: set[str] = set()
        eid_max_end: dict[str, int] = {}
        bound_def_eid: set[tuple[str, str]] = set()
        for state in all_states:
            if state["status"] != "present":
                continue
            bnd_id = state["binding_set_id"]
            bnd_info = self._binding_sets.get(bnd_id) if bnd_id is not None else None
            if bnd_info is not None:
                to_seq = state["to_seq"]
                for def_id, b_eid in bnd_info[1].items():
                    bound_def_eid.add((def_id, b_eid))
                    if to_seq is None:
                        eid_still_open.add(b_eid)
                    else:
                        prev = eid_max_end.get(b_eid)
                        if prev is None or to_seq > prev:
                            eid_max_end[b_eid] = to_seq
            if bnd_id is not None and state["blob_format"] is not None:
                entry = present_by_path.get(state["path"])
                item = (
                    state["from_seq"], state["to_seq"], state["blob_format"],
                    state["blob_digest"], state["object_type"], state["mode"], bnd_id,
                )
                if entry is None:
                    present_by_path[state["path"]] = ([state["from_seq"]], [item])
                else:
                    entry[0].append(state["from_seq"])
                    entry[1].append(item)

        def _bound_occ_fast(seq: int, occ_id: str, expected_eid: str | None = None) -> str:
            member_commit = member_by_seq.get(seq)
            if member_commit is None:
                raise ValueError("sequence is not a generation member")
            occ = self._occurrences.get(occ_id)
            if occ is None:
                return self._store._bound_occurrence(gen_id, seq, occ_id, expected_eid)
            if occ.commit != member_commit:
                raise ValueError("occurrence is not at the selected member")
            path_entry = present_by_path.get(occ.path)
            if path_entry is None:
                raise ValueError("occurrence is not bound at the selected generation state")
            starts, items = path_entry
            idx = bisect_right(starts, seq) - 1
            while idx >= 0:
                from_s, to_s, bfmt, bdig, otype, mode, bnd_id = items[idx]
                if to_s is not None and to_s <= seq:
                    break
                if (bfmt, bdig, otype, mode) == (occ.blob.object_format, occ.blob.digest, occ.object_type, occ.mode):
                    bnd_info = self._binding_sets.get(bnd_id)
                    if bnd_info is None:
                        return self._store._bound_occurrence(gen_id, seq, occ_id, expected_eid)
                    found_eid = bnd_info[1].get(occ.definition_id)
                    if found_eid is not None:
                        if expected_eid is not None and found_eid != expected_eid:
                            raise ValueError("occurrence is not bound at the selected generation state")
                        return found_eid
                idx -= 1
            raise ValueError("occurrence is not bound at the selected generation state")

        for dep in self._conn.execute(
            "SELECT * FROM effective_departure WHERE generation_id = ?", (gen_id,),
        ).fetchall():
            self._counts["departures"] += 1
            try:
                seq = dep["sequence"]
                eid = dep["eid"]
                seed = self._lineages.get(eid)
                if seed is None or dep["occurrence_id"] not in self._occurrences or not self._binding_sets:
                    self._store._validate_departure(
                        gen_id, seq, eid, dep["occurrence_id"], dep["status"], dep["reason"],
                    )
                else:
                    if type(seq) is not int or seq <= 0 or seq >= (1 << 63):
                        raise ValueError("departure requires an in-scope parent")
                    if dep["status"] not in ("removed", "unknown") or not isinstance(dep["reason"], str) or not dep["reason"]:
                        raise ValueError("departure must be removed or unknown")
                    if seed.context_id != record["context_id"]:
                        raise ValueError("departure belongs to another context")
                    if seq not in member_by_seq:
                        raise ValueError("sequence is not a generation member")
                    _bound_occ_fast(seq - 1, dep["occurrence_id"], eid)
                    if eid in eid_still_open or eid_max_end.get(eid, -1) > seq:
                        raise ValueError("departure is terminal; EID is still present or returns later")
            except (IndexContractError, IndexStoreError, ValueError) as error:
                self._add("relational_invariants", "invariant_failure",
                          f"Invalid departure: {error}",
                          table="departure", record_id=dep["eid"])

        # 8. File state payloads, attached links & attached events
        if context is not None:
            valid_tree_entries = {
                ("blob", 0o100644), ("blob", 0o100755), ("blob", 0o120000),
                ("commit", 0o160000), ("tree", 0o040000),
            }
            for state in all_states:
                try:
                    path = state["path"]
                    status = state["status"]
                    blob = _row_oid(state, "blob")
                    object_type = state["object_type"]
                    mode = state["mode"]
                    parse_id = state["parse_id"]
                    binding_set = state["binding_set_id"]
                    if status not in ("present", "unknown", "removed"):
                        raise ValueError("invalid file_state status")
                    if blob is None:
                        if object_type is not None or mode is not None or parse_id is not None:
                            raise ValueError("missing blob cannot carry entry or parse metadata")
                    else:
                        if blob.object_format != context.anchor.object_format:
                            raise ValueError("blob object format disagrees with context")
                        if (object_type, mode) not in valid_tree_entries:
                            raise ValueError("invalid tree entry")
                    if status == "removed":
                        if blob is not None or parse_id is not None or binding_set is not None:
                            raise ValueError("removed entry must be empty")
                    if status == "unknown" and binding_set is not None:
                        raise ValueError("unknown population cannot carry bindings")
                    if parse_id is not None:
                        parse_res = self._parses.get(parse_id)
                        if parse_res is None:
                            self._store._validate_file_payload(
                                record["context_id"], path, status, blob,
                                object_type, mode, parse_id, binding_set,
                            )
                            continue
                        if (
                            parse_res.path != path
                            or parse_res.blob != blob
                            or parse_res.parse_fingerprint != context.parse_fingerprint
                            or object_type != "blob"
                            or mode not in (0o100644, 0o100755)
                        ):
                            raise ValueError("file parse path, blob, interpretation or entry type disagrees")
                    if status == "present":
                        if blob is None or parse_id is None or binding_set is None:
                            raise ValueError("present file requires blob, complete parse and bindings")
                        parse_res = self._parses.get(parse_id)
                        bnd_info = self._binding_sets.get(binding_set)
                        if parse_res is None or bnd_info is None:
                            self._store._validate_file_payload(
                                record["context_id"], path, status, blob,
                                object_type, mode, parse_id, binding_set,
                            )
                            continue
                        if not parse_res.complete or bnd_info[0] != parse_id:
                            raise ValueError("present binding set must belong to its complete parse")
                        if len(bnd_info[1]) != len(parse_res.definitions):
                            raise ValueError("file bindings have wrong context or incomplete definitions")
                        for b_eid in bnd_info[1].values():
                            seed = self._lineages.get(b_eid)
                            if seed is None or seed.context_id != record["context_id"]:
                                raise ValueError("file bindings have wrong context or incomplete definitions")
                except (IndexContractError, IndexStoreError, ValueError) as error:
                    self._add("relational_invariants", "invariant_failure",
                              f"Invalid file_state payload: {error}",
                              table="file_state", record_id=str(state["id"]))

            def _check_edge_fast(parent: GitOid, commit: GitOid) -> None:
                if parent.object_format != commit.object_format:
                    raise ValueError("edge object formats disagree")
                c_info = self._commits.get(commit.fields())
                if c_info is None or parent.fields() not in self._commits:
                    self._store._edge(parent, commit)
                    return
                if not c_info[1] or c_info[1][0] != parent:
                    raise ValueError("edge is not the actual first-parent edge")

            def _check_endpoint_fast(occ_id: str, commit: GitOid) -> tuple[EntityDefinition, ParseResult]:
                occ = self._occurrences.get(occ_id)
                if occ is None:
                    raise ValueError("occurrence evidence is missing")
                def_entry = self._definitions_by_id.get(occ.definition_id)
                if def_entry is None:
                    raise ValueError("definition evidence is missing")
                if occ.commit != commit or def_entry[1].parse_fingerprint != context.parse_fingerprint:
                    raise ValueError("endpoint commit or interpretation disagrees")
                return def_entry

            attached_link_rows = self._conn.execute(
                "SELECT link_id FROM effective_generation_link WHERE generation_id = ?", (gen_id,),
            ).fetchall()
            attached_link_ids = {row["link_id"] for row in attached_link_rows}

            for attached in attached_link_rows:
                link_id = attached["link_id"]
                try:
                    link = self._links.get(link_id)
                    if link is None:
                        link = self._store._link(link_id)
                        self._store._link_sequence(gen_id, link)
                        continue
                    if record["context_id"] != link.context_id:
                        raise ValueError("link belongs to another context")
                    _check_edge_fast(link.parent, link.commit)
                    src_def, src_parse = _check_endpoint_fast(link.source, link.parent)
                    dst_def, dst_parse = _check_endpoint_fast(link.destination, link.commit)
                    if link.status is LinkStatus.ACCEPTED:
                        if src_def.kind != dst_def.kind or src_def.synthetic_root != dst_def.synthetic_root:
                            raise ValueError("accepted link cannot change definition kind or root role")
                        if src_parse.language != dst_parse.language:
                            raise ValueError("accepted link cannot change language")
                    seq = seq_by_commit.get(link.commit.fields())
                    if seq is None or seq <= 0:
                        raise ValueError("link edge is outside generation membership")
                    if member_by_seq.get(seq - 1) != link.parent:
                        raise ValueError("link parent is not the previous member")
                    src_eid = _bound_occ_fast(seq - 1, link.source)
                    dst_eid = _bound_occ_fast(seq, link.destination)
                    if link.status is LinkStatus.ACCEPTED and src_eid != dst_eid:
                        raise ValueError("accepted link endpoints must carry the same EID")
                except (IndexContractError, IndexStoreError, ValueError) as error:
                    self._add("relational_invariants", "invariant_failure",
                              f"Invalid attached link: {error}",
                              table="generation_link", record_id=link_id)

            for attached in self._conn.execute(
                "SELECT sequence, event_id FROM effective_generation_event WHERE generation_id = ?", (gen_id,),
            ).fetchall():
                event_id = attached["event_id"]
                seq = attached["sequence"]
                try:
                    event = self._events.get(event_id)
                    if event is None:
                        event = self._store._event(event_id)
                        self._store._event_sequence(gen_id, seq, event)
                        if event.decision_id is not None and event.decision_id not in attached_link_ids:
                            raise ValueError("event decision is not attached in generation_link")
                        continue
                    member_commit = member_by_seq.get(seq)
                    if member_commit is None or record["context_id"] != event.context_id or member_commit != event.commit:
                        raise ValueError("event context or commit disagrees with generation member")
                    seed = self._lineages.get(event.eid)
                    if seed is None or seed.context_id != event.context_id:
                        raise ValueError("event and lineage contexts disagree")
                    c_info = self._commits.get(event.commit.fields())
                    parents = c_info[1] if c_info is not None else self._store._parents(event.commit)
                    if event.parent is None:
                        if (
                            event.source is not None
                            or event.commit != context.anchor
                            or (bool(parents) and context.boundary == "root")
                        ):
                            raise ValueError("parentless event must observe the context anchor without a source")
                    else:
                        _check_edge_fast(event.parent, event.commit)
                    if seq > 0 and event.parent != member_by_seq.get(seq - 1):
                        raise ValueError("event parent is not the previous member")
                    matched = False
                    if event.source is not None:
                        if seq <= 0 or event.parent is None:
                            raise ValueError("event source is outside generation membership")
                        src_def, _ = _check_endpoint_fast(event.source, event.parent)
                        matched = matched or event.source == seed.occurrence_id or (src_def.id, event.eid) in bound_def_eid
                        _bound_occ_fast(seq - 1, event.source, event.eid)
                    if event.destination is not None:
                        dst_def, _ = _check_endpoint_fast(event.destination, event.commit)
                        matched = matched or event.destination == seed.occurrence_id or (dst_def.id, event.eid) in bound_def_eid
                        _bound_occ_fast(seq, event.destination, event.eid)
                    if not matched:
                        raise ValueError("event endpoints do not belong to its lineage seed or bindings")
                    if event.decision_id is not None:
                        decision = self._links.get(event.decision_id)
                        if decision is None:
                            decision = self._store._link(event.decision_id)
                        if (
                            decision.status is not LinkStatus.ACCEPTED
                            or (decision.context_id, decision.parent, decision.commit, decision.source, decision.destination)
                            != (event.context_id, event.parent, event.commit, event.source, event.destination)
                        ):
                            raise ValueError("event decision must be the matching accepted edge and endpoints")
                        if event.decision_id not in attached_link_ids:
                            raise ValueError("event decision is not attached in generation_link")
                except (IndexContractError, IndexStoreError, ValueError) as error:
                    self._add("relational_invariants", "invariant_failure",
                              f"Invalid attached event: {error}",
                              table="generation_event", record_id=event_id)

        return "pass" if len(self._findings) == before else "fail"

    def _check_sources(self) -> str:
        if not self._source_check:
            return "skipped"
        if self._repository is None:
            self._add("source_check", "source_unavailable",
                      "Committed repository is required for source_check")
            return "fail"
        before = len(self._findings)
        gen_id = self._generation_id

        # 1. Verify every membership commit exists in Git and matches stored commit_object
        for member in self._conn.execute(
            "SELECT commit_format, commit_digest FROM effective_membership "
            "WHERE generation_id = ? ORDER BY sequence", (gen_id,),
        ):
            oid = GitOid(member["commit_format"], member["commit_digest"])
            stored = self._commits.get(oid.fields())
            try:
                committed = self._repository.commit(oid)
            except GitObjectError as error:
                code = "source_unavailable" if error.code in (
                    "object_missing", "object_unavailable",
                ) else "verification_failed"
                self._add("source_check", code,
                          f"Commit {oid.digest.hex()} unavailable or invalid in Git: {error}",
                          table="commit_object", record_id=oid.digest.hex())
                continue
            self._counts["commits_source_checked"] += 1
            if stored is not None:
                tree_oid, parents, message = stored
                if (committed.tree, committed.parents, committed.message) != (tree_oid, parents, message):
                    self._add("source_check", "verification_failed",
                              f"Stored commit_object disagrees with Git commit {oid.digest.hex()}",
                              table="commit_object", record_id=oid.digest.hex())

        # 2. Group parse_results by unique Git blob so each blob is read once
        parses_by_blob: dict[tuple[str, bytes], list[ParseResult]] = {}
        for parse_res in self._parses.values():
            parses_by_blob.setdefault(parse_res.blob.fields(), []).append(parse_res)

        checked_blobs: set[tuple[str, bytes]] = set()
        for blob_key, parse_list in sorted(parses_by_blob.items()):
            checked_blobs.add(blob_key)
            blob_oid = GitOid(*blob_key)
            blob_hex = blob_oid.digest.hex()
            needs_bytes = any(pr.complete for pr in parse_list)
            if needs_bytes:
                try:
                    git_obj = self._repository.read_object(blob_oid)
                except GitObjectError as error:
                    code = "source_unavailable" if error.code in (
                        "object_missing", "object_unavailable",
                    ) else "verification_failed"
                    self._add("source_check", code,
                              f"Blob {blob_hex} failed Git read: {error}",
                              table="parse_result", record_id=blob_hex)
                    continue
                if git_obj is None:
                    self._add("source_check", "source_unavailable",
                              f"Committed blob {blob_hex} is missing from local Git repository",
                              table="parse_result", record_id=blob_hex)
                    continue
                if git_obj.object_type != "blob":
                    self._add("source_check", "verification_failed",
                              f"Git object {blob_hex} has type {git_obj.object_type!r}, expected 'blob'",
                              table="parse_result", record_id=blob_hex)
                    continue
                self._counts["blobs_checked"] += 1
                data = git_obj.data
                for parse_res in parse_list:
                    if len(data) != parse_res.byte_length:
                        self._add("source_check", "verification_failed",
                                  f"parse_result byte_length ({parse_res.byte_length}) disagrees "
                                  f"with Git blob size ({len(data)})",
                                  table="parse_result", record_id=parse_res.id)
                        continue
                    if not parse_res.complete:
                        continue
                    for definition in parse_res.definitions:
                        version = self._versions.get(definition.version_id)
                        if version is None:
                            continue
                        start, end = definition.span.start_byte, definition.span.end_byte
                        if not (0 <= start <= end <= len(data)):
                            self._add("source_check", "verification_failed",
                                      f"Definition byte span [{start}:{end}] exceeds blob length {len(data)}",
                                      table="definition", record_id=definition.id)
                            continue
                        actual_digest = blake2b(data[start:end], digest_size=32).digest()
                        self._counts["slices_checked"] += 1
                        if actual_digest != version[3]:
                            self._add("source_check", "verification_failed",
                                      f"Sliced Git source digest disagrees with version.source_digest",
                                      table="version", record_id=definition.version_id)
            else:
                try:
                    info = self._repository.object_info(blob_oid)
                except GitObjectError as error:
                    self._add("source_check", "source_unavailable",
                              f"Blob metadata {blob_hex} unavailable: {error}",
                              table="parse_result", record_id=blob_hex)
                    continue
                if info is None:
                    self._add("source_check", "source_unavailable",
                              f"Committed blob {blob_hex} is missing from local Git repository",
                              table="parse_result", record_id=blob_hex)
                    continue
                if info.object_type != "blob":
                    self._add("source_check", "verification_failed",
                              f"Git object {blob_hex} has type {info.object_type!r}, expected 'blob'",
                              table="parse_result", record_id=blob_hex)
                    continue
                self._counts["blobs_checked"] += 1
                for parse_res in parse_list:
                    if info.size != parse_res.byte_length:
                        self._add("source_check", "verification_failed",
                                  f"parse_result byte_length ({parse_res.byte_length}) disagrees "
                                  f"with Git blob size ({info.size})",
                                  table="parse_result", record_id=parse_res.id)

        # 3. Check any remaining non-parsed file_state blobs (symlinks/unparsed entries; skip gitlink commits)
        for row in self._conn.execute(
            "SELECT DISTINCT blob_format, blob_digest, object_type FROM effective_file_state "
            "WHERE generation_id = ? AND blob_format IS NOT NULL AND object_type != 'commit'",
            (gen_id,),
        ):
            blob_key = (row["blob_format"], row["blob_digest"])
            if blob_key in checked_blobs:
                continue
            checked_blobs.add(blob_key)
            blob_oid = GitOid(*blob_key)
            blob_hex = blob_oid.digest.hex()
            try:
                info = self._repository.object_info(blob_oid)
            except GitObjectError as error:
                self._add("source_check", "source_unavailable",
                          f"Object metadata {blob_hex} unavailable: {error}",
                          table="file_state", record_id=blob_hex)
                continue
            if info is None:
                self._add("source_check", "source_unavailable",
                          f"Committed {row['object_type']} {blob_hex} is missing from local Git repository",
                          table="file_state", record_id=blob_hex)
                continue
            if info.object_type != row["object_type"]:
                self._add("source_check", "verification_failed",
                          f"Git object {blob_hex} has type {info.object_type!r}, expected {row['object_type']!r}",
                          table="file_state", record_id=blob_hex)
                continue
            self._counts["blobs_checked"] += 1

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
        policy_ok = (
            _check_policy_compatibility(self._context)
            if self._context is not None else False
        )
        error_code: str | None = None
        if self._findings:
            present_codes = {f.code for f in self._findings}
            for candidate in _FAILURE_PRIORITY:
                if candidate in present_codes:
                    error_code = candidate
                    break
            else:
                error_code = self._findings[0].code
            status = "source_unavailable" if error_code == "source_unavailable" else "verification_failed"
        else:
            status = "verified"

        return VerificationReport(
            status=status,
            generation=self._generation_id,
            scope=record["scope"],
            source_checked=self._source_check,
            policy_compatible=policy_ok,
            checks=checks,
            counts=dict(self._counts),
            findings=tuple(self._findings),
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
    return _GenerationVerifier(
        store, generation_id, repository=repository, source_check=source_check,
    ).run(record)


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
        "FROM effective_coverage WHERE generation_id = ?",
        (generation_id,),
    ).fetchone()
    assert row is not None
    availability = "unchecked"
    if source_checked:
        availability = "verified" if source_status == "pass" else "failed"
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
    """Open the index read-only, pin a snapshot, and verify the target generation.

    Returns ``(report, generation_record, context, coverage)`` so CLI/API callers
    can populate envelope provenance from the same read snapshot.
    """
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
        verifier = _GenerationVerifier(
            store, selected, repository=repository, source_check=source_check,
        )
        report = verifier.run(record)
        coverage = _coverage_summary(
            store.connection,
            selected,
            verifier._context,
            source_checked=source_check,
            source_status=report.checks["source_check"],
        )
        return report, record, verifier._context, coverage
