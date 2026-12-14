"""Transactional first-parent builds and persisted-frontier continuation."""

from __future__ import annotations

from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from hashlib import blake2b
from math import isfinite
import os
import sqlite3
import time
from typing import Callable, Iterator

from ..vcs.git import CommittedCommit, CommittedRepo, GitObject, GitObjectError, GitObjectInfo, GitTreeChange, GitTreeEntry
from . import evidence, matching, model
from .evidence import EvidenceBundle, EvidenceLimits
from .model import (
	ChangeEvent, EntityDefinition, EntityOccurrence, EntityVersion, GitOid, IdentityContext,
	LineageLink, LineageSeed, LinkStatus, ParseResult, ParseStatus, SourceSpan,
	canonical_encode, content_id, extract_representation_shingles, extract_version_representations,
)
from .store import IndexStore, _dump, _load
from .worker import EvidenceWorker, EvidenceWorkerError


class BuildError(RuntimeError):
	"""A refused build, with no partial publication."""

	def __init__(self, code: str, message: str) -> None:
		self.code = code
		super().__init__(message)


@dataclass(frozen=True, slots=True)
class BuildLimits:
	parse_limits: EvidenceLimits = EvidenceLimits()
	parse_timeout_seconds: float = 5.0
	max_candidates: int = 64
	max_pairs: int = 10000
	page_size: int = 1000
	max_storage_bytes: int = 10 * 1024 ** 3
	workers: int = min(4, os.cpu_count() or 1)
	strict_parse: bool = False
	checkpoint_every: int | None = 100

	def __post_init__(self) -> None:
		if type(self.parse_limits) is not EvidenceLimits:
			raise BuildError("invalid_limits", "parse_limits must be EvidenceLimits")
		self.parse_limits.__post_init__()
		for name, lower, upper in (("max_candidates", 0, 64), ("max_pairs", 0, 10000),
								   ("page_size", 1, 1000), ("max_storage_bytes", 1, (1 << 63) - 1),
								   ("workers", 1, 32)):
			value = getattr(self, name)
			if type(value) is not int or not lower <= value <= upper:
				raise BuildError("invalid_limits", f"{name} must be an integer in [{lower}, {upper}]")
		if type(self.strict_parse) is not bool:
			raise BuildError("invalid_limits", "strict_parse must be a bool")
		if self.checkpoint_every is not None and (
			type(self.checkpoint_every) is not int or not 1 <= self.checkpoint_every <= 1_000_000
		):
			raise BuildError("invalid_limits", "checkpoint_every must be None or an integer in [1, 1000000]")
		try:
			valid = (type(self.parse_timeout_seconds) in (int, float)
					 and self.parse_timeout_seconds > 0 and isfinite(self.parse_timeout_seconds))
		except OverflowError:
			valid = False
		if not valid:
			raise BuildError("invalid_limits", "parse deadline must be finite and positive")

	def policy(self) -> tuple[tuple[str, int], ...]:
		return tuple(sorted({
			"max_blob_bytes": self.parse_limits.max_blob_bytes,
			"max_candidates": self.max_candidates,
			"max_definitions": self.parse_limits.max_definitions,
			"max_pairs": self.max_pairs,
			"max_representation_bytes": self.parse_limits.max_representation_bytes,
		}.items()))


@dataclass(frozen=True, slots=True)
class BuildProgress:
	done: int
	total: int
	parsed: int
	cached: int
	timeouts: int
	checkpoints: int
	elapsed_seconds: float
	phase: str = "running"


@dataclass(frozen=True, slots=True)
class BuildResult:
	generation: str
	scope: str
	tip: GitOid
	context: IdentityContext
	status: str
	commits: int
	parsed_files: int
	cached_files: int
	ref_moved: bool
	current_tip: GitOid | None = None
	timeouts: int = 0
	checkpoints: int = 0


_FILES = """
	path BLOB PRIMARY KEY, blob_format TEXT, blob_digest BLOB, object_type TEXT,
	mode INTEGER, parse_id TEXT, binding_set_id TEXT, state_id INTEGER,
	status TEXT NOT NULL, reason TEXT NOT NULL, changed INTEGER NOT NULL
"""
_POPULATION = """
	defkey TEXT PRIMARY KEY, path BLOB NOT NULL, parse_id TEXT NOT NULL,
	version_id TEXT NOT NULL, parent_id TEXT, name TEXT NOT NULL,
	kind TEXT NOT NULL, language TEXT NOT NULL, synthetic_root INTEGER NOT NULL,
	container INTEGER NOT NULL, depth INTEGER NOT NULL,
	locator BLOB NOT NULL, parent_locator BLOB,
	own_payload BLOB, own_digest BLOB, body_payload BLOB, body_digest BLOB,
	subtree_payload BLOB, subtree_digest BLOB, own_count INTEGER, body_count INTEGER, subtree_count INTEGER, sig_none INTEGER,
	blob_format TEXT NOT NULL, blob_digest BLOB NOT NULL, object_type TEXT NOT NULL,
	mode INTEGER NOT NULL, eid TEXT, changed INTEGER NOT NULL, matched TEXT,
	uncertain TEXT, seed_reason TEXT
"""


class _Spool:
	def __init__(self, store: IndexStore, limits: BuildLimits) -> None:
		self.store = store
		self.db = store.connection
		self.limits = limits
		self.tables: list[str] = []
		self.cursors: set[sqlite3.Cursor] = set()
		self._check_ticks = 0

	def create(self, name: str, columns: str) -> None:
		self.db.execute(f"CREATE TEMP TABLE {name} ({columns})")
		self.tables.append(name)

	def setup(self) -> None:
		self.create("f2_timeline", "backward INTEGER PRIMARY KEY, object_format TEXT, digest BLOB, "
					"UNIQUE(object_format, digest)")
		self.create("f2_repr", "id TEXT PRIMARY KEY, language TEXT, own_payload BLOB, own_digest BLOB, "
					"body_payload BLOB, body_digest BLOB, subtree_payload BLOB, subtree_digest BLOB, "
					"own_count INTEGER, body_count INTEGER, subtree_count INTEGER, sig_none INTEGER")
		self.create("f2_definfo", "id TEXT PRIMARY KEY, depth INTEGER, locator BLOB, parent_locator BLOB")
		for side in ("before", "after"):
			self.create("f2_files_" + side, _FILES)
			self.create("f2_" + side, _POPULATION)
			for suffix, columns in (
				("path", "path"), ("parent", "parent_id"), ("eid", "eid"),
				("locator", "locator"), ("names", "path, name, kind, language"),
				("role", "language, kind, synthetic_root, container"),
				("own", "own_digest, language, kind, synthetic_root, container"),
				("body", "body_digest, language, kind, synthetic_root, container"),
				("subtree", "subtree_digest, language, kind, synthetic_root, container"),
				("depth", "depth, defkey"),
			):
				self.db.execute(f"CREATE INDEX f2_{side}_{suffix} ON f2_{side} ({columns})")
			self.db.execute(f"CREATE INDEX f2_files_{side}_blob ON f2_files_{side} "
							"(blob_format, blob_digest, mode, object_type)")
			self.db.execute(f"CREATE INDEX f2_files_{side}_changed ON f2_files_{side} (path) WHERE changed = 1")
			self.db.execute(f"CREATE INDEX f2_files_{side}_unknown ON f2_files_{side} (reason, path) WHERE status = 'unknown'")
			self.db.execute(f"CREATE INDEX f2_{side}_changed ON f2_{side} (path) WHERE changed = 1")
			self.db.execute(f"CREATE INDEX f2_{side}_uncertain ON f2_{side} (defkey) WHERE uncertain IS NOT NULL")
		self.db.execute("CREATE INDEX f2_before_unmatched ON f2_before (defkey) WHERE matched IS NULL")
		self.db.execute("CREATE INDEX f2_after_unmatched ON f2_after (depth, defkey) WHERE eid IS NULL")
		self.db.execute("CREATE INDEX f2_after_seeded ON f2_after (defkey) WHERE seed_reason IS NOT NULL")
		self.create("f2_graph", "source TEXT, destination TEXT, method TEXT, evidence TEXT, "
					"PRIMARY KEY(source, destination)")
		self.db.execute("CREATE INDEX f2_graph_destination ON f2_graph(destination)")
		self.create("f2_decisions", "source TEXT, destination TEXT, method TEXT, status TEXT, "
					"reason TEXT, evidence TEXT, PRIMARY KEY(source, destination, method)")
		self.db.execute("CREATE INDEX f2_decisions_destination ON f2_decisions(destination, status)")

	def check(self, *, force: bool = False) -> None:
		if not force and self.limits.max_storage_bytes >= 64 * 1024 * 1024:
			self._check_ticks += 1
			if self._check_ticks & 63:
				return
		self.store.check_storage_limit(self.limits.max_storage_bytes)

	def one(self, query: str, parameters: tuple = ()) -> sqlite3.Row | None:
		with closing(self.db.execute(query, parameters)) as cursor:
			return cursor.fetchone()

	def scalar(self, query: str, parameters: tuple = ()):
		row = self.one(query, parameters)
		return None if row is None else row[0]

	def rows(self, query: str, parameters: tuple = ()) -> Iterator[sqlite3.Row]:
		cursor = self.db.execute(query, parameters)
		self.cursors.add(cursor)
		try:
			count = 0
			while (row := cursor.fetchone()) is not None:
				yield row
				count += 1
				if count % self.limits.page_size == 0:
					self.check()
		finally:
			cursor.close()
			self.cursors.discard(cursor)

	def close(self) -> None:
		failures = []
		for cursor in tuple(self.cursors):
			try:
				cursor.close()
			except sqlite3.Error as error:
				failures.append(error)
		self.cursors.clear()
		for table in reversed(self.tables):
			try:
				self.db.execute(f"DROP TABLE IF EXISTS temp.{table}")
			except sqlite3.Error as error:
				failures.append(error)
		if failures:
			raise failures[0]


@contextmanager
def _spool(store: IndexStore, limits: BuildLimits) -> Iterator[_Spool]:
	spool = _Spool(store, limits)
	try:
		spool.setup()
		yield spool
	except BaseException as error:
		try:
			spool.close()
		except Exception as cleanup_error:
			error.add_note(f"Spool cleanup also failed: {cleanup_error}")
		raise
	else:
		spool.close()


def _walk_plan(repository: CommittedRepo, tip: GitOid,
			   since: GitOid | None) -> tuple[list[tuple[GitOid, CommittedCommit]], GitOid, str]:
	shallow = repository.shallow_boundaries()
	seen: set[GitOid] = set()
	collected: list[tuple[GitOid, CommittedCommit]] = []
	current = tip
	previous = None
	while True:
		if current in seen:
			raise BuildError("invalid_history", "First-parent history contains a cycle")
		info = repository.object_info(current)
		if info is None:
			if previous is None:
				raise BuildError("object_missing", "Pinned tip is unavailable locally")
			anchor, boundary = previous, "missing_parent"
			break
		if info.size > 5 * 1024 * 1024:
			raise BuildError("resource_limit", "Commit object exceeds the 5 MiB read bound")
		try:
			committed = repository.commit(current)
		except GitObjectError as error:
			if error.code != "object_missing" or previous is None:
				raise
			anchor, boundary = previous, "missing_parent"
			break
		seen.add(current)
		collected.append((current, committed))
		if since == current:
			collected.reverse()
			return collected, current, "bounded"
		if not committed.parents:
			anchor, boundary = current, "root"
			break
		if current in shallow:
			anchor, boundary = current, "shallow"
			break
		previous, current = current, committed.parents[0]
	if since is not None:
		raise BuildError("boundary_unavailable", "Requested boundary is not reachable on the first-parent chain")
	collected.reverse()
	return collected, anchor, boundary


