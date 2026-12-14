"""Read-only, generation-pinned queries over persisted entity lineage."""

from __future__ import annotations

import base64
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from hashlib import blake2b
import json
import re
import sqlite3
from typing import Any, Iterator

from ..vcs.git import CommittedRepo, GitObjectError, Repo
from . import evidence, matching, model
from .model import (
	EntityDefinition, EntityOccurrence, EntityVersion, GitOid, IdentityContext,
	IndexContractError, LineageSeed, PageCounts, SourceSpan, _identifier, _path,
	canonical_encode, content_id, decode_stored_fields,
)
from .store import IndexStore, IndexStoreError, _dump, _load, _record_errors, _storage_errors


class QueryError(RuntimeError):
	"""A classified query refusal, without any automatic build or repair."""

	def __init__(self, code: str, message: str) -> None:
		self.code = code
		super().__init__(message)


@contextmanager
def _query_errors() -> Iterator[None]:
	try:
		with _record_errors():
			yield
	except IndexStoreError as error:
		raise QueryError(error.code, str(error)) from error


def _check(condition: bool, message: str) -> None:
	if not condition:
		raise QueryError("corrupt", message)


def _oid_json(oid: GitOid | None) -> dict[str, str] | None:
	return None if oid is None else {"object_format": oid.object_format, "hex": oid.digest.hex()}


def _json_oid(value: Any) -> GitOid:
	if (type(value) is not dict or set(value) != {"object_format", "hex"}
			or type(value["object_format"]) is not str or type(value["hex"]) is not str
			or re.fullmatch(r"[0-9a-f]+", value["hex"]) is None):
		raise QueryError("invalid_source", "Expected an exact object-format-qualified Git ID")
	return GitOid.from_hex(value["object_format"], value["hex"])


def open_index(
	repository: CommittedRepo, scope: str = "default", generation: str | None = None,
) -> IndexSession:
	"""Open an existing publication and immediately pin its read snapshot."""
	return IndexSession(repository, scope=scope, generation=generation)