def _walk_suffix_plan(repository: CommittedRepo, store: IndexStore, tip: GitOid,
					  published: str, published_tip: GitOid) -> list[tuple[GitOid, CommittedCommit]]:
	shallow = repository.shallow_boundaries()
	seen: set[GitOid] = set()
	collected: list[tuple[GitOid, CommittedCommit]] = []
	current = tip
	while current != published_tip:
		if store.connection.execute(
			"SELECT 1 FROM effective_membership WHERE generation_id = ? AND commit_format = ? AND commit_digest = ?",
			(published, *current.fields()),
		).fetchone() is not None:
			raise BuildError("rebuild_required", "History diverges before the published first-parent tip")
		if current in seen:
			raise BuildError("invalid_history", "First-parent history contains a cycle")
		info = repository.object_info(current)
		if info is None:
			raise BuildError("rebuild_required", "First-parent continuation is unavailable locally")
		if info.size > 5 * 1024 * 1024:
			raise BuildError("resource_limit", "Commit object exceeds the 5 MiB read bound")
		try:
			committed = repository.commit(current)
		except GitObjectError as error:
			if error.code != "object_missing":
				raise
			raise BuildError("rebuild_required", "First-parent continuation is unavailable locally") from error
		seen.add(current)
		collected.append((current, committed))
		if not committed.parents or current in shallow:
			raise BuildError("rebuild_required", "History does not reach the published first-parent tip")
		current = committed.parents[0]
	collected.reverse()
	return collected


def _ref_end(repository: CommittedRepo, ref: str, tip: GitOid) -> tuple[bool, GitOid | None]:
	try:
		current = repository.resolve(ref)
	except GitObjectError as error:
		if error.code not in ("git_command_failed", "invalid_revision", "object_missing"):
			raise
		return True, None
	return current != tip, current


def _status_for(store: IndexStore, generation: str) -> str:
	partial = store.connection.execute(
		f"SELECT 1 FROM effective_coverage WHERE generation_id = ? AND {model.UNCOVERED_SQL} LIMIT 1", (generation,),
	).fetchone()
	return "partial" if partial is not None else "ready"


def build(repository: CommittedRepo, store: IndexStore, *, scope: str = "default", ref: str = "HEAD",
		  since: str | None = None, rebuild: bool = False, limits: BuildLimits = BuildLimits(),
		  progress: Callable[[BuildProgress], None] | None = None) -> BuildResult:
	"""Build, continue, or explicitly rebuild a pinned first-parent timeline."""
	if type(limits) is not BuildLimits or type(rebuild) is not bool:
		raise BuildError("invalid_limits", "Expected BuildLimits and a boolean rebuild flag")
	limits.__post_init__()
	started = time.monotonic()
	try:
		previous = store.published_generation(scope)
		tip = repository.resolve(ref)
		try:
			boundary_oid = None if since is None else repository.resolve(since)
		except GitObjectError as error:
			code = "rebuild_required" if previous is not None and not rebuild else "boundary_unavailable"
			raise BuildError(code, "Cannot resolve the explicit committed boundary") from error
		parse_fp = evidence.parse_fingerprint(limits.parse_limits)
		manifest = matching.match_manifest(limits.max_candidates, limits.max_pairs)
		match_fp = matching.match_fingerprint(manifest)
		prefix_count = 0
		predecessor: str | None = None
		if previous is not None and not rebuild:
			published = store.generation(previous)
			context = store._context(published["context_id"])
			if (context.parse_fingerprint != parse_fp or context.match_fingerprint != match_fp
					or context.limits != limits.policy()
					or (boundary_oid is not None and
						(boundary_oid != context.anchor or context.boundary != "bounded"))):
				raise BuildError("rebuild_required", "A different interpretation or boundary requires an explicit rebuild")
			membership = store.connection.execute(
				"SELECT count(*), min(sequence), max(sequence) FROM effective_membership WHERE generation_id = ?", (previous,),
			).fetchone()
			if membership is None or membership[0] == 0 or membership[1] != 0 or membership[2] != membership[0] - 1:
				raise BuildError("corrupt", "Published membership is not contiguous")
			prefix_count = membership[0]
			first = store._member(previous, 0)
			last = store._member(previous, prefix_count - 1)
			if (published["state"] != "published"
					or store._row_oid(first, "commit") != context.anchor
					or store._row_oid(last, "commit") != published["tip"]
					or store._parents(context.anchor) != context.parents):
				raise BuildError("corrupt", "Published membership or anchor provenance is invalid")
			if published["tip"] == tip:
				moved, current = _ref_end(repository, ref, tip)
				return BuildResult(previous, scope, tip, context, _status_for(store, previous), prefix_count, 0, 0,
								   moved, current)
			if store.connection.execute(
				"SELECT 1 FROM effective_membership WHERE generation_id = ? AND commit_format = ? AND commit_digest = ?",
				(previous, *tip.fields()),
			).fetchone() is not None:
				raise BuildError("rebuild_required", "A shorter published timeline requires an explicit rebuild")
			pending = _walk_suffix_plan(repository, store, tip, previous, published["tip"])
			predecessor = previous
		else:
			pending, anchor, boundary = _walk_plan(repository, tip, boundary_oid)
			anchor_parents = pending[0][1].parents
			context = IdentityContext(anchor, boundary, anchor_parents, parse_fp, match_fp, limits.policy())

		total_new = len(pending)
		total_commits = prefix_count + total_new
		chunk_size = limits.checkpoint_every
		if chunk_size is None or total_new <= chunk_size:
			chunks = [pending]
		else:
			chunks = [pending[offset:offset + chunk_size] for offset in range(0, total_new, chunk_size)]

		total_parsed = 0
		total_cached = 0
		total_timeouts = 0
		done_new = 0
		checkpoints = 0
		current_predecessor = predecessor
		expected_published = previous
		current_prefix = prefix_count
		final_generation = ""
		final_status = "ready"

		with ExitStack() as resources:
			workers: list[EvidenceWorker] = []
			executor_holder: list[ThreadPoolExecutor | None] = [None]
			for chunk_index, chunk in enumerate(chunks):
				chunk_tip = chunk[-1][0]
				is_last = chunk_index == len(chunks) - 1
				with store.transaction(), _spool(store, limits) as spool:
					if store.published_generation(scope) != expected_published:
						raise BuildError("concurrent_write", "Published scope changed while building")
					for oid, committed in chunk:
						store.put_commit(oid, committed.tree, committed.parents, committed.message)
					store.put_interpretation("parse", parse_fp, (("fingerprint", parse_fp), ("policy", "byte-evidence-v1")))
					store.put_interpretation("match", match_fp, manifest)
					store.put_context(context)
					generation = store.begin_generation(scope, context, chunk_tip, predecessor=current_predecessor)
					builder = _Builder(repository, spool, None, generation, context, prefix_count=current_prefix,
									   workers=workers, max_workers=limits.workers,
									   executor_holder=executor_holder, resources=resources)
					batch: list[tuple[int, GitOid]] = []
					for offset, (oid, _) in enumerate(chunk):
						batch.append((current_prefix + offset, oid))
						if len(batch) >= 64:
							builder.advance_batch(batch)
							done_new += len(batch)
							batch.clear()
							if progress is not None:
								progress(BuildProgress(
									done=done_new, total=total_new,
									parsed=total_parsed + builder.parsed,
									cached=total_cached + builder.cached,
									timeouts=total_timeouts + builder.timeouts,
									checkpoints=checkpoints,
									elapsed_seconds=time.monotonic() - started,
									phase="running",
								))
					if batch:
						builder.advance_batch(batch)
						done_new += len(batch)
						batch.clear()
					spool.check()
					store.publish_generation(generation, max_storage_bytes=limits.max_storage_bytes)
					final_status = _status_for(store, generation)
					final_generation = generation
					total_parsed += builder.parsed
					total_cached += builder.cached
					total_timeouts += builder.timeouts
					current_predecessor = generation
					expected_published = generation
					current_prefix += len(chunk)
					spool.check()
				if not is_last:
					checkpoints += 1
					if progress is not None:
						progress(BuildProgress(
							done=done_new, total=total_new,
							parsed=total_parsed, cached=total_cached,
							timeouts=total_timeouts, checkpoints=checkpoints,
							elapsed_seconds=time.monotonic() - started,
							phase="checkpoint",
						))

		if progress is not None:
			progress(BuildProgress(
				done=done_new, total=total_new,
				parsed=total_parsed, cached=total_cached,
				timeouts=total_timeouts, checkpoints=checkpoints,
				elapsed_seconds=time.monotonic() - started,
				phase="done",
			))
		moved, current = _ref_end(repository, ref, tip)
		return BuildResult(final_generation, scope, tip, context, final_status, total_commits,
						   total_parsed, total_cached, moved, current,
						   timeouts=total_timeouts, checkpoints=checkpoints)
	except GitObjectError as error:
		raise BuildError(error.code, str(error)) from error


class _Builder:
	def __init__(self, repository: CommittedRepo, spool: _Spool, worker: EvidenceWorker | None,
				 generation: str, context: IdentityContext, *, prefix_count: int = 0,
				 workers: list[EvidenceWorker] | tuple[EvidenceWorker, ...] = (),
				 max_workers: int | None = None,
				 executor: ThreadPoolExecutor | None = None,
				 executor_holder: list[ThreadPoolExecutor | None] | None = None,
				 resources: ExitStack | None = None) -> None:
		self.repository = repository
		self.spool = spool
		self.db = spool.db
		self.store = spool.store
		self.limits = spool.limits
		if isinstance(workers, list):
			self.workers = workers
		elif workers:
			self.workers = list(workers)
		elif worker is not None:
			self.workers = [worker]
		else:
			self.workers = []
		self.worker: EvidenceWorker | None = self.workers[0] if self.workers else worker
		self._max_workers = max(1, max_workers if max_workers is not None else max(1, len(self.workers)))
		self._executor_holder: list[ThreadPoolExecutor | None] = (
			executor_holder if executor_holder is not None else [executor]
		)
		self._resources = resources
		self._free_workers: deque[int] = deque(range(len(self.workers)))
		self._pending: dict[bytes, tuple[GitObjectInfo, GitObject, Future[EvidenceBundle], int]] = {}
		self.generation = generation
		self.context = context
		self.parsed = 0
		self.cached = 0
		self.timeouts = 0
		self.sequence = 0
		self.commit = context.anchor
		self.parent: GitOid | None = None
		self.parents: tuple[GitOid, ...] = ()
		self.considered = 0
		self.limited = False
		self.gaps: dict[str, bool] = {}
		self._dirty_paths: set[bytes] = set()
		self._synced = False
		self._frontier_lazy = False
		self._hydrated_paths: set[bytes] = set()
		self._hydrated_languages: set[str] = set()
		self._loaded_reprs: set[str] = set()
		self._loaded_definfos: set[str] = set()
		self._seed_occurrences: dict[str, str] = {}
		self._count_cache: dict[tuple[str, str, str, str, int, int, bytes, bytes], int] = {}
		self._shingle_cache: OrderedDict[str, frozenset[tuple[str, ...]] | None] = OrderedDict()
		self._prefetched_changes: dict[tuple[GitOid, GitOid], tuple[GitTreeChange, ...]] = {}
		if prefix_count:
			self.sequence = prefix_count - 1
			member = self.store._member(generation, self.sequence)
			self.commit = GitOid(member["commit_format"], member["commit_digest"])
			self.parents = self.store._parents(self.commit)
			self.parent = self.parents[0] if self.sequence else None
			self._frontier_lazy = True
			self._load_frontier()

	def _load_frontier(self) -> None:
		"""Seed file-level frontier tables; entity rows hydrate lazily per touched language."""
		self.db.execute(
			"INSERT INTO f2_files_before SELECT state.path, state.blob_format, state.blob_digest, "
			"state.object_type, state.mode, state.parse_id, state.binding_set_id, state.id, state.status, "
			"(SELECT reason FROM coverage WHERE generation_id = state.generation_id "
			"AND sequence = state.from_seq AND path = state.path AND category = 'extraction'), 0 "
			"FROM effective_frontier ef JOIN file_state state ON state.id = ef.file_state_id "
			"WHERE ef.generation_id = ?", (self.generation,),
		)
		self.db.execute("INSERT INTO f2_files_after SELECT * FROM f2_files_before")
		self._synced = True

	def _hydrate_frontier_rows(
		self, rows: list[sqlite3.Row], *, include_after: bool, mark_changed: bool = False,
	) -> None:
		"""Bulk-load f2_repr/f2_definfo/f2_before (and optionally f2_after) for frontier paths."""
		todo = [row for row in rows if row["path"] not in self._hydrated_paths]
		if not todo:
			return
		parse_ids = sorted({row["parse_id"] for row in todo if row["parse_id"] is not None})
		parse_meta: dict[str, tuple[bytes, str]] = {}
		chunk_size = 500
		for offset in range(0, len(parse_ids), chunk_size):
			chunk = parse_ids[offset:offset + chunk_size]
			placeholders = ",".join("?" for _ in chunk)
			for prow in self.db.execute(
				f"SELECT id, path, language FROM parse_result WHERE id IN ({placeholders})", chunk,
			).fetchall():
				parse_meta[prow["id"]] = (prow["path"], prow["language"])
		if len(parse_meta) != len(parse_ids):
			raise BuildError("corrupt", "Stored frontier has no parse evidence")

		defs_by_parse: dict[str, list[sqlite3.Row]] = {}
		missing_versions: set[str] = set()
		for offset in range(0, len(parse_ids), chunk_size):
			chunk = parse_ids[offset:offset + chunk_size]
			placeholders = ",".join("?" for _ in chunk)
			for drow in self.db.execute(
				"SELECT id, parse_id, version_id, kind, terminal_name, parent_id, discriminator_json "
				f"FROM definition WHERE parse_id IN ({placeholders})", chunk,
			).fetchall():
				defs_by_parse.setdefault(drow["parse_id"], []).append(drow)
				if drow["version_id"] not in self._loaded_reprs:
					missing_versions.add(drow["version_id"])

		if missing_versions:
			version_list = sorted(missing_versions)
			repr_batch: list[tuple] = []
			found_versions = 0
			for offset in range(0, len(version_list), chunk_size):
				chunk = version_list[offset:offset + chunk_size]
				placeholders = ",".join("?" for _ in chunk)
				for vrow in self.db.execute(
					f"SELECT id, canonical_payload, repr_meta FROM version WHERE id IN ({placeholders})",
					chunk,
				).fetchall():
					found_versions += 1
					try:
						v_language, own_p, own_c, body_p, body_c, sub_p, sub_c, sig_none = extract_version_representations(
							vrow["canonical_payload"], vrow["repr_meta"],
						)
					except ValueError as error:
						raise BuildError("corrupt", f"Corrupt stored version payload: {error}") from error
					repr_batch.append((
						vrow["id"], v_language,
						own_p, matching.representation_digest(own_p),
						body_p, matching.representation_digest(body_p),
						sub_p, matching.representation_digest(sub_p),
						own_c, body_c, sub_c, sig_none,
					))
					self._loaded_reprs.add(vrow["id"])
			if found_versions != len(version_list):
				raise BuildError("corrupt", "Stored definition has no version")
			if repr_batch:
				self.db.executemany(
					"INSERT OR IGNORE INTO f2_repr VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", repr_batch,
				)

		definfo_batch: list[tuple] = []
		for pid in parse_ids:
			parse_path, parse_lang = parse_meta[pid]
			drows = defs_by_parse.get(pid)
			if not drows:
				continue
			if all(d["id"] in self._loaded_definfos for d in drows):
				continue
			drows.sort(key=lambda item: len(_load(item["discriminator_json"])))
			locators: dict[str, bytes] = {}
			for drow in drows:
				did = drow["id"]
				depth = len(_load(drow["discriminator_json"]))
				parent_id = drow["parent_id"]
				if parent_id is None:
					parent_loc = None
				else:
					parent_loc = locators.get(parent_id)
					if parent_loc is None:
						parent_loc = self.spool.scalar("SELECT locator FROM f2_definfo WHERE id = ?", (parent_id,))
						if parent_loc is None:
							raise BuildError("invalid_record", "Definition parent was not prepared first")
				locator = canonical_encode("structural-locator", (
					parse_path, parse_lang, drow["kind"], drow["terminal_name"], parent_loc,
				))
				locators[did] = locator
				if did not in self._loaded_definfos:
					definfo_batch.append((did, depth, locator, parent_loc))
					self._loaded_definfos.add(did)
		if definfo_batch:
			self.db.executemany("INSERT OR IGNORE INTO f2_definfo VALUES (?, ?, ?, ?)", definfo_batch)

		changed_flag = 1 if mark_changed else 0
		matched_expr = "NULL" if mark_changed else "definition.id"
		paths = [row["path"] for row in todo]
		for offset in range(0, len(paths), chunk_size):
			chunk = paths[offset:offset + chunk_size]
			placeholders = ",".join("?" for _ in chunk)
			self.db.execute(
				"INSERT INTO f2_before SELECT definition.id, files.path, definition.parse_id, definition.version_id, "
				"definition.parent_id, definition.terminal_name, definition.kind, repr.language, definition.synthetic_root, "
				"EXISTS(SELECT 1 FROM definition child WHERE child.parent_id = definition.id), info.depth, info.locator, "
				"info.parent_locator, repr.own_payload, repr.own_digest, repr.body_payload, repr.body_digest, "
				"repr.subtree_payload, repr.subtree_digest, repr.own_count, repr.body_count, repr.subtree_count, repr.sig_none, files.blob_format, "
				f"files.blob_digest, files.object_type, files.mode, binding.eid, {changed_flag}, {matched_expr}, NULL, NULL "
				"FROM f2_files_before files JOIN definition ON definition.parse_id = files.parse_id "
				"JOIN f2_repr repr ON repr.id = definition.version_id "
				"JOIN f2_definfo info ON info.id = definition.id LEFT JOIN binding "
				"ON binding.binding_set_id = files.binding_set_id AND binding.definition_id = definition.id "
				f"WHERE files.path IN ({placeholders}) AND files.status = 'present'",
				chunk,
			)
		if include_after:
			unchanged = [p for p in paths if p not in self._dirty_paths]
			for offset in range(0, len(unchanged), chunk_size):
				chunk = unchanged[offset:offset + chunk_size]
				placeholders = ",".join("?" for _ in chunk)
				self.db.execute(
					f"INSERT INTO f2_after SELECT * FROM f2_before WHERE path IN ({placeholders})",
					chunk,
				)
		self._hydrated_paths.update(paths)
		self._count_cache.clear()
		self.spool.check()

	def _hydrate_languages(self, languages: list[str]) -> None:
		"""Hydrate unchanged frontier files only for languages that still have unmatched targets."""
		if not self._frontier_lazy:
			return
		for language in languages:
			if language in self._hydrated_languages:
				continue
			lang_rows = [
				r for r in self.db.execute(
					"SELECT f.path, f.parse_id, f.binding_set_id FROM f2_files_before f "
					"JOIN parse_result pr ON pr.id = f.parse_id "
					"WHERE f.status = 'present' AND f.changed = 0 AND pr.language = ?",
					(language,),
				).fetchall()
				if r["path"] not in self._hydrated_paths
			]
			if lang_rows:
				self._hydrate_frontier_rows(lang_rows, include_after=True, mark_changed=False)
			self._hydrated_languages.add(language)

	def _metadata(self, result: ParseResult, versions: tuple[EntityVersion, ...] = ()) -> None:
		supplied = {version.id: version for version in versions}
		for definition in sorted(result.definitions, key=lambda item: len(item.discriminator)):
			if definition.version_id not in self._loaded_reprs and self.spool.one("SELECT 1 FROM f2_repr WHERE id = ?", (definition.version_id,)) is None:
				version = supplied.get(definition.version_id)
				if version is not None:
					values = []
					for part in (version.own, version.body, version.subtree):
						payload = matching.representation_payload(part)
						values.extend((payload, matching.representation_digest(payload)))
					self.db.execute("INSERT INTO f2_repr VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
									(definition.version_id, version.language, *values,
									 None if version.own is None else len(version.own),
									 None if version.body is None else len(version.body),
									 None if version.subtree is None else len(version.subtree),
									 int(version.signature is None)))
				else:
					vrow = self.db.execute(
						"SELECT canonical_payload, repr_meta FROM version WHERE id = ?", (definition.version_id,),
					).fetchone()
					if vrow is None:
						raise BuildError("corrupt", "Stored definition has no version")
					try:
						v_language, own_p, own_c, body_p, body_c, sub_p, sub_c, sig_none = extract_version_representations(
							vrow["canonical_payload"], vrow["repr_meta"],
						)
					except ValueError as error:
						raise BuildError("corrupt", f"Corrupt stored version payload: {error}") from error
					self.db.execute(
						"INSERT INTO f2_repr VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
						(definition.version_id, v_language,
						 own_p, matching.representation_digest(own_p),
						 body_p, matching.representation_digest(body_p),
						 sub_p, matching.representation_digest(sub_p),
						 own_c, body_c, sub_c, sig_none),
					)
			self._loaded_reprs.add(definition.version_id)
			if definition.id not in self._loaded_definfos and self.spool.one("SELECT 1 FROM f2_definfo WHERE id = ?", (definition.id,)) is None:
				parent = None if definition.parent_id is None else self.spool.scalar(
					"SELECT locator FROM f2_definfo WHERE id = ?", (definition.parent_id,),
				)
				if definition.parent_id is not None and parent is None:
					raise BuildError("invalid_record", "Definition parent was not prepared first")
				locator = canonical_encode("structural-locator", (
					result.path, result.language, definition.kind, definition.names[-1], parent,
				))
				self.db.execute("INSERT INTO f2_definfo VALUES (?, ?, ?, ?)",
								(definition.id, len(definition.discriminator), locator, parent))
			self._loaded_definfos.add(definition.id)

	def _ensure_worker(self, idx: int = 0) -> EvidenceWorker:
		while len(self.workers) <= idx:
			new_idx = len(self.workers)
			created = EvidenceWorker(self.limits.parse_timeout_seconds)
			if self._resources is not None:
				self._resources.enter_context(created)
			self.workers.append(created)
			self._free_workers.append(new_idx)
		if self.worker is None:
			self.worker = self.workers[0]
		return self.workers[idx]

	def _ensure_executor(self) -> ThreadPoolExecutor:
		executor = self._executor_holder[0]
		if executor is None:
			executor = ThreadPoolExecutor(max_workers=self._max_workers)
			if self._resources is not None:
				self._resources.enter_context(executor)
			self._executor_holder[0] = executor
		return executor

	def _replace_worker(self, idx: int) -> None:
		try:
			self.workers[idx].close()
		except Exception:
			pass
		replacement = EvidenceWorker(self.limits.parse_timeout_seconds)
		if self._resources is not None:
			self._resources.enter_context(replacement)
		self.workers[idx] = replacement
		if idx == 0:
			self.worker = replacement

	def _parse(self, entry: GitTreeEntry, *, load_metadata: bool = True) -> tuple[ParseResult | None, str]:
		pending = self._pending.pop(entry.path, None)
		if entry.object_type != "blob" or entry.mode not in (0o100644, 0o100755):
			if pending is not None:
				pending[2].cancel()
				self._free_workers.append(pending[3])
			return None, "non_source_object"
		parse_id = content_id("par1", (self.context.parse_fingerprint, entry.oid.fields(), entry.path))
		result = self.store.get_parse(parse_id)
		if result is not None:
			if pending is not None:
				pending[2].cancel()
				self._free_workers.append(pending[3])
			self.cached += 1
			self.store.put_coverage(self.generation, self.sequence, entry.path,
								"source_availability", "unchecked_cached_source", None)
			if load_metadata:
				self._metadata(result)
			self.spool.check()
			return result, result.status.value
		info = pending[0] if pending is not None else self.repository.object_info(entry.oid)
		if info is None:
			if pending is not None:
				pending[2].cancel()
				self._free_workers.append(pending[3])
			return None, "missing_object"
		if info.object_type != "blob":
			if pending is not None:
				pending[2].cancel()
				self._free_workers.append(pending[3])
			raise BuildError("invalid_object", "Regular tree entry does not name a blob")
		if info.size > self.limits.parse_limits.max_blob_bytes:
			if pending is not None:
				pending[2].cancel()
				self._free_workers.append(pending[3])
			spec = evidence._spec_for_path(entry.path)
			result = ParseResult(self.context.parse_fingerprint, entry.oid, entry.path,
								 None if spec is None else spec.name, ParseStatus.OVERSIZED,
								 info.size, (), ("source exceeds max_blob_bytes",))
			self.store.put_parse(result, ())
			if load_metadata:
				self._metadata(result)
		elif evidence._spec_for_path(entry.path) is None:
			if pending is not None:
				pending[2].cancel()
				self._free_workers.append(pending[3])
			reason = (
				"excluded by code-first policy (lockfile or generated artifact)"
				if evidence._is_excluded_path(entry.path)
				else "no registered byte adapter for extension"
			)
			result = ParseResult(self.context.parse_fingerprint, entry.oid, entry.path,
								 None, ParseStatus.UNSUPPORTED_LANGUAGE,
								 info.size, (), (reason,))
			self.parsed += 1
			self.store.put_parse(result, ())
			if load_metadata:
				self._metadata(result)
		else:
			source = pending[1] if pending is not None else self.repository.read_object(entry.oid)
			if source is None:
				if pending is not None:
					pending[2].cancel()
					self._free_workers.append(pending[3])
				return None, "missing_object"
			if source.object_type != "blob" or len(source.data) != info.size:
				if pending is not None:
					pending[2].cancel()
					self._free_workers.append(pending[3])
				raise BuildError("invalid_object", "Blob metadata and payload disagree")
			worker_idx = pending[3] if pending is not None else 0
			try:
				bundle = (pending[2].result() if pending is not None else
						  self._ensure_worker(0).parse(source.data, entry.path, entry.oid.object_format, self.limits.parse_limits))
			except EvidenceWorkerError as error:
				if error.code == "resource_limit" and not self.limits.strict_parse:
					self._replace_worker(worker_idx)
					self.timeouts += 1
					self.spool.check()
					return None, "parse_timeout"
				raise
			finally:
				if pending is not None:
					self._free_workers.append(worker_idx)
			self.parsed += 1
			result = bundle.result
			if (result.id != parse_id or result.parse_fingerprint != self.context.parse_fingerprint
					or result.blob != entry.oid or result.path != entry.path or result.byte_length != info.size):
				raise BuildError("parse_mismatch", "Worker returned a different source or parse interpretation")
			self.store.put_parse(result, bundle.versions)
			if load_metadata:
				self._metadata(result, bundle.versions)
			del bundle, source
		if result.byte_length != info.size:
			raise BuildError("parse_mismatch", "Cached parse byte count disagrees with the committed object")
		self.spool.check()
		return result, result.status.value

	def _queue_prefetch(self, entry: GitTreeEntry) -> None:
		if (self._max_workers <= 1
				or entry.object_type != "blob" or entry.mode not in (0o100644, 0o100755)):
			return
		if evidence._spec_for_path(entry.path) is None:
			return
		if not self._free_workers and len(self.workers) >= self._max_workers:
			return
		parse_id = content_id("par1", (self.context.parse_fingerprint, entry.oid.fields(), entry.path))
		if self.spool.one("SELECT 1 FROM parse_result WHERE id = ?", (parse_id,)) is not None:
			return
		info = self.repository.object_info(entry.oid)
		if info is not None and info.object_type == "blob" and info.size <= self.limits.parse_limits.max_blob_bytes:
			source = self.repository.read_object(entry.oid)
			if source is not None:
				if not self._free_workers:
					self._ensure_worker(len(self.workers))
				worker_idx = self._free_workers.popleft()
				worker = self.workers[worker_idx]
				executor = self._ensure_executor()
				future = executor.submit(worker.parse, source.data, entry.path,
										 entry.oid.object_format, self.limits.parse_limits)
				self._pending[entry.path] = (info, source, future, worker_idx)

	def _drain_pending(self) -> None:
		for _, _, future, worker_idx in self._pending.values():
			if not future.cancel():
				try:
					future.result()
				except EvidenceWorkerError:
					self._replace_worker(worker_idx)
				except BaseException:
					pass
			self._free_workers.append(worker_idx)
		self._pending.clear()

	def _prefetch(self, page: tuple[GitTreeEntry, ...]) -> Iterator[GitTreeEntry]:
		if self._max_workers <= 1 or len(page) <= 1:
			yield from page
			return
		queued: deque[GitTreeEntry] = deque()
		max_buffer = self._max_workers * 16
		try:
			for entry in page:
				while len(self._pending) >= self._max_workers or len(queued) >= max_buffer:
					yield queued.popleft()
				self._queue_prefetch(entry)
				queued.append(entry)
			yield from queued
		finally:
			self._drain_pending()

	def _prefetch_changes(self, page: tuple[GitTreeChange, ...]) -> Iterator[GitTreeChange]:
		if self._max_workers <= 1 or len(page) <= 1:
			yield from page
			return
		queued: deque[GitTreeChange] = deque()
		max_buffer = self._max_workers * 16
		try:
			for change in page:
				while len(self._pending) >= self._max_workers or len(queued) >= max_buffer:
					yield queued.popleft()
				if change.after is not None:
					self._queue_prefetch(change.after)
				queued.append(change)
			yield from queued
		finally:
			self._drain_pending()

	def _load_after_entities(self, path: bytes | None = None) -> None:
		if path is None:
			self.db.execute(
				"INSERT INTO f2_after SELECT definition.id, files.path, definition.parse_id, definition.version_id, "
				"definition.parent_id, definition.terminal_name, definition.kind, repr.language, definition.synthetic_root, "
				"EXISTS(SELECT 1 FROM definition child WHERE child.parent_id = definition.id), info.depth, info.locator, "
				"info.parent_locator, repr.own_payload, repr.own_digest, repr.body_payload, repr.body_digest, "
				"repr.subtree_payload, repr.subtree_digest, repr.own_count, repr.body_count, repr.subtree_count, repr.sig_none, files.blob_format, "
				"files.blob_digest, files.object_type, files.mode, NULL, 1, NULL, NULL, NULL "
				"FROM f2_files_after files JOIN definition ON definition.parse_id = files.parse_id "
				"JOIN version ON version.id = definition.version_id JOIN f2_repr repr ON repr.id = version.id "
				"JOIN f2_definfo info ON info.id = definition.id WHERE files.status = 'present'",
			)
		else:
			self.db.execute(
				"INSERT INTO f2_after SELECT definition.id, files.path, definition.parse_id, definition.version_id, "
				"definition.parent_id, definition.terminal_name, definition.kind, repr.language, definition.synthetic_root, "
				"EXISTS(SELECT 1 FROM definition child WHERE child.parent_id = definition.id), info.depth, info.locator, "
				"info.parent_locator, repr.own_payload, repr.own_digest, repr.body_payload, repr.body_digest, "
				"repr.subtree_payload, repr.subtree_digest, repr.own_count, repr.body_count, repr.subtree_count, repr.sig_none, files.blob_format, "
				"files.blob_digest, files.object_type, files.mode, NULL, 1, NULL, NULL, NULL "
				"FROM f2_files_after files JOIN definition ON definition.parse_id = files.parse_id "
				"JOIN version ON version.id = definition.version_id JOIN f2_repr repr ON repr.id = version.id "
				"JOIN f2_definfo info ON info.id = definition.id WHERE files.path = ? AND files.status = 'present'",
				(path,),
			)

	def _apply_change(self, path: bytes, after: GitTreeEntry | None) -> None:
		self._dirty_paths.add(path)
		self.db.execute("UPDATE f2_files_before SET changed = 1 WHERE path = ?", (path,))
		if self._frontier_lazy and path not in self._hydrated_paths:
			before_file = self.db.execute(
				"SELECT path, parse_id, binding_set_id FROM f2_files_before WHERE path = ? AND status = 'present'",
				(path,),
			).fetchone()
			if before_file is not None:
				self._hydrate_frontier_rows([before_file], include_after=False, mark_changed=True)
			else:
				self._hydrated_paths.add(path)
		else:
			self.db.execute("UPDATE f2_before SET changed = 1, matched = NULL WHERE path = ?", (path,))
		self.db.execute("DELETE FROM f2_files_after WHERE path = ?", (path,))
		self.db.execute("DELETE FROM f2_after WHERE path = ?", (path,))
		if after is None:
			self.db.execute(
				"INSERT INTO f2_files_after VALUES (?, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'removed', 'removed', 1)",
				(path,),
			)
			return
		result, reason = self._parse(after)
		self.db.execute(
			"INSERT INTO f2_files_after VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, 1)",
			(after.path, *after.oid.fields(), after.object_type, after.mode,
			 None if result is None else result.id,
			 "present" if result is not None and result.complete else "unknown", reason),
		)
		if result is not None and result.complete:
			self._load_after_entities(after.path)
		del result

	def _commit_tree(self, oid: GitOid) -> GitOid:
		row = self.store._commit(oid)
		return GitOid(row["tree_format"], row["tree_digest"])

	def _inventory(self) -> None:
		if not self._synced:
			with closing(self.repository.iter_tree(self.commit, page_size=self.limits.page_size)) as pages:
				for page in pages:
					for entry in self._prefetch(page):
						self._dirty_paths.add(entry.path)
						result, reason = self._parse(entry)
						self.db.execute(
							"INSERT INTO f2_files_after VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, 1)",
							(entry.path, *entry.oid.fields(), entry.object_type, entry.mode,
							 None if result is None else result.id,
							 "present" if result is not None and result.complete else "unknown", reason),
						)
						del result
					self.spool.check()
			self._load_after_entities()
			return

		assert self.parent is not None
		parent_tree = self._commit_tree(self.parent)
		commit_tree = self._commit_tree(self.commit)
		prefetched = self._prefetched_changes.get((parent_tree, commit_tree))
		if prefetched is not None:
			page_size = self.limits.page_size
			for offset in range(0, len(prefetched), page_size):
				page = prefetched[offset:offset + page_size]
				for change in self._prefetch_changes(page):
					self._apply_change(change.path, change.after)
				self.spool.check()
		else:
			with closing(self.repository.changes(
				self.parent, self.commit, page_size=self.limits.page_size,
				parent_tree=parent_tree, commit_tree=commit_tree,
			)) as pages:
				for page in pages:
					for change in self._prefetch_changes(page):
						self._apply_change(change.path, change.after)
					self.spool.check()
		# Recheck any previously missing objects in case the loose object was restored locally.
		missing = tuple(self.spool.rows(
			"SELECT path, blob_format, blob_digest, object_type, mode FROM f2_files_before "
			"WHERE status = 'unknown' AND reason = 'missing_object' ORDER BY path",
		))
		for row in missing:
			if row["path"] in self._dirty_paths:
				continue
			entry = GitTreeEntry(
				row["path"], GitOid(row["blob_format"], row["blob_digest"]),
				row["object_type"], row["mode"],
			)
			self._apply_change(row["path"], entry)
			self.spool.check()

	def _gap(self, language: str) -> bool:
		if language in self.gaps:
			return self.gaps[language]
		excluded = ", ".join(f"'{value}'" for value in model.EXCLUDED_EXTRACTION)
		with closing(self.spool.rows(
			f"SELECT path FROM f2_files_before WHERE status = 'unknown' "
			f"AND reason NOT IN ({excluded}) UNION "
			f"SELECT path FROM f2_files_after WHERE status = 'unknown' "
			f"AND reason NOT IN ({excluded})",
		)) as rows:
			for row in rows:
				spec = evidence._spec_for_path(row[0])
				if spec is not None and spec.name == language:
					self.gaps[language] = True
					return True
		self.gaps[language] = False
		return False

	def _entity(self, side: str, identifier: str) -> sqlite3.Row:
		row = self.spool.one(f"SELECT * FROM f2_{side} WHERE defkey = ?", (identifier,))
		if row is None:
			raise BuildError("invalid_record", "Matching endpoint is outside the complete population")
		return row

	def _count(self, side: str, row: sqlite3.Row, part: str) -> int:
		key = (side, part, row["language"], row["kind"], row["synthetic_root"], row["container"],
			   row[part + "_digest"], row[part + "_payload"])
		cached = self._count_cache.get(key)
		if cached is not None:
			return cached
		count = self.spool.scalar(
			f"SELECT count(*) FROM f2_{side} WHERE language = ? AND kind = ? AND synthetic_root = ? "
			f"AND container = ? AND {part}_digest = ? AND {part}_payload = ?",
			(row["language"], row["kind"], row["synthetic_root"], row["container"],
			 row[part + "_digest"], row[part + "_payload"]),
		)
		self._count_cache[key] = count
		return count

	def _equivalents(self, side: str, row: sqlite3.Row, part: str) -> Iterator[sqlite3.Row]:
		return self.spool.rows(
			f"SELECT defkey FROM f2_{side} WHERE language = ? AND kind = ? AND synthetic_root = ? "
			f"AND container = ? AND {part}_digest = ? AND {part}_payload = ? ORDER BY defkey",
			(row["language"], row["kind"], row["synthetic_root"], row["container"],
			 row[part + "_digest"], row[part + "_payload"]),
		)

	def _uncertain(self, side: str, identifier: str, reason: str = "unmatched") -> None:
		self.db.execute(f"UPDATE f2_{side} SET uncertain = CASE "
						"WHEN uncertain IN ('ambiguous', 'kind_changed') THEN uncertain ELSE ? END WHERE defkey = ?",
						(reason, identifier))

	def _evidence(self, before: sqlite3.Row, after: sqlite3.Row, method: str,
				  old_count: int, new_count: int) -> tuple:
		part = {"exact_body": "body", "exact_subtree": "subtree"}.get(method, "own")
		if method == "exact_blob":
			old_digest = matching.representation_digest(canonical_encode("blob-entry", (
				before["blob_format"], before["blob_digest"], before["object_type"], before["mode"],
			)))
			new_digest = matching.representation_digest(canonical_encode("blob-entry", (
				after["blob_format"], after["blob_digest"], after["object_type"], after["mode"],
			)))
		else:
			old_digest, new_digest = before[part + "_digest"], after[part + "_digest"]
		complete = not self._gap(after["language"])
		count_known = complete or method == "structural_locator"
		population = "full-before-and-after-compatible-language-kind-role; unsupported-excluded"
		if method == "structural_locator":
			population = "full-before-and-after-structural-sibling-groups"
		elif method == "exact_blob":
			population = "full-before-and-after-file-entries; blob-type-mode"
		return tuple(sorted({
			"after_digest": new_digest,
			"before_digest": old_digest,
			"coverage": (("compatible_population_complete", int(complete)),
						 ("count_known", int(count_known)), ("omitted", 0 if count_known else None)),
			"destination_count": new_count,
			"policy": "strict-v1",
			"population": population,
			"source_count": old_count,
		}.items()))

	def _propose(self, before: sqlite3.Row, after: sqlite3.Row, method: str,
				 old_count: int = 1, new_count: int = 1,
				 *, sibling_counts: tuple[int, int] | None = None) -> None:
		evidence = self._evidence(before, after, method, old_count, new_count)
		if sibling_counts is not None:
			evidence = tuple(sorted({**dict(evidence),
				"matching_scope": "same-locator-established-parent-siblings",
				"sibling_source_count": sibling_counts[0],
				"sibling_destination_count": sibling_counts[1],
			}.items()))
		self.db.execute("INSERT OR IGNORE INTO f2_graph VALUES (?, ?, ?, ?)",
						(before["defkey"], after["defkey"], method,
						 _dump(evidence)))

	def _accept_graph(self) -> None:
		for pair in self.spool.rows(
			"SELECT graph.*, (SELECT count(*) FROM f2_graph other WHERE other.source = graph.source) old_degree, "
			"(SELECT count(*) FROM f2_graph other WHERE other.destination = graph.destination) new_degree "
			"FROM f2_graph graph ORDER BY source, destination",
		):
			if pair["old_degree"] != 1 or pair["new_degree"] != 1:
				self._uncertain("before", pair["source"], "ambiguous")
				self._uncertain("after", pair["destination"], "ambiguous")
				continue
			before = self._entity("before", pair["source"])
			after = self._entity("after", pair["destination"])
			if before["matched"] is not None or after["eid"] is not None:
				raise BuildError("invalid_record", "Frozen tier attempted to reuse an accepted endpoint")
			self.db.execute("UPDATE f2_before SET matched = ? WHERE defkey = ?",
							(pair["destination"], pair["source"]))
			self.db.execute("UPDATE f2_after SET matched = ?, eid = ? WHERE defkey = ?",
							(pair["source"], before["eid"], pair["destination"]))
			self.db.execute("INSERT INTO f2_decisions VALUES (?, ?, ?, 'accepted', 'strict_policy', ?)",
							(pair["source"], pair["destination"], pair["method"], pair["evidence"]))
		self.db.execute("DELETE FROM f2_graph")

	def _copy_guard(self, before: sqlite3.Row, after: sqlite3.Row) -> bool:
		if before["synthetic_root"]:
			return False
		if self._frontier_lazy:
			langs = [lang for lang in (before["language"], after["language"])
					 if lang is not None and lang not in self._hydrated_languages]
			if langs:
				self._hydrate_languages(langs)
		parts = ("subtree",) if before["container"] else ("own", "body")
		count_field = "subtree_count" if before["container"] else "body_count"
		for part in parts:
			# Stable, preexisting duplicates do not demonstrate a new copy or swap.
			if (before[part + "_payload"] == after[part + "_payload"]
					and self._count("before", before, part) > 1):
				continue
			if (before[count_field] or 0) >= matching.MIN_BODY_TOKENS and self.spool.one(
				f"SELECT 1 FROM f2_after WHERE language = ? AND kind = ? AND {part}_digest = ? "
				f"AND {part}_payload = ? AND locator != ? AND synthetic_root = ? AND container = ? LIMIT 1",
				(before["language"], before["kind"], before[part + "_digest"],
				 before[part + "_payload"], before["locator"], before["synthetic_root"], before["container"]),
			) is not None:
				return True
		parts = ("subtree",) if after["container"] else ("own", "body")
		count_field = "subtree_count" if after["container"] else "body_count"
		for part in parts:
			if (before[part + "_payload"] == after[part + "_payload"]
					and self._count("before", before, part) > 1):
				continue
			if (after[count_field] or 0) >= matching.MIN_BODY_TOKENS and self.spool.one(
				f"SELECT 1 FROM f2_before other WHERE language = ? AND kind = ? AND {part}_digest = ? "
				f"AND {part}_payload = ? AND locator != ? AND synthetic_root = ? AND container = ? AND EXISTS "
				"(SELECT 1 FROM f2_after retained WHERE retained.locator = other.locator) LIMIT 1",
				(after["language"], after["kind"], after[part + "_digest"],
				 after[part + "_payload"], after["locator"], after["synthetic_root"], after["container"]),
			) is not None:
				return True
		return False

	def _exact_sibling(self, after: sqlite3.Row, parent_eid: str,
					   counts: tuple[int, int]) -> bool:
		part = "subtree" if after["container"] else "own"
		if after[part + "_payload"] is None or self._gap(after["language"]):
			return False
		if self._frontier_lazy and after["language"] not in self._hydrated_languages:
			self._hydrate_languages([after["language"]])
		if any(self._count(side, after, part) != 1 for side in ("before", "after")):
			return False
		with closing(self._equivalents("before", after, part)) as sources:
			before = self._entity("before", next(sources)[0])
		if (before["matched"] is not None or before["locator"] != after["locator"]
				or before["parent_id"] is None
				or self._entity("before", before["parent_id"])["eid"] != parent_eid):
			return False
		if self._copy_guard(before, after):
			self._refusal(before, after, "exact_" + part, "ambiguous", "copy_or_swap", 1, 1)
			return False
		self._propose(before, after, "exact_" + part, sibling_counts=counts)
		return True

	def _structural(self) -> None:
		before_groups: dict[tuple[bytes, str, str, str, str | None], list[str]] = {}
		for b_defkey, b_path, b_name, b_kind, b_lang, b_peid in self.db.execute(
			"SELECT child.defkey, child.path, child.name, child.kind, child.language, parent.eid "
			"FROM f2_before child LEFT JOIN f2_before parent ON parent.defkey = child.parent_id "
			"WHERE child.changed = 1 AND child.language IS NOT NULL",
		):
			before_groups.setdefault((b_path, b_name, b_kind, b_lang, b_peid), []).append(b_defkey)
		marked_before_ambiguous: set[tuple[bytes, str, str, str, str | None]] = set()
		for depth in self.spool.rows(
			"SELECT DISTINCT depth FROM f2_after INDEXED BY f2_after_changed WHERE changed = 1 ORDER BY depth",
		):
			after_counts: dict[tuple[bytes, str, str, str, str | None], int] = {}
			for a_path, a_name, a_kind, a_lang, a_peid in self.db.execute(
				"SELECT child.path, child.name, child.kind, child.language, parent.eid "
				"FROM f2_after child INDEXED BY f2_after_changed "
				"LEFT JOIN f2_after parent ON parent.defkey = child.parent_id "
				"WHERE child.changed = 1 AND child.language IS NOT NULL",
			):
				akey = (a_path, a_name, a_kind, a_lang, a_peid)
				after_counts[akey] = after_counts.get(akey, 0) + 1
			targets = self.db.execute(
				"SELECT child.*, parent.eid AS _resolved_parent_eid "
				"FROM f2_after child LEFT JOIN f2_after parent ON parent.defkey = child.parent_id "
				"WHERE child.depth = ? AND child.changed = 1 AND child.eid IS NULL "
				"ORDER BY child.defkey",
				(depth[0],),
			).fetchall()
			for after in targets:
				parent_eid = None if after["parent_id"] is None else after["_resolved_parent_eid"]
				if not after["synthetic_root"] and parent_eid is None:
					continue
				lang = after["language"]
				if lang is None:
					continue
				key = (after["path"], after["name"], after["kind"], lang, parent_eid)
				before_keys = before_groups.get(key)
				before_count = len(before_keys) if before_keys else 0
				after_count = after_counts.get(key, 0)
				if before_count != 1 or after_count != 1:
					if (before_count and parent_eid is not None
							and self._exact_sibling(after, parent_eid, (before_count, after_count))):
						continue
					if before_count:
						self._uncertain("after", after["defkey"], "ambiguous")
						if key not in marked_before_ambiguous:
							marked_before_ambiguous.add(key)
							self.db.executemany(
								"UPDATE f2_before SET uncertain = 'ambiguous' WHERE defkey = ?",
								[(dk,) for dk in before_keys],
							)
					continue
				source = before_keys[0]
				before = self._entity("before", source)
				if before["matched"] is not None:
					continue
				if self._copy_guard(before, after):
					self._uncertain("before", before["defkey"], "ambiguous")
					self._uncertain("after", after["defkey"], "ambiguous")
					self._refusal(before, after, "structural_locator", "ambiguous", "copy_or_swap", 1, 1)
				else:
					self._propose(before, after, "structural_locator")
			self._accept_graph()

	def _blob_count(self, side: str, row: sqlite3.Row) -> int:
		return self.spool.scalar(
			f"SELECT count(*) FROM f2_files_{side} WHERE blob_format = ? AND blob_digest = ? "
			"AND object_type = ? AND mode = ?", (row["blob_format"], row["blob_digest"], row["object_type"], row["mode"]),
		)

	def _modules(self) -> None:
		for target in self.spool.rows("SELECT defkey FROM f2_after WHERE synthetic_root = 1 AND eid IS NULL ORDER BY defkey"):
			after = self._entity("after", target[0])
			old_count, new_count = [self._blob_count(side, after) for side in ("before", "after")]
			if not old_count:
				continue
			self._uncertain("after", after["defkey"], "ambiguous" if max(old_count, new_count) > 1 else "unmatched")
			self.db.execute("UPDATE f2_before SET uncertain = 'ambiguous' WHERE synthetic_root = 1 "
							"AND blob_format = ? AND blob_digest = ? AND mode = ? AND object_type = ?",
							(after["blob_format"], after["blob_digest"], after["mode"], after["object_type"]))
			if old_count != 1 or new_count != 1 or self._gap(after["language"]):
				continue
			source = self.spool.scalar(
				"SELECT defkey FROM f2_before WHERE synthetic_root = 1 AND blob_format = ? AND blob_digest = ? "
				"AND mode = ? AND object_type = ? AND language = ?",
				(after["blob_format"], after["blob_digest"], after["mode"], after["object_type"], after["language"]),
			)
			if source is None:
				continue
			before = self._entity("before", source)
			if before["matched"] is None and self.spool.one(
				"SELECT 1 FROM f2_files_after WHERE path = ? AND status != 'removed'", (before["path"],),
			) is None:
				self._propose(before, after, "exact_blob")
		self._accept_graph()

	def _exact(self, part: str, container: int) -> None:
		marked_before: set[tuple[str, str, bytes, bytes, str]] = set()
		for after in self.spool.rows(
			"SELECT * FROM f2_after WHERE synthetic_root = 0 AND container = ? AND eid IS NULL ORDER BY defkey",
			(container,),
		):
			payload = after[part + "_payload"]
			if payload is None:
				continue
			old_count = self._count("before", after, part)
			if not old_count:
				continue
			new_count = self._count("after", after, part)
			reason = "ambiguous" if max(old_count, new_count) > 1 else "unmatched"
			self._uncertain("after", after["defkey"], reason)
			mark_key = (after["language"], after["kind"], after[part + "_digest"], payload, reason)
			if mark_key not in marked_before:
				marked_before.add(mark_key)
				self.db.execute(f"UPDATE f2_before SET uncertain = coalesce(uncertain, ?) WHERE language = ? AND kind = ? "
								f"AND synthetic_root = 0 AND container = ? AND {part}_digest = ? AND {part}_payload = ?",
								(reason, after["language"], after["kind"], container,
								 after[part + "_digest"], payload))
			if old_count != 1 or new_count != 1 or self._gap(after["language"]):
				continue
			with closing(self._equivalents("before", after, part)) as sources:
				source = next(sources)
			before = self._entity("before", source[0])
			count_field = "subtree_count" if container else "body_count"
			if (before["matched"] is not None
					or min(before[count_field] or 0, after[count_field] or 0) < matching.MIN_BODY_TOKENS):
				continue
			if self.spool.one("SELECT 1 FROM f2_after WHERE locator = ? LIMIT 1", (before["locator"],)) is not None:
				continue
			if before[part + "_payload"] != payload:
				raise BuildError("invalid_record", "Exact representation lookup did not preserve full equality")
			self._propose(before, after, "exact_" + part, old_count, new_count)
		self._accept_graph()

	def _limit(self) -> None:
		if not self.limited:
			self.limited = True
			self.store.put_coverage(self.generation, self.sequence, None, "matching", "candidate_limit", None)

	def _room(self, destination: str) -> bool:
		retained = self.spool.scalar("SELECT count(*) FROM f2_decisions WHERE destination = ? AND status != 'accepted'",
									 (destination,))
		if self.considered >= self.limits.max_pairs or retained >= self.limits.max_candidates:
			self._limit()
			return False
		return True

	def _refusal(self, before: sqlite3.Row, after: sqlite3.Row, method: str, status: str,
				 reason: str, old_count: int, new_count: int, ratio: tuple[int, int] | None = None,
				 *, counted: bool = False) -> bool:
		if not counted:
			if not self._room(after["defkey"]):
				return False
			self.considered += 1
		details = dict(self._evidence(before, after, method, old_count, new_count))
		if reason == "module_blob_changed":
			details.update(
				representation="subtree", before_digest=before["subtree_digest"], after_digest=after["subtree_digest"],
				before_payload=before["subtree_payload"], after_payload=after["subtree_payload"], module_blob_equal=0,
			)
		if ratio is not None:
			details.update(numerator=ratio[0], denominator=ratio[1], threshold=matching.SIMILARITY_THRESHOLD)
		cur = self.db.execute("INSERT OR IGNORE INTO f2_decisions VALUES (?, ?, ?, ?, ?, ?)",
							  (before["defkey"], after["defkey"], method, status, reason, _dump(tuple(sorted(details.items())))))
		unresolved = "kind_changed" if reason == "kind_changed" else "ambiguous" if status == "ambiguous" else "unmatched"
		self._uncertain("before", before["defkey"], unresolved)
		self._uncertain("after", after["defkey"], unresolved)
		return cur.rowcount > 0

	def _suggest(
		self,
		before: sqlite3.Row,
		after: sqlite3.Row,
		new_shingles_cache: list[frozenset[bytes] | None] | None = None,
		ambiguous_before: set[str] | None = None,
	) -> bool:
		if before["kind"] != after["kind"]:
			if (before["path"], before["name"], before["parent_locator"]) == (
				after["path"], after["name"], after["parent_locator"],
			):
				return self._refusal(before, after, "similarity", "ambiguous", "kind_changed",
									 self._count("before", before, "own"), self._count("after", after, "own"), counted=True)
			return False
		method = None
		old_count = new_count = 0
		if after["synthetic_root"]:
			if (before["blob_format"], before["blob_digest"], before["object_type"], before["mode"]) == (
				after["blob_format"], after["blob_digest"], after["object_type"], after["mode"],
			):
				method = "exact_blob"
				old_count, new_count = [self._blob_count(side, after) for side in ("before", "after")]
		else:
			parts = ("subtree", "own") if after["container"] or before["container"] else ("own", "body")
			for part in parts:
				if before[part + "_payload"] is not None and before[part + "_payload"] == after[part + "_payload"]:
					method = "exact_" + part
					old_count, new_count = [self._count(side, after, part) for side in ("before", "after")]
					break
		if method is not None:
			status, reason = "rejected", "locator_occupied"
			is_before_ambiguous = (
				before["uncertain"] == "ambiguous"
				or (ambiguous_before is not None and before["defkey"] in ambiguous_before)
			)
			if max(old_count, new_count) > 1 or before["matched"] is not None or is_before_ambiguous:
				status, reason = "ambiguous", "duplicate_or_retained_source"
			elif self._gap(after["language"]):
				reason = "incomplete_population"
			elif before["container"] != after["container"]:
				reason = "container_role_changed"
			elif after["container"] and method == "exact_own":
				reason = "subtree_mismatch"
			elif not after["synthetic_root"] and min(
				before["subtree_count" if after["container"] else "body_count"] or 0,
				after["subtree_count" if after["container"] else "body_count"] or 0,
			) < matching.MIN_BODY_TOKENS:
				reason = "stub"
			elif self.spool.one("SELECT 1 FROM f2_after WHERE locator = ? LIMIT 1", (before["locator"],)) is not None:
				status, reason = "ambiguous", "copy_or_swap"
			return self._refusal(before, after, method, status, reason, old_count, new_count, counted=True)
		if after["synthetic_root"]:
			if (before["matched"] is None and before["path"] != after["path"]
					and before["subtree_payload"] is not None
					and before["subtree_payload"] == after["subtree_payload"]
					and min(before["subtree_count"] or 0, after["subtree_count"] or 0) >= matching.MIN_BODY_TOKENS
					and self.spool.one("SELECT 1 FROM f2_files_after WHERE path = ? AND status != 'removed'",
									   (before["path"],)) is None
					and self.spool.one("SELECT 1 FROM f2_files_before WHERE path = ? AND status != 'removed'",
									   (after["path"],)) is None):
				return self._refusal(before, after, "similarity", "candidate", "module_blob_changed",
									 self._count("before", before, "subtree"), self._count("after", after, "subtree"),
									 (1, 1), counted=True)
			return False
		if new_shingles_cache is not None:
			if not new_shingles_cache:
				new_shingles_cache.append(self._shingles(after["version_id"], after["own_payload"]))
			new_shingles = new_shingles_cache[0]
		else:
			new_shingles = self._shingles(after["version_id"], after["own_payload"])
		if not new_shingles:
			return False
		old_count = before["own_count"]
		if old_count is None:
			return False
		max_old = old_count - matching.SHINGLE_WIDTH + 1
		if max_old <= 0 or 5 * max_old < 3 * len(new_shingles):
			return False
		old_shingles = self._shingles(before["version_id"], before["own_payload"])
		if not old_shingles:
			return False
		numerator = len(old_shingles & new_shingles)
		denominator = len(old_shingles | new_shingles)
		if denominator and 5 * numerator >= 3 * denominator:
			return self._refusal(before, after, "similarity", "candidate", "normalized_token_similarity",
								 self._count("before", before, "own"), self._count("after", after, "own"),
								 (numerator, denominator), counted=True)
		return False

	def _shingles(self, version_id: str, own_payload: bytes | None = None) -> frozenset[bytes] | None:
		if version_id in self._shingle_cache:
			self._shingle_cache.move_to_end(version_id)
			return self._shingle_cache[version_id]
		if own_payload is None:
			row = self.spool.one("SELECT own_payload FROM f2_repr WHERE id = ?", (version_id,))
			if row is not None:
				own_payload = row["own_payload"]
				if own_payload is None:
					self._shingle_cache[version_id] = None
					if len(self._shingle_cache) > 65536:
						self._shingle_cache.popitem(last=False)
					return None
		if own_payload is None:
			version = self.store.get_version(version_id)
			if version is None:
				raise BuildError("corrupt", "Candidate representation is unavailable")
			own_payload = None if version.own is None else canonical_encode("representation", (version.own,))
		if own_payload is None:
			value = None
		else:
			try:
				value = extract_representation_shingles(own_payload, matching.SHINGLE_WIDTH)
			except ValueError as error:
				raise BuildError("corrupt", f"Candidate representation is corrupt: {error}") from error
		self._shingle_cache[version_id] = value
		if len(self._shingle_cache) > 65536:
			self._shingle_cache.popitem(last=False)
		return value

	def _suggestions(self) -> None:
		max_pairs = self.limits.max_pairs
		max_candidates = self.limits.max_candidates
		targets = self.db.execute("SELECT * FROM f2_after WHERE eid IS NULL ORDER BY locator, defkey").fetchall()
		same_kind_cache: dict[tuple[str, str, int], list[sqlite3.Row]] = {}
		ambiguous_before: set[str] = set()
		for after in targets:
			if self.considered >= max_pairs and self.limited:
				break
			after_key = after["defkey"]
			existing_sources: set[str] = set()
			retained = 0
			for d_source, d_status in self.db.execute(
				"SELECT source, status FROM f2_decisions WHERE destination = ?", (after_key,),
			):
				existing_sources.add(d_source)
				if d_status != "accepted":
					retained += 1
			new_shingles_cache: list[frozenset[bytes] | None] = []
			group_key = (after["language"], after["kind"], after["synthetic_root"])
			same_kind = same_kind_cache.get(group_key)
			if same_kind is None:
				same_kind = self.db.execute(
					"SELECT * FROM f2_before WHERE language = ? AND kind = ? AND synthetic_root = ? "
					"ORDER BY locator, defkey",
					group_key,
				).fetchall()
				same_kind_cache[group_key] = same_kind
			diff_kind = self.db.execute(
				"SELECT * FROM f2_before WHERE path = ? AND name = ? AND language = ? "
				"AND synthetic_root = ? AND kind != ? ORDER BY locator, defkey",
				(after["path"], after["name"], after["language"], after["synthetic_root"], after["kind"]),
			).fetchall()
			sources = (
				same_kind
				if not diff_kind
				else sorted(same_kind + diff_kind, key=lambda r: (r["locator"], r["defkey"]))
			)
			for before in sources:
				src_key = before["defkey"]
				if src_key in existing_sources:
					continue
				if self.considered >= max_pairs or retained >= max_candidates:
					self._limit()
					break
				self.considered += 1
				if self._suggest(before, after, new_shingles_cache, ambiguous_before):
					existing_sources.add(src_key)
					retained += 1
					if self.spool.scalar("SELECT uncertain FROM f2_before WHERE defkey = ?", (src_key,)) == "ambiguous":
						ambiguous_before.add(src_key)
		self.db.execute(
			"UPDATE f2_decisions AS decision SET status = 'ambiguous', reason = 'competing_candidates' "
			"WHERE status = 'candidate' AND ((SELECT count(DISTINCT destination) FROM f2_decisions other "
			"WHERE other.source = decision.source AND other.status != 'accepted') > 1 "
			"OR (SELECT count(DISTINCT source) FROM f2_decisions other WHERE other.destination = decision.destination "
			"AND other.status != 'accepted') > 1)",
		)
		for side, endpoint in (("before", "source"), ("after", "destination")):
			self.db.execute(f"UPDATE f2_{side} SET uncertain = 'ambiguous' WHERE defkey IN "
							f"(SELECT {endpoint} FROM f2_decisions WHERE status = 'ambiguous') "
							"AND uncertain IS NOT 'kind_changed'")

	def _seed_reason(self, row: sqlite3.Row) -> str:
		if self.sequence == 0:
			if self.context.boundary != "root":
				return self.context.boundary
			return "parse_gap" if self._gap(row["language"]) else "root"
		if len(self.parents) > 1:
			return "side_parent_origin_unresolved"
		last_status = self.spool.scalar(
			"SELECT status FROM effective_file_state WHERE generation_id = ? AND path = ? AND status != 'removed' "
			"ORDER BY from_seq DESC LIMIT 1", (self.generation, row["path"]),
		)
		if last_status == "unknown" or self._gap(row["language"]):
			return "parse_gap"
		if row["uncertain"] is not None:
			return row["uncertain"]
		if self.limited or self.context.boundary != "root":
			return "unmatched"
		return "observed_addition_with_complete_predecessor"

	def _occurrence(self, row: sqlite3.Row, commit: GitOid) -> EntityOccurrence:
		occurrence = EntityOccurrence(commit, row["path"], GitOid(row["blob_format"], row["blob_digest"]),
									  row["object_type"], row["mode"], row["defkey"])
		self.store.put_occurrence(occurrence)
		return occurrence

	def _parse_transient(
		self, entry: GitTreeEntry,
	) -> tuple[ParseResult, dict[str, EntityVersion]] | None:
		"""Inspect a side-parent blob without mutating persistent parse/version tables."""
		if entry.object_type != "blob" or entry.mode not in (0o100644, 0o100755):
			return None
		parse_id = content_id("par1", (self.context.parse_fingerprint, entry.oid.fields(), entry.path))
		cached = self.store.get_parse(parse_id)
		if cached is not None:
			if not cached.complete:
				return None
			versions: dict[str, EntityVersion] = {}
			for definition in cached.definitions:
				if definition.version_id not in versions:
					version = self.store.get_version(definition.version_id)
					if version is None:
						return None
					versions[definition.version_id] = version
			return cached, versions
		info = self.repository.object_info(entry.oid)
		if info is None or info.object_type != "blob" or info.size > self.limits.parse_limits.max_blob_bytes:
			return None
		source = self.repository.read_object(entry.oid)
		if source is None or source.object_type != "blob" or len(source.data) != info.size:
			return None
		try:
			bundle = self._ensure_worker(0).parse(
				source.data, entry.path, entry.oid.object_format, self.limits.parse_limits,
			)
		except EvidenceWorkerError as error:
			if error.code == "resource_limit":
				self._replace_worker(0)
				return None
			raise
		if not bundle.result.complete:
			return None
		return bundle.result, {version.id: version for version in bundle.versions}

	def _match_side_parent_file(
		self,
		rows: list[sqlite3.Row],
		side_entry: GitTreeEntry,
	) -> dict[str, tuple[str, str]]:
		"""Deterministically match unmatched merge entities to a modified side-parent blob."""
		parsed = self._parse_transient(side_entry)
		if parsed is None:
			return {}
		side_result, versions = parsed
		side_locators: dict[str, bytes] = {}
		side_has_children = {d.parent_id for d in side_result.definitions if d.parent_id is not None}
		for definition in sorted(side_result.definitions, key=lambda item: len(item.discriminator)):
			parent_loc = None if definition.parent_id is None else side_locators.get(definition.parent_id)
			side_locators[definition.id] = canonical_encode("structural-locator", (
				side_result.path, side_result.language, definition.kind,
				definition.names[-1], parent_loc,
			))

		matched: dict[str, tuple[str, str]] = {}
		used_side: set[str] = set()

		# 1. Exact 1-to-1 structural locator match inside the same path.
		side_by_loc: dict[tuple[str, int, bytes], list[str]] = {}
		for definition in side_result.definitions:
			key = (definition.kind, int(definition.synthetic_root), side_locators[definition.id])
			side_by_loc.setdefault(key, []).append(definition.id)
		after_by_loc: dict[tuple[str, int, bytes], list[sqlite3.Row]] = {}
		for row in rows:
			key = (row["kind"], int(row["synthetic_root"]), row["locator"])
			after_by_loc.setdefault(key, []).append(row)
		for key, after_rows in after_by_loc.items():
			side_ids = side_by_loc.get(key)
			if len(after_rows) == 1 and side_ids is not None and len(side_ids) == 1:
				row = after_rows[0]
				side_id = side_ids[0]
				matched[row["defkey"]] = ("structural_locator", side_id)
				used_side.add(side_id)

		remaining_after = [row for row in rows if row["defkey"] not in matched]
		remaining_side = [d for d in side_result.definitions if d.id not in used_side]
		if not remaining_after or not remaining_side:
			return matched

		# 2. Exact 1-to-1 representation match (subtree -> own -> body) for renamed/edited conflict entities.
		side_repr: dict[str, tuple[str, int, bytes | None, bytes | None, bytes | None, int | None, int | None]] = {}
		for definition in remaining_side:
			version = versions[definition.version_id]
			own_p = matching.representation_payload(version.own)
			body_p = matching.representation_payload(version.body)
			sub_p = matching.representation_payload(version.subtree)
			side_repr[definition.id] = (
				version.language,
				int(definition.id in side_has_children),
				matching.representation_digest(sub_p),
				matching.representation_digest(own_p),
				matching.representation_digest(body_p),
				None if version.body is None else len(version.body),
				None if version.subtree is None else len(version.subtree),
			)
		for tier, after_col, side_idx, containers_ok, min_tokens, count_col, side_count_idx in (
			("exact_subtree", "subtree_digest", 2, True, matching.MIN_BODY_TOKENS, "subtree_count", 6),
			("exact_own", "own_digest", 3, False, 0, None, None),
			("exact_body", "body_digest", 4, False, matching.MIN_BODY_TOKENS, "body_count", 5),
		):
			side_buckets: dict[tuple, list[str]] = {}
			for definition in remaining_side:
				if definition.id in used_side:
					continue
				lang, has_ch, sub_d, own_d, body_d, body_c, sub_c = side_repr[definition.id]
				if not containers_ok and has_ch:
					continue
				digest = (sub_d, own_d, body_d)[side_idx - 2]
				if digest is None:
					continue
				if side_count_idx is not None:
					cnt = (body_c, sub_c)[side_count_idx - 5]
					if cnt is None or cnt < min_tokens:
						continue
				bucket_key = (lang, definition.kind, int(definition.synthetic_root), has_ch, digest)
				side_buckets.setdefault(bucket_key, []).append(definition.id)

			after_buckets: dict[tuple, list[sqlite3.Row]] = {}
			for row in remaining_after:
				if row["defkey"] in matched:
					continue
				if not containers_ok and row["container"]:
					continue
				digest = row[after_col]
				if digest is None:
					continue
				if count_col is not None and (row[count_col] is None or row[count_col] < min_tokens):
					continue
				bucket_key = (row["language"], row["kind"], int(row["synthetic_root"]), int(row["container"]), digest)
				after_buckets.setdefault(bucket_key, []).append(row)

			for bucket_key, after_rows in after_buckets.items():
				side_ids = side_buckets.get(bucket_key)
				if len(after_rows) == 1 and side_ids is not None and len(side_ids) == 1:
					row = after_rows[0]
					side_id = side_ids[0]
					matched[row["defkey"]] = (tier, side_id)
					used_side.add(side_id)

		return matched

	def _resolve_side_parents(
		self, unmatched: list[sqlite3.Row],
	) -> dict[str, tuple[int, GitOid, str, GitOid, str]]:
		"""Attribute unmatched merge entities to a single unambiguous direct side parent."""
		if self.sequence == 0 or len(self.parents) < 2 or not unmatched:
			return {}
		unmatched_by_path: dict[bytes, list[sqlite3.Row]] = {}
		for row in unmatched:
			unmatched_by_path.setdefault(row["path"], []).append(row)

		commit_tree = self._commit_tree(self.commit)
		attributions: dict[str, list[tuple[int, GitOid, str, GitOid, str]]] = {}
		for parent_index, side_parent in enumerate(self.parents[1:], start=1):
			try:
				side_commit = self.repository.commit(side_parent)
			except GitObjectError:
				# Any missing side parent prevents ruling out multi-parent ambiguity.
				return {}
			diff_by_path: dict[bytes, GitTreeChange] = {}
			try:
				with closing(self.repository.changes(
					side_parent, self.commit, page_size=self.limits.page_size,
					parent_tree=side_commit.tree, commit_tree=commit_tree,
				)) as pages:
					for page in pages:
						for change in page:
							if change.path in unmatched_by_path:
								diff_by_path[change.path] = change
			except GitObjectError:
				return {}

			for path, rows in unmatched_by_path.items():
				change = diff_by_path.get(path)
				if change is None:
					# Fast path: file blob/mode in merge commit is byte-identical to side_parent.
					for row in rows:
						blob = GitOid(row["blob_format"], row["blob_digest"])
						attributions.setdefault(row["defkey"], []).append(
							(parent_index, side_parent, "exact_blob", blob, row["defkey"]),
						)
				elif change.before is not None:
					matches = self._match_side_parent_file(rows, change.before)
					for defkey, (method, side_defkey) in matches.items():
						attributions.setdefault(defkey, []).append(
							(parent_index, side_parent, method, change.before.oid, side_defkey),
						)

		return {
			defkey: hits[0]
			for defkey, hits in attributions.items()
			if len(hits) == 1
		}

	def _seeds(self) -> None:
		unmatched = list(self.spool.rows("SELECT * FROM f2_after WHERE eid IS NULL ORDER BY depth, defkey"))
		if not unmatched:
			return
		side_origins = self._resolve_side_parents(unmatched)
		batch_items: list[tuple[EntityOccurrence, LineageSeed]] = []
		row_meta: list[tuple[str, str]] = []
		for row in unmatched:
			side_origin = side_origins.get(row["defkey"])
			if side_origin is not None:
				parent_index, side_parent, method, side_blob, side_defkey = side_origin
				reason = "merged_from_side_parent"
				digest: bytes | None = blake2b(
					canonical_encode("seed-evidence", (
						reason, parent_index, side_parent.fields(), method,
						side_blob.fields(), side_defkey,
					)),
					digest_size=32,
				).digest()
			else:
				reason = self._seed_reason(row)
				digest = None if reason in ("root", "observed_addition_with_complete_predecessor") else blake2b(
					canonical_encode("seed-evidence", (reason, int(self.limited), int(self._gap(row["language"])),
														row["uncertain"])), digest_size=32,
				).digest()
			occurrence = EntityOccurrence(
				self.commit, row["path"], GitOid(row["blob_format"], row["blob_digest"]),
				row["object_type"], row["mode"], row["defkey"],
			)
			occ_id = occurrence.id
			self._seed_occurrences[row["defkey"]] = occ_id
			seed = LineageSeed(self.context.id, self.commit, occ_id, reason, digest)
			batch_items.append((occurrence, seed))
			row_meta.append((row["defkey"], reason))
		seed_ids = self.store.put_seeds_batch(self.generation, self.commit, batch_items)
		self.db.executemany(
			"UPDATE f2_after SET eid = ?, seed_reason = ? WHERE defkey = ?",
			[(sid, reason, defkey) for sid, (defkey, reason) in zip(seed_ids, row_meta)],
		)

	def _states(self) -> None:
		for state in self.spool.rows(
			"SELECT old.state_id FROM f2_files_before old JOIN f2_files_after new ON new.path = old.path WHERE new.changed = 1",
		):
			self.store.close_file_state(self.generation, state[0], self.sequence)
		for row in self.spool.rows("SELECT * FROM f2_files_after WHERE changed = 1 ORDER BY path"):
			binding_set = None
			if row["status"] == "present":
				members = tuple(tuple(member) for member in self.spool.rows(
					"SELECT defkey, eid FROM f2_after WHERE path = ? ORDER BY defkey", (row["path"],),
				))
				binding_set = self.store.put_binding_set(row["parse_id"], members)
				del members
			blob = None if row["blob_format"] is None else GitOid(row["blob_format"], row["blob_digest"])
			state = self.store.put_file_state(self.generation, row["path"], self.sequence, None,
											  row["status"], blob, row["object_type"], row["mode"], row["parse_id"], binding_set)
			self.store.set_frontier(self.generation, row["path"], state)
			self.store.put_coverage(self.generation, self.sequence, row["path"], "extraction", row["reason"],
									0 if row["status"] != "unknown" else None)
			self.db.execute(
				"UPDATE f2_files_after SET binding_set_id = ?, state_id = ? WHERE path = ?",
				(binding_set, state, row["path"]),
			)

	def _definition(self, identifier: str) -> EntityDefinition:
		row = self.store._definition(identifier)
		return EntityDefinition(row["parse_id"], row["version_id"], SourceSpan(
			row["start_byte"], row["end_byte"], row["start_line"], row["end_line"],
		), row["kind"], _load(row["names_json"]), row["parent_id"],
			_load(row["discriminator_json"]), bool(row["synthetic_root"]))

	def _parent_identity(self, side: str, row: sqlite3.Row) -> str | None:
		if row["parent_id"] is None:
			return None
		identifier = self.spool.scalar(f"SELECT eid FROM f2_{side} WHERE defkey = ?", (row["parent_id"],))
		if identifier is None:
			raise BuildError("invalid_record", "Classification requires an established enclosing binding")
		return identifier

	def _event(self, eid: str, source: str | None, destination: str | None,
			   flags: tuple[str, ...], decision: str | None = None) -> None:
		if flags:
			event = ChangeEvent(self.context.id, eid, self.parent, self.commit, source, destination, flags, decision)
			self.store.put_event(event)
			self.store.attach_event(self.generation, self.sequence, event.id)

	def _links(self) -> None:
		for pair in self.spool.rows("SELECT * FROM f2_decisions ORDER BY source, destination, method"):
			if self.parent is None:
				raise BuildError("invalid_record", "Anchor cannot carry predecessor links")
			before = self._entity("before", pair["source"])
			after = self._entity("after", pair["destination"])
			source, destination = self._occurrence(before, self.parent), self._occurrence(after, self.commit)
			source_parent = self._parent_identity("before", before)
			destination_parent = self._parent_identity("after", after)
			details = dict(_load(pair["evidence"]))
			details["enclosing_location_changed"] = int(source_parent != destination_parent)
			if self.limited and pair["status"] != "accepted":
				details["candidate_coverage"] = (("count_known", 0), ("omitted", None))
			link = LineageLink(self.context.id, self.parent, self.commit, source.id, destination.id,
							   LinkStatus(pair["status"]), pair["method"], pair["reason"], tuple(sorted(details.items())))
			self.store.put_link(link)
			self.store.attach_link(self.generation, link.id)
			if link.status is LinkStatus.ACCEPTED:
				if before["version_id"] == after["version_id"]:
					same_flags: list[str] = []
					if before["name"] != after["name"]:
						same_flags.append("renamed")
					if before["path"] != after["path"] or source_parent != destination_parent:
						same_flags.append("moved")
					if before["mode"] != after["mode"]:
						same_flags.append("mode_changed")
					if (before["own_count"] is None or before["body_count"] is None
							or before["subtree_count"] is None
							or (not before["synthetic_root"] and before["sig_none"])):
						same_flags.append("representation_unknown")
					flags = tuple(sorted(same_flags))
				else:
					before_version = self.store.get_version(before["version_id"])
					after_version = self.store.get_version(after["version_id"])
					if before_version is None or after_version is None:
						raise BuildError("corrupt", "Accepted endpoint has no stored version")
					flags = matching.classify_transition(
						source, destination, self._definition(before["defkey"]), self._definition(after["defkey"]),
						before_version, after_version, source_parent_identity=source_parent,
						destination_parent_identity=destination_parent,
					)
				self._event(before["eid"], source.id, destination.id, flags, link.id)

	def _births_and_departures(self) -> None:
		births: list[ChangeEvent] = []
		for row in self.spool.rows("SELECT * FROM f2_after WHERE seed_reason IS NOT NULL ORDER BY defkey"):
			occ_id = self._seed_occurrences.get(row["defkey"])
			if occ_id is None:
				occ_id = self._occurrence(row, self.commit).id
			flags = ("added" if row["eid"].startswith("eid1_") else "observed",)
			births.append(ChangeEvent(self.context.id, row["eid"], self.parent, self.commit, None, occ_id, flags, None))
		departures: list[tuple[str, EntityOccurrence, str, str, ChangeEvent]] = []
		unmatched_before = list(self.spool.rows("SELECT * FROM f2_before WHERE matched IS NULL ORDER BY defkey"))
		if unmatched_before:
			if self.parent is None:
				raise BuildError("invalid_record", "Departure requires a first-parent edge")
			dep_eids = list({row["eid"] for row in unmatched_before})
			for start in range(0, len(dep_eids), 500):
				chunk = dep_eids[start:start + 500]
				ph = ",".join("?" * len(chunk))
				if self.db.execute(f"SELECT 1 FROM f2_after WHERE eid IN ({ph}) LIMIT 1", chunk).fetchone() is not None:
					raise BuildError("invalid_record", "An unmatched source still occupies the destination population")
		for row in unmatched_before:
			unknown = (self.limited or row["uncertain"] is not None or self._gap(row["language"])
					   or len(self.parents) > 1)
			status = "unknown" if unknown else "removed"
			reason = "identity_unresolved_or_coverage_gap" if unknown else "complete_structural_removal"
			occurrence = EntityOccurrence(
				self.parent, row["path"], GitOid(row["blob_format"], row["blob_digest"]),
				row["object_type"], row["mode"], row["defkey"],
			)
			occ_id = occurrence.id
			evt = ChangeEvent(
				self.context.id, row["eid"], self.parent, self.commit, occ_id, None,
				("lineage_gap" if unknown else "removed",), None,
			)
			departures.append((row["eid"], occurrence, status, reason, evt))
		if births or departures:
			self.store.put_births_and_departures_batch(
				self.generation, self.sequence, self.parent, self.commit, births, departures,
			)

	def _sync_frontier(self) -> None:
		"""Carry commit k's after-state into commit k+1's before-state in O(|changed|)."""
		self.db.execute("DELETE FROM f2_graph")
		self.db.execute("DELETE FROM f2_decisions")
		if not self._synced:
			self.db.execute("UPDATE f2_files_after SET changed = 0")
			self.db.execute("INSERT INTO f2_files_before SELECT * FROM f2_files_after")
			self.db.execute(
				"UPDATE f2_after SET changed = 0, matched = defkey, uncertain = NULL, seed_reason = NULL",
			)
			self.db.execute("INSERT INTO f2_before SELECT * FROM f2_after")
			self._dirty_paths.clear()
			self._synced = True
			return
		self.db.execute("UPDATE f2_before SET uncertain = NULL WHERE uncertain IS NOT NULL")
		self.db.execute("UPDATE f2_after SET uncertain = NULL WHERE uncertain IS NOT NULL")
		for path in self._dirty_paths:
			self.db.execute("DELETE FROM f2_files_before WHERE path = ?", (path,))
			self.db.execute("UPDATE f2_files_after SET changed = 0 WHERE path = ?", (path,))
			self.db.execute("INSERT INTO f2_files_before SELECT * FROM f2_files_after WHERE path = ?", (path,))
			self.db.execute("DELETE FROM f2_before WHERE path = ?", (path,))
			self.db.execute(
				"UPDATE f2_after SET changed = 0, matched = defkey, uncertain = NULL, seed_reason = NULL "
				"WHERE path = ?", (path,),
			)
			self.db.execute("INSERT INTO f2_before SELECT * FROM f2_after WHERE path = ?", (path,))
		self._dirty_paths.clear()

	def advance_batch(self, commits: list[tuple[int, GitOid]]) -> None:
		pairs: list[tuple[GitOid, GitOid]] = []
		for sequence, commit in commits:
			if sequence > 0:
				parents = self.store._parents(commit)
				if parents:
					pairs.append((self._commit_tree(parents[0]), self._commit_tree(commit)))
		if len(pairs) > 1:
			self._prefetched_changes = self.repository.batch_tree_changes(pairs)
		try:
			for sequence, commit in commits:
				self.advance(sequence, commit)
		finally:
			self._prefetched_changes.clear()

	def _advance_anchor(self) -> None:
		"""Fast path for seq=0: batch anchor writes and leave entity frontier lazy."""
		entries: list[tuple[bytes, GitOid, str, int, str | None, str, str, str | None]] = []
		gap_languages: set[str] = set()
		excluded = set(model.EXCLUDED_EXTRACTION)
		with closing(self.repository.iter_tree(self.commit, page_size=self.limits.page_size)) as pages:
			for page in pages:
				for entry in self._prefetch(page):
					result, reason = self._parse(entry, load_metadata=False)
					status = "present" if result is not None and result.complete else "unknown"
					parse_id = None if result is None else result.id
					language = None if result is None else result.language
					if status == "unknown" and reason not in excluded:
						spec = evidence._spec_for_path(entry.path)
						if spec is not None:
							gap_languages.add(spec.name)
					entries.append((entry.path, entry.oid, entry.object_type, entry.mode,
									parse_id, status, reason, language))
					del result
				self.spool.check()

		seed_specs: dict[str, tuple[str, bytes | None]] = {}

		def _seed_spec(language: str) -> tuple[str, bytes | None]:
			spec = seed_specs.get(language)
			if spec is not None:
				return spec
			has_gap = language in gap_languages
			if self.context.boundary != "root":
				s_reason = self.context.boundary
			else:
				s_reason = "parse_gap" if has_gap else "root"
			s_digest = None if s_reason == "root" else blake2b(
				canonical_encode("seed-evidence", (s_reason, 0, int(has_gap), None)),
				digest_size=32,
			).digest()
			spec = (s_reason, s_digest)
			seed_specs[language] = spec
			return spec

		batch_files: list[tuple[
			bytes, str, GitOid | None, str | None, int | None,
			str | None, str, int | None, tuple[str, bytes | None] | None,
		]] = []
		for path, oid, object_type, mode, parse_id, status, reason, language in entries:
			spec = _seed_spec(language) if status == "present" and language is not None else None
			batch_files.append((
				path, status, oid, object_type, mode, parse_id,
				reason, 0 if status != "unknown" else None, spec,
			))

		file_states = self.store.put_anchor_batch(self.generation, batch_files)
		file_rows = [
			(path, *oid.fields(), object_type, mode, parse_id,
			 file_states[path][0], file_states[path][1], status, reason, 0)
			for path, oid, object_type, mode, parse_id, status, reason, _lang in entries
		]
		if file_rows:
			self.db.executemany(
				"INSERT INTO f2_files_after VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", file_rows,
			)
			self.db.execute("INSERT INTO f2_files_before SELECT * FROM f2_files_after")
		self._synced = True
		self._frontier_lazy = True
		self.spool.check()

	def advance(self, sequence: int, commit: GitOid) -> None:
		self.sequence, self.commit = sequence, commit
		self.parents = self.store._parents(commit)
		self.parent = self.parents[0] if sequence else None
		self.considered, self.limited = 0, False
		self.gaps.clear()
		self._dirty_paths.clear()
		self._seed_occurrences.clear()
		self._count_cache.clear()
		self.db.execute("DELETE FROM f2_graph")
		self.db.execute("DELETE FROM f2_decisions")
		self.store.add_member(self.generation, sequence, commit)
		if sequence == 0 and not self._synced:
			self._advance_anchor()
			return
		self._inventory()
		if sequence:
			self._structural()
			unmatched_langs = [
				r[0] for r in self.db.execute(
					"SELECT DISTINCT language FROM f2_after WHERE eid IS NULL AND language IS NOT NULL",
				).fetchall()
			]
			if unmatched_langs or self.spool.one("SELECT 1 FROM f2_after WHERE eid IS NULL LIMIT 1") is not None:
				if unmatched_langs:
					self._hydrate_languages(unmatched_langs)
				self._modules()
				self._exact("subtree", 1)
				self._exact("own", 0)
				self._exact("body", 0)
				self._suggestions()
		self._seeds()
		self._states()
		self._links()
		self._births_and_departures()
		self._sync_frontier()
		self.spool.check()