class IndexSession:
	"""An owned read-only snapshot; the caller retains ownership of the repository."""

	def __init__(
		self, repository: CommittedRepo, scope: str = "default", generation: str | None = None,
	) -> None:
		self._stack = ExitStack()
		self._closed = False
		self._coverage_cache: OrderedDict[int, dict[str, Any]] = OrderedDict()
		self._parse_cache: OrderedDict[str, tuple[int, str, tuple]] = OrderedDict()
		self._repository = repository
		try:
			with _query_errors():
				if type(scope) is not str or not scope:
					raise QueryError("not_built", "Select a nonempty published scope")
				if generation is not None and (type(generation) is not str or not generation):
					raise QueryError("generation_gone", "Select an existing generation")
				self._store = self._stack.enter_context(
					IndexStore.open(IndexStore.locate(repository), read_only=True),
				)
				self._stack.enter_context(self._store.snapshot())
				selected = generation if generation is not None else self._store.published_generation(scope)
				if selected is None:
					raise QueryError("not_built", "The selected scope has no published index")
				record = self._store.generation(selected)
				if record["scope"] != scope:
					raise QueryError("outside_scope", "Generation belongs to a different scope")
				if record["state"] != "published":
					raise QueryError("not_built", "Generation has not been published")
				self.scope = scope
				self.generation = selected
				self.context: IdentityContext = self._store._context(record["context_id"])
				self.tip: GitOid = record["tip"]
				self._check_policy()
				tip, self._tip_sequence = self._at(self.tip)
				_check(tip == self.tip, "Published tip is not a member")
				anchor = self._store._member(self.generation, 0)
				_check(self._store._row_oid(anchor, "commit") == self.context.anchor,
					   "Published anchor disagrees with its context")
				self._store.connection.create_function(
					"gita_query_occurrence", 8, self._occurrence_id, deterministic=True,
				)
		except BaseException as error:
			try:
				self.close()
			except BaseException as cleanup:
				error.add_note(f"Query cleanup also failed: {cleanup}")
			raise

	def _check_policy(self) -> None:
		limits = dict(self.context.limits)
		_check(set(limits) == {"max_blob_bytes", "max_definitions", "max_representation_bytes",
							   "max_candidates", "max_pairs"}, "Invalid saved deterministic limits")
		parse_limits = evidence.EvidenceLimits(
			max_blob_bytes=limits["max_blob_bytes"], max_definitions=limits["max_definitions"],
			max_representation_bytes=limits["max_representation_bytes"],
		)
		try:
			parse_fp = evidence.parse_fingerprint(parse_limits)
		except IndexContractError as error:
			raise QueryError(error.code, str(error)) from error
		if parse_fp != self.context.parse_fingerprint:
			raise QueryError("parse_mismatch", "Installed parse policy differs from this generation")
		_check(0 <= limits["max_candidates"] <= 64 and 0 <= limits["max_pairs"] <= 10000,
			   "Invalid saved matching limits")
		manifest = matching.match_manifest(limits["max_candidates"], limits["max_pairs"])
		if matching.match_fingerprint(manifest) != self.context.match_fingerprint:
			raise QueryError("match_mismatch", "Installed matching policy differs from this generation")

	def __enter__(self) -> IndexSession:
		self._ensure_open()
		return self

	def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
		self.close()

	def close(self) -> None:
		if not self._closed:
			self._closed = True
			self._coverage_cache.clear()
			self._parse_cache.clear()
			with _query_errors():
				self._stack.close()

	def _ensure_open(self) -> None:
		if self._closed:
			raise QueryError("query_closed", "Index session is closed")

	@contextmanager
	def _reading(self) -> Iterator[None]:
		self._ensure_open()
		with _query_errors(), _storage_errors(self._store.path):
			yield

	def _one(self, sql: str, parameters: tuple = ()) -> sqlite3.Row | None:
		cursor = self._store.connection.execute(sql, parameters)
		try:
			return cursor.fetchone()
		finally:
			cursor.close()

	def _parse_meta(self, parse_id: str) -> tuple[int, str]:
		cached = self._parse_cache.get(parse_id)
		if cached is not None:
			self._parse_cache.move_to_end(parse_id)
			return cached
		row = self._one(
			"SELECT byte_length, language FROM parse_result WHERE id = ?",
			(parse_id,),
		)
		_check(row is not None and row["language"] is not None, "Missing definition parse")
		assert row is not None
		entry = (row["byte_length"], row["language"])
		self._parse_cache[parse_id] = entry
		if len(self._parse_cache) > 256:
			self._parse_cache.popitem(last=False)
		return entry

	def _at(self, at: GitOid | str | None) -> tuple[GitOid, int]:
		if at is None:
			oid = self.tip
		elif type(at) is str:
			try:
				oid = self._repository.resolve(at)
			except GitObjectError as error:
				raise QueryError("outside_scope", "Revision is unavailable in this generation") from error
		elif type(at) is GitOid:
			oid = at
		else:
			raise QueryError("outside_scope", "Expected a committed revision or GitOid")
		row = self._one(
			"SELECT sequence FROM effective_membership WHERE generation_id = ? AND commit_format = ? AND commit_digest = ?",
			(self.generation, *oid.fields()),
		)
		if row is None:
			raise QueryError("outside_scope", "Commit is not a member of this generation")
		return oid, row["sequence"]

	def _identity(self, eid: str) -> LineageSeed:
		try:
			_identifier(eid, ("eid1", "oeid1"))
		except IndexContractError as error:
			raise QueryError("invalid_identity", str(error)) from error
		row = self._one(
			"SELECT * FROM lineage WHERE id = ? AND context_id = ? AND (EXISTS ("
			"SELECT 1 FROM binding JOIN file_state ON file_state.binding_set_id = binding.binding_set_id "
			"JOIN generation_ancestor ga ON ga.ancestor_id = file_state.generation_id "
			"WHERE binding.eid = lineage.id AND ga.generation_id = ?) OR EXISTS ("
			"SELECT 1 FROM event JOIN generation_event ON generation_event.event_id = event.id "
			"JOIN generation_ancestor ga ON ga.ancestor_id = generation_event.generation_id "
			"WHERE event.eid = lineage.id AND ga.generation_id = ?) OR EXISTS ("
			"SELECT 1 FROM departure JOIN generation_ancestor ga ON ga.ancestor_id = departure.generation_id "
			"WHERE departure.eid = lineage.id AND ga.generation_id = ?))",
			(eid, self.context.id, self.generation, self.generation, self.generation),
		)
		if row is None:
			raise QueryError("identity_outside_scope", "Identity is not in this generation's population")
		seed = LineageSeed(
			row["context_id"],
			self._store._row_oid(row, "commit"),
			row["occurrence_id"],
			row["reason"],
			row["evidence_digest"],
		)
		_check(seed.id == eid, "Lineage columns disagree with stored identity")
		return seed

	def _definition(self, identifier: str) -> tuple[EntityDefinition, EntityVersion]:
		row = self._store._definition(identifier)
		definition = EntityDefinition(
			row["parse_id"], row["version_id"],
			SourceSpan(row["start_byte"], row["end_byte"], row["start_line"], row["end_line"]),
			row["kind"], _load(row["names_json"]), row["parent_id"],
			_load(row["discriminator_json"]), bool(row["synthetic_root"]),
		)
		_check(definition.id == identifier and definition.names[-1] == row["terminal_name"]
			   and row["synthetic_root"] in (0, 1) and row["status"] == "complete"
			   and row["parse_fp"] == self.context.parse_fingerprint,
			   "Definition columns disagree with its identity or interpretation")
		blob = GitOid(row["blob_format"], row["blob_digest"])
		_check(definition.parse_id == content_id("par1", (row["parse_fp"], blob.fields(), row["path"])),
			   "Definition parse key disagrees with its blob and path")
		byte_length, language = self._parse_meta(definition.parse_id)
		_check(definition.span.end_byte <= byte_length,
			   "Definition bounds exceed saved parse byte length")
		version = self._store.get_version(definition.version_id)
		_check(version is not None, "Missing definition version")
		assert version is not None
		_check(version.kind == definition.kind and version.parse_fingerprint == row["parse_fp"]
			   and version.language == language, "Definition version disagrees with parse evidence")
		return definition, version

	@staticmethod
	def _occurrence_id(
		commit_format: str, commit_digest: bytes, path: bytes, blob_format: str,
		blob_digest: bytes, object_type: str, mode: int, definition_id: str,
	) -> str:
		return EntityOccurrence(GitOid(commit_format, commit_digest), path,
								GitOid(blob_format, blob_digest), object_type, mode, definition_id).id

	def _occurrence(self, state: sqlite3.Row, definition_id: str, commit: GitOid) -> dict[str, Any]:
		definition, unused_version = self._definition(definition_id)
		blob = GitOid(state["blob_format"], state["blob_digest"])
		_check(state["generation_id"] == self.generation and state["status"] == "present"
			   and state["parse_id"] == definition.parse_id
			   and definition.parse_id == content_id("par1", (self.context.parse_fingerprint, blob.fields(), state["path"]))
			   and state["object_type"] == "blob" and state["mode"] in (0o100644, 0o100755),
			   "Occurrence does not identify its exact active regular file")
		occurrence = EntityOccurrence(commit, state["path"], blob, state["object_type"], state["mode"], definition.id)
		try:
			display = occurrence.path.decode("utf-8", errors="strict")
		except UnicodeDecodeError:
			display = None
		return {
			"id": occurrence.id, "generation": self.generation, "commit": _oid_json(commit),
			"path_bytes_b64": base64.b64encode(occurrence.path).decode("ascii"), "path": display,
			"blob": _oid_json(blob), "object_type": occurrence.object_type, "mode": occurrence.mode,
			"definition_id": definition.id, "names": list(definition.names),
			"span": {"start_byte": definition.span.start_byte, "end_byte": definition.span.end_byte,
					 "start_line": definition.span.start_line, "end_line": definition.span.end_line},
		}

	def _bound_state(self, commit: GitOid, path: bytes, definition_id: str) -> sqlite3.Row:
		unused_oid, sequence = self._at(commit)
		row = self._one(
			"SELECT file_state.*, binding.eid FROM effective_file_state AS file_state "
			"JOIN binding ON binding.binding_set_id = file_state.binding_set_id "
			"JOIN lineage ON lineage.id = binding.eid WHERE file_state.generation_id = ? "
			"AND file_state.path = ? AND file_state.from_seq <= ? "
			"AND (file_state.to_seq IS NULL OR file_state.to_seq > ?) "
			"AND file_state.status = 'present' AND binding.definition_id = ? AND lineage.context_id = ?",
			(self.generation, path, sequence, sequence, definition_id, self.context.id),
		)
		_check(row is not None, "Occurrence is not bound at this generation member")
		assert row is not None
		return row

	def _stored_occurrence_with_eid(self, identifier: str, eid: str | None = None) -> tuple[dict[str, Any], str]:
		row = self._store._required("occurrence", identifier)
		occurrence = EntityOccurrence(
			self._store._row_oid(row, "commit"), row["path"],
			self._store._row_oid(row, "blob"), row["object_type"],
			row["mode"], row["definition_id"],
		)
		_check(occurrence.id == identifier, "Stored occurrence columns disagree with its identity")
		state = self._bound_state(occurrence.commit, occurrence.path, occurrence.definition_id)
		_check(eid is None or state["eid"] == eid, "Occurrence belongs to another identity")
		result = self._occurrence(state, occurrence.definition_id, occurrence.commit)
		_check(result["id"] == identifier, "Stored occurrence disagrees with the active file state")
		return result, state["eid"]

	def _stored_occurrence(self, identifier: str, eid: str | None = None) -> dict[str, Any]:
		result, _ = self._stored_occurrence_with_eid(identifier, eid)
		return result

	def _state(self, eid: str, commit: GitOid, sequence: int) -> dict[str, Any]:
		seed = self._identity(eid)
		unused_oid, seed_sequence = self._at(seed.commit)
		result: dict[str, Any] = {"eid": eid, "state": "unknown", "occurrence": None,
								  "reason": "no_complete_evidence", "last_known_occurrence": None}
		if sequence < seed_sequence:
			result.update(state="absent" if eid.startswith("eid1_") else "unknown",
						  reason="before_birth" if eid.startswith("eid1_") else "before_observation")
			return result
		cursor = self._store.connection.execute(
			"SELECT file_state.*, binding.definition_id FROM binding "
			"JOIN effective_file_state AS file_state "
			"ON file_state.binding_set_id = binding.binding_set_id WHERE binding.eid = ? "
			"AND file_state.generation_id = ? AND file_state.status = 'present' AND file_state.from_seq <= ? "
			"AND (file_state.to_seq IS NULL OR file_state.to_seq > ?) LIMIT 2",
			(eid, self.generation, sequence, sequence),
		)
		try:
			active = cursor.fetchall()
		finally:
			cursor.close()
		_check(len(active) <= 1, "Identity has multiple active bindings")
		if active:
			result.update(state="present", reason=None,
						  occurrence=self._occurrence(active[0], active[0]["definition_id"], commit))
			return result
		departure = self._one(
			"SELECT * FROM effective_departure WHERE generation_id = ? AND eid = ? AND sequence <= ?",
			(self.generation, eid, sequence),
		)
		if departure is not None:
			last = self._stored_occurrence(departure["occurrence_id"], eid)
			unused_oid, last_sequence = self._at(_json_oid(last["commit"]))
			_check(last_sequence == departure["sequence"] - 1, "Departure has an incorrect source member")
			result.update(state=departure["status"], reason=departure["reason"], last_known_occurrence=last)
		return result

	def state_at(self, eid: str, at: GitOid | str | None = None) -> dict[str, Any]:
		with self._reading():
			commit, sequence = self._at(at)
			return self._state(eid, commit, sequence)

	def resolve_occurrence(
		self, occurrence_id: str, *, at: GitOid | str | None = None,
	) -> tuple[dict[str, Any], str]:
		"""Resolve an exact or 8+ hex prefix ``occ1_`` ID within this generation."""
		with self._reading():
			if type(occurrence_id) is not str or re.fullmatch(r"occ1_[0-9a-f]{8,64}", occurrence_id) is None:
				raise QueryError("invalid_source", "Occurrence ID must be occ1_ followed by 8 to 64 lowercase hex digits")
			exact = len(occurrence_id.split("_")[1]) == 64
			if exact:
				predicate, params = "occurrence.id = ?", (occurrence_id,)
			else:
				predicate, params = "occurrence.id >= ? AND occurrence.id < ?", (occurrence_id, occurrence_id + "g")
			cursor = self._store.connection.execute(
				f"SELECT occurrence.id FROM occurrence "
				f"JOIN effective_membership AS membership ON membership.generation_id = ? "
				f"AND membership.commit_format = occurrence.commit_format "
				f"AND membership.commit_digest = occurrence.commit_digest "
				f"WHERE {predicate} ORDER BY occurrence.id LIMIT 2",
				(self.generation, *params),
			)
			try:
				rows = cursor.fetchall()
			finally:
				cursor.close()
			matches: list[tuple[dict[str, Any], str]] = []
			for row in rows:
				try:
					matches.append(self._stored_occurrence_with_eid(row["id"]))
				except QueryError:
					continue
			if len(matches) == 1:
				return matches[0]
			if len(matches) > 1:
				raise QueryError("ambiguous", "More than one occurrence matches this prefix")

			# Occurrences from resolve/state_at/entities_in on unchanged files are
			# derived at the requested commit rather than persisted in `occurrence`.
			commit, sequence = self._at(at)
			cursor = self._store.connection.execute(
				"SELECT file_state.*, binding.definition_id, binding.eid, "
				"gita_query_occurrence(?, ?, file_state.path, file_state.blob_format, "
				"file_state.blob_digest, file_state.object_type, file_state.mode, binding.definition_id) AS occ_id "
				"FROM effective_file_state AS file_state JOIN binding ON binding.binding_set_id = file_state.binding_set_id "
				"JOIN lineage ON lineage.id = binding.eid "
				"WHERE file_state.generation_id = ? AND file_state.status = 'present' "
				"AND file_state.from_seq <= ? AND (file_state.to_seq IS NULL OR file_state.to_seq > ?) "
				"AND lineage.context_id = ?",
				(*commit.fields(), self.generation, sequence, sequence, self.context.id),
			)
			try:
				live_matches: list[tuple[dict[str, Any], str]] = []
				for row in cursor:
					occ_id = row["occ_id"]
					if (exact and occ_id == occurrence_id) or (not exact and occ_id.startswith(occurrence_id)):
						live_matches.append((self._occurrence(row, row["definition_id"], commit), row["eid"]))
						if len(live_matches) > 1:
							raise QueryError("ambiguous", "More than one occurrence matches this prefix")
			finally:
				cursor.close()
			if not live_matches:
				raise QueryError("not_found", "No occurrence matches this identifier in the selected generation")
			return live_matches[0]

	def source(self, reference: dict[str, Any] | str, *, at: GitOid | str | None = None) -> bytes:
		with self._reading():
			try:
				if type(reference) is str:
					resolved, _ = self.resolve_occurrence(reference, at=at)
					return self.source(resolved)
				full_keys = {"id", "generation", "commit", "path_bytes_b64", "path", "blob",
							 "object_type", "mode", "definition_id", "names", "span"}
				compact_keys = {"id", "generation", "commit", "path", "names", "span"}
				compact_raw_keys = compact_keys | {"path_bytes_b64"}
				if type(reference) is not dict:
					raise QueryError("invalid_source", "Expected an occurrence reference or occ1_ identifier")
				keys = set(reference)
				is_compact = (
					keys == compact_keys
					or (keys == compact_raw_keys and reference.get("path") is None)
				)
				if keys != full_keys and not is_compact:
					raise QueryError("invalid_source", "Expected a complete or compact occurrence reference")
				if (reference["generation"] != self.generation or type(reference["generation"]) is not str
						or type(reference["names"]) is not list
						or any(type(name) is not str for name in reference["names"])
						or (reference["path"] is not None and type(reference["path"]) is not str)):
					raise QueryError("invalid_source", "Invalid occurrence metadata")
				_identifier(reference["id"], ("occ1",))
				commit = _json_oid(reference["commit"])
				span_fields = reference["span"]
				if type(span_fields) is not dict or set(span_fields) != {"start_byte", "end_byte", "start_line", "end_line"}:
					raise QueryError("invalid_source", "Invalid occurrence bounds")
				span = SourceSpan(span_fields["start_byte"], span_fields["end_byte"],
								  span_fields["start_line"], span_fields["end_line"])
				if keys == full_keys:
					if (type(reference["mode"]) is not int or type(reference["object_type"]) is not str
							or type(reference["path_bytes_b64"]) is not str):
						raise QueryError("invalid_source", "Invalid occurrence metadata")
					_identifier(reference["definition_id"], ("def1",))
					blob = _json_oid(reference["blob"])
					path = base64.b64decode(reference["path_bytes_b64"], validate=True)
					_path(path)
					state = self._bound_state(commit, path, reference["definition_id"])
					expected = self._occurrence(state, reference["definition_id"], commit)
					if reference != expected:
						raise QueryError("invalid_source", "Occurrence does not match the selected generation state")
					mode = reference["mode"]
					definition_id = reference["definition_id"]
				else:
					expected, _ = self.resolve_occurrence(reference["id"], at=commit)
					for key, value in reference.items():
						if expected.get(key) != value:
							raise QueryError("invalid_source", "Occurrence does not match the selected generation state")
					blob = _json_oid(expected["blob"])
					path = base64.b64decode(expected["path_bytes_b64"], validate=True)
					mode = expected["mode"]
					definition_id = expected["definition_id"]
				unused_definition, version = self._definition(definition_id)
			except QueryError as error:
				if error.code == "invalid_source":
					raise
				raise QueryError("invalid_source", str(error)) from error
			except (ValueError, TypeError, KeyError, OverflowError) as error:
				raise QueryError("invalid_source", "Malformed occurrence reference") from error
			try:
				source = self._repository.source(commit, path, blob, mode, span.start_byte, span.end_byte)
			except (GitObjectError, OSError) as error:
				raise QueryError("source_unavailable", "Committed source bytes are unavailable") from error
			if blake2b(source, digest_size=32).digest() != version.source_digest:
				raise QueryError("source_unavailable", "Committed bytes disagree with the stored source digest")
			return source

	def entity(
		self, token: str, *, at: GitOid | str | None = None, historical: bool = False,
		include_source: bool = True, limit: int = 20,
	) -> dict[str, Any]:
		"""One-shot identity, lifecycle state, occurrence, and optional exact committed source."""
		with self._reading():
			self._limit(limit)
			if type(token) is not str or not token:
				raise QueryError("invalid_query", "Expected a nonempty entity token or occ1_ identifier")
			if type(historical) is not bool or type(include_source) is not bool:
				raise QueryError("invalid_query", "historical and include_source must be booleans")
			commit, sequence = self._at(at)
			if token.startswith("occ1_"):
				occurrence, eid = self.resolve_occurrence(token, at=commit)
				state = self._state(eid, commit, sequence)
				entry: dict[str, Any] = {
					"eid": eid,
					"lifecycle": state["state"],
					"occurrence": occurrence,
					"last_known_occurrence": state["last_known_occurrence"],
				}
				origin = self._seed_origin(eid)
				if origin is not None:
					entry["origin"] = origin
				if include_source:
					raw = self.source(occurrence)
					try:
						content, encoding = raw.decode("utf-8", errors="strict"), "utf-8"
					except UnicodeDecodeError:
						content, encoding = base64.b64encode(raw).decode("ascii"), "base64"
					entry["source"] = {"content": content, "encoding": encoding, "byte_length": len(raw)}
				return self._page([entry], 1, None, "unique", sequence)

			resolved = self.resolve(token, at=commit, historical=historical, limit=limit)
			if resolved["status"] != "unique":
				return resolved
			match = dict(resolved["results"][0])
			origin = self._seed_origin(match["eid"])
			if origin is not None:
				match["origin"] = origin
			target_occ = match["occurrence"] or (match["last_known_occurrence"] if historical else None)
			if include_source and target_occ is not None:
				raw = self.source(target_occ)
				try:
					content, encoding = raw.decode("utf-8", errors="strict"), "utf-8"
				except UnicodeDecodeError:
					content, encoding = base64.b64encode(raw).decode("ascii"), "base64"
				match["source"] = {"content": content, "encoding": encoding, "byte_length": len(raw)}
			return self._page([match], 1, None, "unique", sequence)

	@staticmethod
	def _limit(limit: int) -> None:
		if type(limit) is not int or not 1 <= limit <= 1000:
			raise QueryError("invalid_limit", "Page limit must be an integer from 1 to 1000")

	def _cursor_context(self, action: str, filters: Any, at: Any, order: str) -> dict[str, Any]:
		return {"version": 1, "scope": self.scope, "generation": self.generation,
				"context": self.context.id, "action": action, "filter": filters,
				"at": at, "order": order}

	@staticmethod
	def _encode_cursor(fields: dict[str, Any]) -> str:
		raw = json.dumps(fields, sort_keys=True, separators=(",", ":"),
						 ensure_ascii=False, allow_nan=False).encode("utf-8")
		token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
		if len(token) > 4096:
			raise QueryError("invalid_cursor", "Continuation exceeds the 4096-byte cursor limit")
		return token

	def _decode_cursor(self, cursor: str | None, expected: dict[str, Any]) -> tuple | None:
		if cursor is None:
			return None
		if (type(cursor) is not str or not 0 < len(cursor) <= 4096
				or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None):
			raise QueryError("invalid_cursor", "Cursor must be canonical base64url, at most 4096 bytes")
		try:
			raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
			if len(raw) > 4096:
				raise ValueError("Decoded cursor is oversized")
			fields = json.loads(raw.decode("utf-8", errors="strict"))
			if (type(fields) is not dict or set(fields) != set(expected) | {"last"}
					or type(fields["version"]) is not int or fields["version"] != 1
					or self._encode_cursor(fields) != cursor):
				raise ValueError("Cursor fields, version, or serialization are invalid")
			actual_context = {key: fields[key] for key in expected}
			if self._encode_cursor(actual_context) != self._encode_cursor(expected):
				raise ValueError("Cursor belongs to a different query or generation")
			last = fields["last"]
			if type(last) is not list:
				raise ValueError("Cursor boundary must be an array")
			if expected["action"] in ("history", "events_in"):
				if len(last) != 2 or type(last[0]) is not int or not 0 <= last[0] < 1 << 63:
					raise ValueError("Invalid event boundary sequence")
				_identifier(last[1], ("evt1",))
				return tuple(last)
			if (len(last) != 4 or type(last[0]) is not str
					or re.fullmatch(r"(?:[0-9a-f]{2})+", last[0]) is None
					or type(last[1]) is not int or not 0 <= last[1] < 1 << 63
					or type(last[2]) is not str or not last[2]):
				raise ValueError("Invalid occurrence boundary")
			path = bytes.fromhex(last[0])
			_path(path)
			last[2].encode("utf-8", errors="strict")
			prefixes = ("occ1",) if expected["action"] == "entities_in" else ("eid1", "oeid1")
			_identifier(last[3], prefixes)
			return (path, *last[1:])
		except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as error:
			raise QueryError("invalid_cursor", "Malformed or mismatched continuation cursor") from error

	def _take(
		self, cte: str, parameters: tuple, context: dict[str, Any], last: tuple | None,
		limit: int,
	) -> tuple[list[sqlite3.Row], int, str | None]:
		event_order = context["action"] in ("history", "events_in")
		keys = ("sequence", "event_id") if event_order else ("path", "start_byte", "kind", "sort_id")
		columns = ", ".join(keys)
		placeholders = ", ".join("?" for unused in keys)
		count = self._one(cte + " SELECT count(*) FROM selected", parameters)
		assert count is not None
		total = count[0]
		if last is not None:
			member = self._one(
				cte + f" SELECT 1 FROM selected WHERE ({columns}) = ({placeholders}) LIMIT 1",
				parameters + last,
			)
			if member is None:
				raise QueryError("invalid_cursor", "Cursor boundary is not a member of the filtered result")
		descending = context["order"] == "newest"
		comparison = "<" if descending else ">"
		direction = "DESC" if descending else "ASC"
		where = "" if last is None else f" WHERE ({columns}) {comparison} ({placeholders})"
		ordering = ", ".join(f"{column} {direction}" for column in keys)
		cursor = self._store.connection.execute(
			cte + f" SELECT * FROM selected{where} ORDER BY {ordering} LIMIT ?",
			parameters + (() if last is None else last) + (limit + 1,),
		)
		try:
			rows = cursor.fetchall()
		finally:
			cursor.close()
		next_cursor = None
		if len(rows) > limit:
			rows = rows[:limit]
			boundary = [rows[-1][key] for key in keys]
			if not event_order:
				boundary[0] = boundary[0].hex()
			next_cursor = self._encode_cursor({**context, "last": boundary})
		return rows, total, next_cursor

	def _coverage(self, sequence: int) -> dict[str, Any]:
		cached = self._coverage_cache.get(sequence)
		if cached is not None:
			self._coverage_cache.move_to_end(sequence)
			return deepcopy(cached)
		row = self._one(
			f"SELECT count(*) AS records, coalesce(sum({model.GAP_SQL}), 0) AS gaps, "
			f"coalesce(sum(CASE WHEN {model.UNCOVERED_SQL} THEN 1 ELSE 0 END), 0) AS uncovered, "
			f"coalesce(sum(CASE WHEN {model.EXCLUDED_SQL} THEN 1 ELSE 0 END), 0) AS excluded "
			"FROM effective_coverage WHERE generation_id = ? AND sequence <= ?", (self.generation, sequence),
		)
		assert row is not None
		cached = {"working_tree": "out_of_scope", "source_availability": "unchecked",
				  "population": "indexed_evidence", "boundary": self.context.boundary,
				  # `status` answers "is every file indexed"; `gaps` answers "can
				  # this index mistake an edit for a delete plus an add". They are
				  # different questions, and collapsing them made a LICENSE file
				  # look like lost lineage evidence.
				  "status": "partial" if row["uncovered"] else "complete",
				  "records": row["records"], "gaps": row["gaps"],
				  "uncovered": row["uncovered"], "excluded": row["excluded"]}
		self._coverage_cache[sequence] = cached
		if len(self._coverage_cache) > 128:
			self._coverage_cache.popitem(last=False)
		return deepcopy(cached)

	def _page(
		self, results: list[dict[str, Any]], total: int | None, next_cursor: str | None,
		status: str, sequence: int,
	) -> dict[str, Any]:
		counts = PageCounts(total, len(results), None if total is None else total - len(results))
		return {"results": results, "status": status,
				"page": {"shown": counts.shown, "total": counts.total, "next_cursor": next_cursor},
				"omitted": {"count": counts.omitted, "count_known": counts.total is not None},
				"coverage": self._coverage(sequence)}

	@staticmethod
	def _escape_like(value: str) -> str:
		return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

	@classmethod
	def _name_filter(
		cls, token: str, *, locator: bool = False, terminal_only: bool = False,
		suffix: bool = False, dotted_module: bool = False, file_module: bool = False,
	) -> tuple[str, tuple]:
		def joined_tails(col_parts: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
			if len(col_parts) < 2:
				return ()
			return tuple(
				(*col_parts[:i], "::".join(col_parts[i:]))
				for i in range(len(col_parts) - 1)
			)

		def names(text: str) -> tuple[str, tuple]:
			dot_parts = tuple(text.split("."))
			col_parts = tuple(text.split("::"))
			tails = joined_tails(col_parts)
			terminals = tuple(dict.fromkeys((text, dot_parts[-1], col_parts[-1], *(p[-1] for p in tails))))
			if len(terminals) == 1:
				term_clause = "definition.terminal_name = ?"
			else:
				term_clause = f"definition.terminal_name IN ({', '.join('?' for _ in terminals)})"
			name_jsons = tuple(dict.fromkeys((_dump(dot_parts), _dump(col_parts), *(_dump(p) for p in tails))))
			names_clause = f"definition.names_json IN ({', '.join('?' for _ in name_jsons)})"
			return (
				f"({term_clause} AND (definition.terminal_name = ? OR {names_clause}))",
				(*terminals, text, *name_jsons),
			)

		def names_suffix(text: str) -> tuple[str, tuple]:
			dot_parts = tuple(text.split("."))
			col_parts = tuple(text.split("::"))
			cands: list[tuple[str, ...]] = []
			if len(col_parts) >= 2:
				cands.append(col_parts)
				cands.extend(joined_tails(col_parts))
			if len(dot_parts) >= 2:
				cands.append(dot_parts)
			cands = list(dict.fromkeys(cands))
			if not cands:
				return "(0 = 1)", ()
			terminals = tuple(dict.fromkeys(p[-1] for p in cands))
			if len(terminals) == 1:
				term_clause = "definition.terminal_name = ?"
			else:
				term_clause = f"definition.terminal_name IN ({', '.join('?' for _ in terminals)})"
			prefix_len = len('["tuple",[')
			like_clauses: list[str] = []
			like_params: list[str] = []
			for cand in cands:
				tail = _dump(cand)[prefix_len:]
				like_clauses.append("definition.names_json LIKE ? ESCAPE '\\'")
				like_params.append(f"%,{cls._escape_like(tail)}")
			return (
				f"({term_clause} AND ({' OR '.join(like_clauses)}))",
				(*terminals, *like_params),
			)

		if dotted_module:
			parts = [p for p in token.split(".") if p]
			if len(parts) < 2:
				return "(0 = 1)", ()
			leaf = parts[-1]
			branches: list[str] = []
			params: list[Any] = [leaf]
			for split in range(len(parts) - 1, max(0, len(parts) - 6), -1):
				stem = cls._escape_like("/".join(parts[:split]))
				sym = tuple(parts[split:])
				branches.append(
					"(definition.names_json = ? AND ("
					"CAST(file_state.path AS TEXT) LIKE ? ESCAPE '\\' OR "
					"CAST(file_state.path AS TEXT) LIKE ? ESCAPE '\\' OR "
					"CAST(file_state.path AS TEXT) LIKE ? ESCAPE '\\' OR "
					"CAST(file_state.path AS TEXT) LIKE ? ESCAPE '\\'"
					"))"
				)
				params.extend([
					_dump(sym),
					f"{stem}.%",
					f"%/{stem}.%",
					f"{stem}/__init__.%",
					f"%/{stem}/__init__.%",
				])
			return f"(definition.terminal_name = ? AND ({' OR '.join(branches)}))", tuple(params)

		if file_module:
			raw_path = token.encode("utf-8", errors="strict")
			try:
				_path(raw_path)
			except IndexContractError:
				return "(0 = 1)", ()
			return "(file_state.path = ? AND definition.synthetic_root = 1)", (raw_path,)

		if locator:
			path, local = token.split("::", 1)
			raw_path = path.encode("utf-8", errors="strict")
			try:
				_path(raw_path)
			except IndexContractError as error:
				raise QueryError("unsupported_path_input", str(error)) from error
			if terminal_only:
				leaf = local.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
				return (
					"(file_state.path = ? AND (definition.terminal_name = ? OR definition.terminal_name LIKE ? ESCAPE '\\'))",
					(raw_path, leaf, f"%::{cls._escape_like(leaf)}"),
				)
			if suffix:
				local_predicate, local_parameters = names_suffix(local)
				return f"(file_state.path = ? AND {local_predicate})", (raw_path, *local_parameters)
			local_predicate, local_parameters = names(local)
			return f"(file_state.path = ? AND {local_predicate})", (raw_path, *local_parameters)
		if suffix:
			return names_suffix(token)
		return names(token)

	def _unparsed_file_diagnostic(self, token: str, sequence: int) -> dict[str, Any] | None:
		"""If `token` references a file that exists at `sequence` but was not parsed, explain why."""
		candidate = token.split("::", 1)[0] if "::" in token else token
		if not candidate or ("/" not in candidate and "." not in candidate):
			return None
		try:
			raw_path = candidate.encode("utf-8", errors="strict")
			_path(raw_path)
		except (UnicodeEncodeError, IndexContractError):
			return None
		row = self._one(
			"""SELECT fs.status AS file_status, pr.status AS parse_status, pr.diagnostics_json
			FROM effective_file_state fs
			LEFT JOIN parse_result pr ON pr.id = fs.parse_id
			WHERE fs.generation_id = ? AND fs.path = ? AND fs.from_seq <= ?
				AND (fs.to_seq IS NULL OR fs.to_seq > ?) AND fs.status != 'present'
			LIMIT 1""",
			(self.generation, raw_path, sequence, sequence),
		)
		if row is None:
			return None
		parse_status = row["parse_status"] or row["file_status"]
		diag_list = _load(row["diagnostics_json"]) if row["diagnostics_json"] else []
		return {
			"path": candidate,
			"status": parse_status,
			"diagnostics": diag_list[:2] if isinstance(diag_list, list) else [],
		}

	def resolve(
		self, token: str, *, at: GitOid | str | None = None, historical: bool = False,
		limit: int = 100, cursor: str | None = None,
	) -> dict[str, Any]:
		with self._reading():
			self._limit(limit)
			if type(token) is not str or not token or type(historical) is not bool:
				raise QueryError("invalid_query", "Expected a nonempty token and boolean historical selector")
			try:
				token.encode("utf-8", errors="strict")
			except UnicodeEncodeError as error:
				raise QueryError("unsupported_path_input", "Locator is not strict UTF-8") from error
			typed = token.startswith(("eid1_", "oeid1_"))
			if typed:
				if re.fullmatch(r"(?:eid1|oeid1)_[0-9a-f]{8,64}", token) is None:
					raise QueryError("invalid_identity", "Identity prefixes require 8 to 64 lowercase hex digits")
				_identifier(token.split("_")[0] + "_" + token.split("_")[1].ljust(64, "0"), ("eid1", "oeid1"))
			commit, sequence = self._at(at)
			tier = "identity"
			if typed:
				if len(token.split("_")[1]) == 64:
					identity_predicate = "lineage.id = ?"
					identity_parameters = (token,)
				else:
					identity_predicate = "lineage.id >= ? AND lineage.id < ?"
					identity_parameters = (token, token + "g")
				cte = f"""WITH population(eid) AS (
					SELECT lineage.id FROM lineage
					WHERE {identity_predicate} AND lineage.context_id = ? AND (
						EXISTS (
							SELECT 1 FROM binding INDEXED BY binding_eid
							JOIN file_state INDEXED BY file_state_binding
								ON file_state.binding_set_id = binding.binding_set_id
							JOIN generation_ancestor ga
								ON ga.ancestor_id = file_state.generation_id
							WHERE binding.eid = lineage.id AND ga.generation_id = ?
						) OR EXISTS (
							SELECT 1 FROM event INDEXED BY event_history
							WHERE event.eid = lineage.id AND EXISTS (
								SELECT 1 FROM generation_event
								JOIN generation_ancestor ga
									ON ga.ancestor_id = generation_event.generation_id
								WHERE generation_event.event_id = event.id AND ga.generation_id = ?
							)
						) OR EXISTS (
							SELECT 1 FROM departure
							JOIN generation_ancestor ga
								ON ga.ancestor_id = departure.generation_id
							WHERE departure.eid = lineage.id AND ga.generation_id = ?
						)
					)
				), selected AS (
					SELECT lineage.id AS eid, occurrence.path, definition.start_byte,
						definition.kind, lineage.id AS sort_id, 1 AS live
					FROM population JOIN lineage ON lineage.id = population.eid
						JOIN occurrence ON occurrence.id = lineage.occurrence_id
						JOIN definition ON definition.id = occurrence.definition_id
				)"""
				parameters = (*identity_parameters, self.context.id, self.generation, self.generation, self.generation)
			else:
				active_only = "" if historical else " AND (file_state.to_seq IS NULL OR file_state.to_seq > ?)"
				if "::" in token:
					_, _local = token.split("::", 1)
					tiers: tuple[str, ...] = (
						("locator", "locator_suffix", "locator_terminal", "name", "suffix")
						if ("::" in _local or "." in _local)
						else ("locator", "name", "suffix")
					)
				elif "." in token and "/" not in token:
					tiers = ("name", "suffix", "dotted_module", "file_module")
				elif "/" in token:
					tiers = ("name", "file_module")
				else:
					tiers = ("name",)
				for tier in tiers:
					predicate, name_parameters = self._name_filter(
						token,
						locator=tier in ("locator", "locator_suffix", "locator_terminal"),
						terminal_only=tier == "locator_terminal",
						suffix=tier in ("locator_suffix", "suffix"),
						dotted_module=tier == "dotted_module",
						file_module=tier == "file_module",
					)
					cte = """WITH matches AS (
						SELECT binding.eid, file_state.path, definition.start_byte, definition.kind,
							CASE WHEN file_state.to_seq IS NULL OR file_state.to_seq > ? THEN 1 ELSE 0 END AS live,
							row_number() OVER (PARTITION BY binding.eid ORDER BY file_state.from_seq DESC,
								file_state.path, definition.start_byte, definition.kind, definition.id) AS rank
						FROM definition
							JOIN effective_file_state AS file_state ON file_state.parse_id = definition.parse_id
							JOIN binding ON binding.binding_set_id = file_state.binding_set_id
								AND binding.definition_id = definition.id
							JOIN lineage ON lineage.id = binding.eid
						WHERE file_state.generation_id = ? AND lineage.context_id = ?
							AND file_state.status = 'present' AND file_state.from_seq <= ? AND """ + predicate + active_only + """
					), selected AS (
						SELECT eid, path, start_byte, kind, eid AS sort_id, live FROM matches WHERE rank = 1
					)"""
					parameters = (sequence, self.generation, self.context.id, sequence, *name_parameters)
					if not historical:
						parameters += (sequence,)
					if tier == tiers[-1] or self._one(cte + " SELECT 1 FROM selected LIMIT 1", parameters) is not None:
						break
			context = self._cursor_context(
				"resolve", {"token": token, "historical": historical, "tier": tier}, _oid_json(commit), "oldest",
			)
			last = self._decode_cursor(cursor, context)
			rows, total, next_cursor = self._take(cte, parameters, context, last, limit)
			results = []
			for row in rows:
				state = self._state(row["eid"], commit, sequence)
				results.append({"eid": row["eid"], "lifecycle": state["state"],
								"historical_only": not bool(row["live"]),
								"occurrence": state["occurrence"],
								"last_known_occurrence": state["last_known_occurrence"]})
			status = "not_found" if total == 0 else ("unique" if total == 1 else "ambiguous")
			page = self._page(results, total, next_cursor, status, sequence)
			if status == "not_found" and not typed:
				diag = self._unparsed_file_diagnostic(token, sequence)
				if diag is not None:
					page["file_diagnostic"] = diag
			return page

	def entities_in(
		self, path: bytes, at: GitOid | str | None = None, *, limit: int = 100, cursor: str | None = None,
	) -> dict[str, Any]:
		with self._reading():
			self._limit(limit)
			try:
				_path(path)
			except IndexContractError as error:
				raise QueryError("unsupported_path_input", str(error)) from error
			commit, sequence = self._at(at)
			context = self._cursor_context("entities_in", {"path": path.hex()}, _oid_json(commit), "oldest")
			last = self._decode_cursor(cursor, context)
			cte = """WITH selected AS (
				SELECT file_state.*, binding.definition_id, definition.start_byte, definition.kind,
					gita_query_occurrence(?, ?, file_state.path, file_state.blob_format,
						file_state.blob_digest, file_state.object_type, file_state.mode, definition.id) AS sort_id
				FROM effective_file_state AS file_state JOIN binding ON binding.binding_set_id = file_state.binding_set_id
					JOIN definition ON definition.id = binding.definition_id
					JOIN lineage ON lineage.id = binding.eid
				WHERE file_state.generation_id = ? AND file_state.path = ? AND file_state.from_seq <= ?
					AND (file_state.to_seq IS NULL OR file_state.to_seq > ?) AND file_state.status = 'present'
					AND lineage.context_id = ?
			)"""
			parameters = (*commit.fields(), self.generation, path, sequence, sequence, self.context.id)
			rows, total, next_cursor = self._take(cte, parameters, context, last, limit)
			file_state = self._one(
				"SELECT status FROM effective_file_state WHERE generation_id = ? AND path = ? AND from_seq <= ? "
				"AND (to_seq IS NULL OR to_seq > ?)", (self.generation, path, sequence, sequence),
			)
			status = "absent" if file_state is None else file_state["status"]
			if file_state is None and self._one(
				"SELECT 1 FROM effective_coverage WHERE generation_id = ? AND sequence <= ? AND path IS NULL "
				"AND category = 'extraction' AND reason NOT IN ('complete', 'removed') LIMIT 1",
				(self.generation, sequence),
			) is not None:
				status = "unknown"
			results = [self._occurrence(row, row["definition_id"], commit) for row in rows]
			return self._page(results, None if status == "unknown" else total, next_cursor, status, sequence)

	@staticmethod
	def _catalog_path(raw: bytes) -> str:
		return raw.decode("utf-8", errors="replace")

	@staticmethod
	def _catalog_entity(path_str: str, names_json: str, start_line: int, end_line: int, kind: str) -> dict[str, Any]:
		names = list(_load(names_json))
		qualified = "::".join(names)
		return {
			"id": f"{path_str}::{qualified}",
			"name": qualified,
			"names": names,
			"path": path_str,
			"line": start_line,
			"end_line": end_line,
			"kind": kind,
		}

	def catalog(
		self, at: GitOid | str | None = None, *, include_entities_up_to: int = 500,
	) -> dict[str, Any]:
		"""Return file summaries (and inline entities on small repos) in one snapshot query."""
		with self._reading():
			if type(include_entities_up_to) is not int or include_entities_up_to < 0:
				raise QueryError("invalid_options", "include_entities_up_to must be a non-negative integer")
			commit, sequence = self._at(at)
			cursor = self._store.connection.execute(
				"SELECT fs.path, fs.status, pr.language, "
				"CASE WHEN fs.parse_id IS NULL THEN 0 ELSE ("
				"SELECT COUNT(*) FROM definition AS d "
				"WHERE d.parse_id = fs.parse_id AND d.synthetic_root = 0"
				") END AS entity_count "
				"FROM effective_file_state AS fs "
				"LEFT JOIN parse_result AS pr ON pr.id = fs.parse_id "
				"WHERE fs.generation_id = ? AND fs.from_seq <= ? "
				"AND (fs.to_seq IS NULL OR fs.to_seq > ?) AND fs.status != 'removed' "
				"ORDER BY fs.path",
				(self.generation, sequence, sequence),
			)
			try:
				file_rows = cursor.fetchall()
			finally:
				cursor.close()
			files = [
				{
					"path": self._catalog_path(row["path"]),
					"status": row["status"],
					"language": row["language"],
					"count": int(row["entity_count"]),
				}
				for row in file_rows
			]
			total_entities = sum(item["count"] for item in files)
			entities: list[dict[str, Any]] = []
			entities_lazy = total_entities > include_entities_up_to
			if not entities_lazy and total_entities > 0:
				cursor = self._store.connection.execute(
					"SELECT fs.path, d.names_json, d.start_line, d.end_line, d.kind "
					"FROM effective_file_state AS fs "
					"JOIN definition AS d ON d.parse_id = fs.parse_id "
					"WHERE fs.generation_id = ? AND fs.from_seq <= ? "
					"AND (fs.to_seq IS NULL OR fs.to_seq > ?) "
					"AND fs.status = 'present' AND d.synthetic_root = 0 "
					"ORDER BY fs.path, d.start_byte, d.kind, d.id",
					(self.generation, sequence, sequence),
				)
				try:
					for row in cursor:
						entities.append(self._catalog_entity(
							self._catalog_path(row["path"]),
							row["names_json"],
							int(row["start_line"]),
							int(row["end_line"]),
							row["kind"],
						))
				finally:
					cursor.close()
			return {
				"commit": _oid_json(commit),
				"files": files,
				"entities": entities,
				"total_files": len(files),
				"total_entities": total_entities,
				"entities_lazy": entities_lazy,
				"coverage": self._coverage(sequence),
			}

	def file_entities(
		self, path: bytes, at: GitOid | str | None = None, *, limit: int = 1000,
	) -> dict[str, Any]:
		"""Return named entities for a single file at a pinned revision in one SQL lookup."""
		with self._reading():
			if type(limit) is not int or not 1 <= limit <= 5000:
				raise QueryError("invalid_options", "limit must be an integer between 1 and 5000")
			try:
				_path(path)
			except IndexContractError as error:
				raise QueryError("unsupported_path_input", str(error)) from error
			commit, sequence = self._at(at)
			path_str = self._catalog_path(path)
			state = self._one(
				"SELECT fs.status, fs.parse_id, pr.language "
				"FROM effective_file_state AS fs "
				"LEFT JOIN parse_result AS pr ON pr.id = fs.parse_id "
				"WHERE fs.generation_id = ? AND fs.path = ? AND fs.from_seq <= ? "
				"AND (fs.to_seq IS NULL OR fs.to_seq > ?)",
				(self.generation, path, sequence, sequence),
			)
			if state is None or state["status"] == "removed":
				return {
					"commit": _oid_json(commit), "path": path_str, "status": "absent",
					"language": None, "total": 0, "truncated": False, "entities": [],
				}
			if state["status"] != "present" or state["parse_id"] is None:
				return {
					"commit": _oid_json(commit), "path": path_str, "status": state["status"],
					"language": state["language"], "total": 0, "truncated": False, "entities": [],
				}
			total_row = self._one(
				"SELECT COUNT(*) AS n FROM definition WHERE parse_id = ? AND synthetic_root = 0",
				(state["parse_id"],),
			)
			total = int(total_row["n"]) if total_row is not None else 0
			cursor = self._store.connection.execute(
				"SELECT names_json, start_line, end_line, kind FROM definition "
				"WHERE parse_id = ? AND synthetic_root = 0 "
				"ORDER BY start_byte, kind, id LIMIT ?",
				(state["parse_id"], limit),
			)
			try:
				entities = [
					self._catalog_entity(
						path_str, row["names_json"], int(row["start_line"]), int(row["end_line"]), row["kind"],
					)
					for row in cursor
				]
			finally:
				cursor.close()
			return {
				"commit": _oid_json(commit),
				"path": path_str,
				"status": "present",
				"language": state["language"],
				"total": total,
				"truncated": total > len(entities),
				"entities": entities,
			}

	def search_entities(
		self, query_text: str, at: GitOid | str | None = None, *, limit: int = 100,
	) -> dict[str, Any]:
		"""Search named entities across all active files at a pinned revision via SQL."""
		with self._reading():
			if type(query_text) is not str:
				raise QueryError("invalid_options", "query must be text")
			if type(limit) is not int or not 1 <= limit <= 500:
				raise QueryError("invalid_options", "limit must be an integer between 1 and 500")
			commit, sequence = self._at(at)
			needle = query_text.strip().lower()
			sql_prefilter = bool(needle) and needle.isascii() and "\\" not in needle and '"' not in needle
			if sql_prefilter:
				sql = (
					"SELECT fs.path, d.names_json, d.start_line, d.end_line, d.kind "
					"FROM effective_file_state AS fs "
					"JOIN definition AS d ON d.parse_id = fs.parse_id "
					"WHERE fs.generation_id = ? AND fs.from_seq <= ? "
					"AND (fs.to_seq IS NULL OR fs.to_seq > ?) "
					"AND fs.status = 'present' AND d.synthetic_root = 0 "
					"AND instr(lower(CAST(fs.path AS TEXT) || '::' || "
					"replace(replace(replace(d.names_json, '\",\"', '::'), '[\"tuple\",[\"', ''), '\"]]', '')), ?) > 0 "
					"ORDER BY fs.path, d.start_byte, d.kind, d.id"
				)
				params: tuple[Any, ...] = (self.generation, sequence, sequence, needle)
			else:
				sql = (
					"SELECT fs.path, d.names_json, d.start_line, d.end_line, d.kind "
					"FROM effective_file_state AS fs "
					"JOIN definition AS d ON d.parse_id = fs.parse_id "
					"WHERE fs.generation_id = ? AND fs.from_seq <= ? "
					"AND (fs.to_seq IS NULL OR fs.to_seq > ?) "
					"AND fs.status = 'present' AND d.synthetic_root = 0 "
					"ORDER BY fs.path, d.start_byte, d.kind, d.id"
				)
				params = (self.generation, sequence, sequence)
			cursor = self._store.connection.execute(sql, params)
			entities: list[dict[str, Any]] = []
			total = 0
			try:
				for row in cursor:
					if len(entities) >= limit and sql_prefilter and "\\" not in row["names_json"]:
						total += 1
						continue
					path_str = self._catalog_path(row["path"])
					names = list(_load(row["names_json"]))
					qualified = "::".join(names)
					entity_id = f"{path_str}::{qualified}"
					if needle and needle not in entity_id.lower():
						continue
					total += 1
					if len(entities) < limit:
						entities.append({
							"id": entity_id,
							"name": qualified,
							"names": names,
							"path": path_str,
							"line": int(row["start_line"]),
							"end_line": int(row["end_line"]),
							"kind": row["kind"],
						})
			finally:
				cursor.close()
			return {
				"commit": _oid_json(commit),
				"query": query_text.strip(),
				"total": total,
				"truncated": total > len(entities),
				"entities": entities,
			}

	@staticmethod
	def _evidence_json(value: Any) -> Any:
		if type(value) is bytes:
			return {"bytes_b64": base64.b64encode(value).decode("ascii")}
		if type(value) is tuple:
			return [IndexSession._evidence_json(item) for item in value]
		return value

	@staticmethod
	def _candidate_sort_key(item: dict[str, Any]) -> tuple:
		sim = item["similarity"]
		score = -(sim["numerator"] / sim["denominator"]) if sim is not None else 1.0
		rank = 0 if item["status"] == "candidate" else (1 if item["status"] == "ambiguous" else 2)
		return (rank, score, item["id"])

	def _candidate_entry(self, link, direction: str, expected_sequence: int | None = None) -> dict[str, Any]:
		link_sequence = self._store._link_sequence(self.generation, link)
		if expected_sequence is not None:
			_check(link_sequence == expected_sequence, "Candidate link is not attached at its generation edge")
		related_id = link.source if direction == "predecessor" else link.destination
		related_occurrence, related_eid = self._stored_occurrence_with_eid(related_id)
		raw_evidence = dict(link.evidence)
		numerator = raw_evidence.get("numerator")
		denominator = raw_evidence.get("denominator")
		similarity = None
		if type(numerator) is int and type(denominator) is int and denominator > 0:
			similarity = {
				"numerator": numerator,
				"denominator": denominator,
				"score": round(numerator / denominator, 4),
			}
		return {
			"id": link.id,
			"direction": direction,
			"accepted": False,
			"status": link.status.value,
			"method": link.method,
			"reason": link.reason,
			"similarity": similarity,
			"eid": related_eid,
			"occurrence": related_occurrence,
			"evidence": {key: self._evidence_json(value) for key, value in link.evidence},
		}

	def _boundary_candidates(
		self, occurrence_id: str, direction: str, *, expected_sequence: int | None = None,
		include_rejected: bool = False,
	) -> list[dict[str, Any]]:
		column = "destination" if direction == "predecessor" else "source"
		statuses = ("candidate", "ambiguous", "rejected") if include_rejected else ("candidate", "ambiguous")
		placeholders = ", ".join("?" for _ in statuses)
		cursor = self._store.connection.execute(
			f"SELECT link.id FROM lineage_link link "
			f"JOIN effective_generation_link gl ON gl.link_id = link.id AND gl.generation_id = ? "
			f"WHERE link.context_id = ? AND link.{column} = ? AND link.status IN ({placeholders}) "
			f"ORDER BY link.id",
			(self.generation, self.context.id, occurrence_id, *statuses),
		)
		try:
			rows = cursor.fetchall()
		finally:
			cursor.close()
		items = [
			self._candidate_entry(self._store._link(row["id"]), direction, expected_sequence=expected_sequence)
			for row in rows
		]
		items.sort(key=self._candidate_sort_key)
		return items

	def candidates_for(
		self, occurrence_id: str, *, direction: str = "both", include_rejected: bool = False,
	) -> list[dict[str, Any]]:
		"""Return unaccepted candidate/ambiguous lineage leads attached to an occurrence."""
		with self._reading():
			try:
				_identifier(occurrence_id, ("occ1",))
			except IndexContractError as error:
				raise QueryError("invalid_query", str(error)) from error
			if type(direction) is not str or direction not in ("predecessor", "successor", "both"):
				raise QueryError("invalid_query", "Direction must be predecessor, successor, or both")
			if type(include_rejected) is not bool:
				raise QueryError("invalid_query", "include_rejected must be a boolean")
			self._stored_occurrence(occurrence_id)
			directions = ("predecessor", "successor") if direction == "both" else (direction,)
			items: list[dict[str, Any]] = []
			for side in directions:
				items.extend(self._boundary_candidates(occurrence_id, side, include_rejected=include_rejected))
			items.sort(key=self._candidate_sort_key)
			return items

	def _seed_origin(self, eid: str, *, occurrence_id: str | None = None) -> dict[str, Any] | None:
		seed = self._identity(eid)
		if occurrence_id is not None and seed.occurrence_id != occurrence_id:
			return None
		if seed.reason not in ("merged_from_side_parent", "side_parent_origin_unresolved"):
			return None
		parents = self._store._parents(seed.commit)
		return {
			"reason": seed.reason,
			"merge_parents": [_oid_json(parent) for parent in parents[1:]],
		}

	def _event_json(self, identifier: str, sequence: int) -> dict[str, Any]:
		event = self._store._event(identifier)
		self._store._event_sequence(self.generation, sequence, event)
		source = None if event.source is None else self._stored_occurrence(event.source, event.eid)
		destination = None if event.destination is None else self._stored_occurrence(event.destination, event.eid)
		decision = None
		if event.decision_id is not None:
			link = self._store._link(event.decision_id)
			attached = self._one(
				"SELECT 1 FROM effective_generation_link WHERE generation_id = ? AND link_id = ?",
				(self.generation, link.id),
			)
			_check(attached is not None and self._store._link_sequence(self.generation, link) == sequence,
				   "Event decision is not attached at its generation edge")
			decision = {"id": link.id, "status": link.status.value, "method": link.method,
						"reason": link.reason,
						"evidence": {key: self._evidence_json(value) for key, value in link.evidence}}
		payload = {"id": event.id, "eid": event.eid, "commit": _oid_json(event.commit),
				   "parent": _oid_json(event.parent), "source": source, "destination": destination,
				   "flags": list(sorted(event.flags)), "material": event.material, "decision": decision}
		if event.source is None and event.destination is not None:
			origin = self._seed_origin(event.eid, occurrence_id=event.destination)
			if origin is not None:
				payload["origin"] = origin
		candidates: list[dict[str, Any]] = []
		if event.source is None and event.destination is not None:
			candidates = self._boundary_candidates(event.destination, "predecessor", expected_sequence=sequence)
		elif event.destination is None and event.source is not None:
			candidates = self._boundary_candidates(event.source, "successor", expected_sequence=sequence)
		if candidates:
			payload["candidates"] = candidates
		return payload

	def history(
		self, eid: str, *, at: GitOid | str | None = None, order: str = "newest",
		limit: int = 100, cursor: str | None = None,
	) -> dict[str, Any]:
		with self._reading():
			self._limit(limit)
			if type(order) is not str or order not in ("oldest", "newest"):
				raise QueryError("invalid_order", "History order must be oldest or newest")
			commit, sequence = self._at(at)
			context = self._cursor_context("history", {"eid": eid}, _oid_json(commit), order)
			last = self._decode_cursor(cursor, context)
			self._identity(eid)
			cte = """WITH selected AS (
				SELECT generation_event.sequence, generation_event.event_id
				FROM effective_generation_event AS generation_event JOIN event ON event.id = generation_event.event_id
				WHERE generation_event.generation_id = ? AND event.context_id = ? AND event.eid = ? AND generation_event.sequence <= ?
			)"""
			rows, total, next_cursor = self._take(
				cte, (self.generation, self.context.id, eid, sequence), context, last, limit,
			)
			results = [self._event_json(row["event_id"], row["sequence"]) for row in rows]
			return self._page(results, total, next_cursor, "ok", sequence)

	def _active_file_states(self, sequence: int) -> dict[bytes, sqlite3.Row]:
		cursor = self._store.connection.execute(
			"SELECT * FROM effective_file_state WHERE generation_id = ? "
			"AND from_seq <= ? AND (to_seq IS NULL OR to_seq > ?) "
			"AND status != 'removed'",
			(self.generation, sequence, sequence),
		)
		try:
			return {row["path"]: row for row in cursor.fetchall()}
		finally:
			cursor.close()

	def _file_bindings(self, binding_set_id: str) -> list[tuple[str, str]]:
		cursor = self._store.connection.execute(
			"SELECT definition_id, eid FROM binding WHERE binding_set_id = ? ORDER BY definition_id",
			(binding_set_id,),
		)
		try:
			return [(row["definition_id"], row["eid"]) for row in cursor.fetchall()]
		finally:
			cursor.close()

	def _occurrence_record(self, state: sqlite3.Row, definition_id: str, commit: GitOid) -> EntityOccurrence:
		return EntityOccurrence(
			commit, state["path"], GitOid(state["blob_format"], state["blob_digest"]),
			state["object_type"], state["mode"], definition_id,
		)

	def endpoint_diff(self, base: GitOid | str, head: GitOid | str) -> dict[str, Any]:
		"""Compare net active entity states at two committed endpoints in this generation.

		Unlike ``events_in`` (which replays intermediate transitions), entities edited
		multiple times produce one net change and reverted or transient entities vanish.
		"""
		with self._reading():
			if base is None or head is None:
				raise QueryError("outside_scope", "Endpoint diff requires both explicit endpoints")
			base_oid, base_sequence = self._at(base)
			head_oid, head_sequence = self._at(head)
			coverage = self._coverage(max(base_sequence, head_sequence))
			if base_sequence == head_sequence:
				return {
					"base": _oid_json(base_oid), "head": _oid_json(head_oid),
					"changes": [], "unparsed_changes": [], "excluded_changes": [],
					"coverage": coverage,
				}
			base_files = self._active_file_states(base_sequence)
			head_files = self._active_file_states(head_sequence)
			changed_paths = sorted(
				path for path in (base_files.keys() | head_files.keys())
				if base_files.get(path) is None
				or head_files.get(path) is None
				or base_files[path]["id"] != head_files[path]["id"]
			)
			unparsed_changes: list[dict[str, Any]] = []
			excluded_changes: list[dict[str, Any]] = []
			unparsed_path_set: set[bytes] = set()
			for path in changed_paths:
				before, after = base_files.get(path), head_files.get(path)
				if before is not None and after is not None and all(
					before[key] == after[key]
					for key in ("blob_format", "blob_digest", "mode", "object_type")
				):
					continue
				before_status = None
				after_status = None
				unparsed = False
				for side, state in (("before", before), ("after", after)):
					if state is None:
						continue
					if state["status"] != "unknown":
						status_value = str(state["status"])
					else:
						parsed = self._one("SELECT status FROM parse_result WHERE id = ?", (state["parse_id"],))
						status_value = str(parsed["status"]) if parsed is not None else "unknown"
						if status_value not in model.EXCLUDED_EXTRACTION:
							unparsed = True
					if side == "before":
						before_status = status_value
					else:
						after_status = status_value
				if unparsed:
					unparsed_path_set.add(path)
					change_type = "added" if before is None else ("removed" if after is None else "modified")
					unparsed_changes.append({
						"path": self._catalog_path(path),
						"change_type": change_type,
						"base_status": before_status,
						"head_status": after_status,
						"base_blob": None if before is None or before["blob_format"] is None or before["blob_digest"] is None else _oid_json(GitOid(before["blob_format"], before["blob_digest"])),
						"head_blob": None if after is None or after["blob_format"] is None or after["blob_digest"] is None else _oid_json(GitOid(after["blob_format"], after["blob_digest"])),
					})
				elif (
					"unsupported_language" in (before_status, after_status)
					and "non_source_object" not in (before_status, after_status)
				):
					unparsed_path_set.add(path)
					change_type = "added" if before is None else ("removed" if after is None else "modified")
					excluded_changes.append({
						"path": self._catalog_path(path),
						"change_type": change_type,
						"base_status": before_status,
						"head_status": after_status,
						"base_blob": None if before is None or before["blob_format"] is None or before["blob_digest"] is None else _oid_json(GitOid(before["blob_format"], before["blob_digest"])),
						"head_blob": None if after is None or after["blob_format"] is None or after["blob_digest"] is None else _oid_json(GitOid(after["blob_format"], after["blob_digest"])),
					})
			base_map: dict[str, tuple[sqlite3.Row, str, dict[str, str]]] = {}
			head_map: dict[str, tuple[sqlite3.Row, str, dict[str, str]]] = {}
			for path in changed_paths:
				if path in unparsed_path_set:
					continue
				for states, target in ((base_files, base_map), (head_files, head_map)):
					state = states.get(path)
					if state is None or state["status"] != "present":
						continue
					bindings = self._file_bindings(state["binding_set_id"])
					def_to_eid = {definition_id: eid for definition_id, eid in bindings}
					for definition_id, eid in bindings:
						target[eid] = (state, definition_id, def_to_eid)
			changes: list[tuple[tuple[bytes, int, str], dict[str, Any]]] = []
			for eid in sorted(base_map.keys() | head_map.keys()):
				before = base_map.get(eid)
				after = head_map.get(eid)
				if before is None:
					assert after is not None
					head_state, head_def_id, _ = after
					destination = self._occurrence(head_state, head_def_id, head_oid)
					sort_key = (head_state["path"], destination["span"]["start_byte"], eid)
					changes.append((sort_key, {
						"eid": eid, "source": None, "destination": destination,
						"flags": ["added"], "material": True,
					}))
				elif after is None:
					base_state, base_def_id, _ = before
					source = self._occurrence(base_state, base_def_id, base_oid)
					sort_key = (base_state["path"], source["span"]["start_byte"], eid)
					changes.append((sort_key, {
						"eid": eid, "source": source, "destination": None,
						"flags": ["removed"], "material": True,
					}))
				else:
					base_state, base_def_id, base_def_to_eid = before
					head_state, head_def_id, head_def_to_eid = after
					base_def, base_ver = self._definition(base_def_id)
					head_def, head_ver = self._definition(head_def_id)
					base_occ = self._occurrence_record(base_state, base_def_id, base_oid)
					head_occ = self._occurrence_record(head_state, head_def_id, head_oid)
					base_parent = None if base_def.parent_id is None else base_def_to_eid[base_def.parent_id]
					head_parent = None if head_def.parent_id is None else head_def_to_eid[head_def.parent_id]
					flags = matching.classify_transition(
						base_occ, head_occ, base_def, head_def, base_ver, head_ver,
						source_parent_identity=base_parent, destination_parent_identity=head_parent,
					)
					if not flags:
						continue
					material = bool(set(flags) & model._MATERIAL_FLAGS)
					source = self._occurrence(base_state, base_def_id, base_oid)
					destination = self._occurrence(head_state, head_def_id, head_oid)
					sort_key = (head_state["path"], destination["span"]["start_byte"], eid)
					changes.append((sort_key, {
						"eid": eid, "source": source, "destination": destination,
						"flags": list(flags), "material": material,
					}))
			changes.sort(key=lambda item: item[0])
			return {
				"base": _oid_json(base_oid), "head": _oid_json(head_oid),
				"changes": [entry for _, entry in changes],
				"unparsed_changes": unparsed_changes,
				"excluded_changes": excluded_changes,
				"coverage": coverage,
			}

	def events_in(
		self, base: GitOid | str, head: GitOid | str, *, limit: int = 100, cursor: str | None = None,
	) -> dict[str, Any]:
		with self._reading():
			self._limit(limit)
			if base is None or head is None:
				raise QueryError("outside_scope", "Event range requires both explicit endpoints")
			base_oid, base_sequence = self._at(base)
			head_oid, head_sequence = self._at(head)
			if base_sequence > head_sequence:
				raise QueryError("outside_scope", "Event range must follow generation membership order")
			context = self._cursor_context("events_in", {}, [_oid_json(base_oid), _oid_json(head_oid)], "oldest")
			last = self._decode_cursor(cursor, context)
			cte = """WITH selected AS (
				SELECT generation_event.sequence, generation_event.event_id
				FROM effective_generation_event AS generation_event JOIN event ON event.id = generation_event.event_id
				WHERE generation_event.generation_id = ? AND event.context_id = ? AND generation_event.sequence > ? AND generation_event.sequence <= ?
			)"""
			rows, total, next_cursor = self._take(
				cte, (self.generation, self.context.id, base_sequence, head_sequence), context, last, limit,
			)
			results = [self._event_json(row["event_id"], row["sequence"]) for row in rows]
			return self._page(results, total, next_cursor, "ok", head_sequence)