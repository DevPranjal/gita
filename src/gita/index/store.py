"""Persistent evidence and transactional, immutable generation checkpoints."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator, TYPE_CHECKING
from uuid import uuid4

from .model import (
    CanonicalValue, ChangeEvent, EntityOccurrence, IdentityContext, LineageLink,
    LineageSeed, LinkStatus, _GENESIS_REASONS, _MATERIAL_FLAGS, _OBSERVED_REASONS,
    _digest, _named_pairs, _oids, _path, _require, _text, _tuple,
    EntityDefinition, EntityVersion, GitOid, IndexContractError, ParseResult,
    ParseStatus, SourceSpan, _identifier, canonical_encode, compress_payload, content_id,
    content_id_from_payload, decode_stored_fields, decompress_payload,
    encode_version_with_meta, extract_version_header, require_same_payload,
)
from .schema import COLUMNS as _GENERATION_COLUMNS, SCHEMA as _GENERATION_SCHEMA

if TYPE_CHECKING:
    from ..vcs.git import Repo


SCHEMA_VERSION = 4
_APPLICATION_ID = 0x47495441
_METADATA = {"schema_version": "4", "cache_format": "generation-cache-v4"}
_ENTITY_VERSION_ID_PROP = EntityVersion.id
_TX_CACHE_LIMIT = 524288
_PERFORMANCE_INDEXES = {
    "parse_result_metadata": "CREATE INDEX parse_result_metadata ON parse_result "
    "(id, path, blob_format, blob_digest, parse_fp, status, byte_length, language)",
    "lineage_link_source_status": "CREATE INDEX lineage_link_source_status ON lineage_link "
    "(source, status, context_id)",
    "lineage_link_destination_status": "CREATE INDEX lineage_link_destination_status ON lineage_link "
    "(destination, status, context_id)",
}
_COLUMNS = {
    "metadata": "key value",
    "version": "id canonical_payload parse_fp kind repr_meta",
    "parse_result": (
        "id parse_fp blob_format blob_digest path status byte_length language diagnostics_json"
    ),
    "definition": (
        "id parse_id version_id parent_id start_byte end_byte start_line end_line "
        "kind names_json discriminator_json synthetic_root ordinal terminal_name"
    ),
    **_GENERATION_COLUMNS,
}
_SCHEMA = (
    """CREATE TABLE metadata (
        key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL
    )""",
    """CREATE TABLE version (
        id TEXT PRIMARY KEY NOT NULL,
        canonical_payload BLOB NOT NULL CHECK(typeof(canonical_payload) = 'blob'),
        parse_fp BLOB NOT NULL CHECK(typeof(parse_fp) = 'blob' AND length(parse_fp) = 32),
        kind TEXT NOT NULL CHECK(typeof(kind) = 'text' AND length(kind) > 0),
        repr_meta BLOB NOT NULL CHECK(typeof(repr_meta) = 'blob' AND length(repr_meta) = 45)
    )""",
    """CREATE TABLE parse_result (
        id TEXT PRIMARY KEY NOT NULL,
        parse_fp BLOB NOT NULL CHECK(typeof(parse_fp) = 'blob' AND length(parse_fp) = 32),
        blob_format TEXT NOT NULL CHECK(blob_format IN ('sha1', 'sha256')),
        blob_digest BLOB NOT NULL CHECK(typeof(blob_digest) = 'blob' AND
            length(blob_digest) = CASE blob_format WHEN 'sha1' THEN 20 ELSE 32 END),
        path BLOB NOT NULL CHECK(typeof(path) = 'blob' AND length(path) > 0),
        status TEXT NOT NULL CHECK(status IN ('complete', 'unsupported_language',
            'unsupported_encoding', 'parse_error', 'oversized', 'definition_limit',
            'representation_limit')),
        byte_length INTEGER NOT NULL CHECK(typeof(byte_length) = 'integer' AND byte_length >= 0),
        language TEXT CHECK(language IS NULL OR typeof(language) = 'text'),
        diagnostics_json TEXT NOT NULL CHECK(typeof(diagnostics_json) = 'text')
    )""",
    """CREATE TABLE definition (
        id TEXT PRIMARY KEY NOT NULL,
        parse_id TEXT NOT NULL REFERENCES parse_result(id),
        version_id TEXT NOT NULL REFERENCES version(id),
        parent_id TEXT REFERENCES definition(id),
        start_byte INTEGER NOT NULL CHECK(typeof(start_byte) = 'integer' AND start_byte >= 0),
        end_byte INTEGER NOT NULL CHECK(typeof(end_byte) = 'integer' AND end_byte >= start_byte),
        start_line INTEGER NOT NULL CHECK(typeof(start_line) = 'integer' AND start_line >= 1),
        end_line INTEGER NOT NULL CHECK(typeof(end_line) = 'integer' AND end_line >= start_line),
        kind TEXT NOT NULL CHECK(typeof(kind) = 'text' AND length(kind) > 0),
        names_json TEXT NOT NULL CHECK(typeof(names_json) = 'text'),
        discriminator_json TEXT NOT NULL CHECK(typeof(discriminator_json) = 'text'),
        synthetic_root INTEGER NOT NULL CHECK(synthetic_root IN (0, 1)),
        ordinal INTEGER NOT NULL CHECK(typeof(ordinal) = 'integer' AND ordinal >= 0),
        terminal_name TEXT NOT NULL CHECK(typeof(terminal_name) = 'text' AND length(terminal_name) > 0),
        UNIQUE(parse_id, ordinal),
        CHECK(synthetic_root = 0 OR parent_id IS NULL),
        CHECK(start_byte != end_byte OR start_line = end_line)
    )""",
    "CREATE INDEX definition_version ON definition(version_id)",
    "CREATE INDEX definition_parent ON definition(parent_id)",
) + _GENERATION_SCHEMA + tuple(_PERFORMANCE_INDEXES.values())


@lru_cache(maxsize=1)
def _schema_manifest(version: int) -> dict[tuple[str, str], str | None]:
    connection = sqlite3.connect(":memory:")
    try:
        for statement in _SCHEMA:
            connection.execute(statement)
        return {(row[0], row[1]): row[2] for row in connection.execute(
            "SELECT type, name, sql FROM sqlite_master",
        )}
    finally:
        connection.close()


class IndexStoreError(RuntimeError):
    """A classified storage failure that never requests automatic replacement."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _storage_error(error: sqlite3.Error | OSError, path: Path | None) -> IndexStoreError:
    primary = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        code = "busy"
    elif primary in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        code = "corrupt"
    elif primary in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH):
        code = "permission_denied"
    elif isinstance(error, PermissionError):
        code = "permission_denied"
    else:
        code = "io_error"
    if primary == sqlite3.SQLITE_CANTOPEN and path is not None:
        try:
            path.stat()
        except FileNotFoundError:
            code = "not_built"
        except PermissionError:
            code = "permission_denied"
        except OSError:
            pass
    location = f" ({path})" if path is not None else ""
    return IndexStoreError(code, f"{error}{location}")


@contextmanager
def _storage_errors(path: Path | None = None) -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, OSError) as error:
        raise _storage_error(error, path) from error


@contextmanager
def _record_errors() -> Iterator[None]:
    with _storage_errors():
        try:
            yield
        except (ValueError, TypeError, KeyError, IndexError, RecursionError, OverflowError) as error:
            raise IndexStoreError("corrupt", f"Invalid stored evidence: {error}") from error


def _valid(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _pack(value: Any) -> Any:
    if type(value) is bytes:
        return ["bytes", base64.b64encode(value).decode("ascii")]
    if type(value) is tuple:
        if all(type(item) is str for item in value):
            return ["tuple", list(value)]
        return ["tuple", [_pack(item) for item in value]]
    if value is None or type(value) in (str, int):
        return value
    raise IndexContractError("invalid_record", "unsupported evidence JSON value")


def _unpack(value: Any, depth: int = 0) -> Any:
    _valid(depth <= 64, "evidence JSON exceeds maximum depth")
    if value is None or type(value) in (str, int):
        return value
    _valid(type(value) is list and len(value) == 2, "invalid evidence JSON tag")
    tag, payload = value
    if tag == "bytes":
        _valid(type(payload) is str, "invalid bytes JSON payload")
        return base64.b64decode(payload, validate=True)
    _valid(tag == "tuple" and type(payload) is list, "unknown evidence JSON tag")
    if depth < 64 and all(type(item) is str for item in payload):
        return tuple(payload)
    return tuple(_unpack(item, depth + 1) for item in payload)


def _dump(fields: tuple[Any, ...]) -> str:
    return json.dumps(_pack(fields), ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _load(document: str) -> tuple[Any, ...]:
    _valid(type(document) is str, "expected evidence JSON text")
    fields = _unpack(json.loads(document))
    _valid(type(fields) is tuple, "expected evidence fields tuple")
    return fields


def _check_stored_payload(
    stored: bytes, raw_payload: bytes, compressed: bytes | None = None,
) -> None:
    if stored == raw_payload or (compressed is not None and stored == compressed):
        return
    try:
        uncompressed = decompress_payload(stored)
    except ValueError as error:
        raise IndexStoreError("corrupt", f"Invalid stored evidence: {error}") from error
    require_same_payload(uncompressed, raw_payload)


def _timeout(value: int) -> None:
    if type(value) is not int or not 0 <= value <= 2000:
        raise IndexContractError("invalid_record", "busy_timeout_ms must be an integer from 0 to 2000")


def _sqlite_bounds(*values: int) -> None:
    if any(type(value) is not int or not 0 <= value < 1 << 63 for value in values):
        raise IndexContractError("invalid_record", "source bounds exceed SQLite signed integer capacity")


def _parent_first(result: ParseResult) -> list[tuple[int, str, EntityDefinition]]:
    children: dict[str, list[tuple[int, str, EntityDefinition]]] = {}
    ordered: list[tuple[int, str, EntityDefinition]] = []
    for ordinal, definition in enumerate(result.definitions):
        item = (ordinal, definition.id, definition)
        if definition.parent_id is None:
            ordered.append(item)
        else:
            children.setdefault(definition.parent_id, []).append(item)
    for _, definition_id, _ in ordered:
        ordered.extend(children.get(definition_id, ()))
    if len(ordered) != len(result.definitions):
        raise IndexContractError("invalid_record", "definition parents contain a cycle or missing parent")
    return ordered


class IndexStore:
    """Non-destructive SQLite lifecycle, evidence, and generation operations."""

    # Bounded process-local cache of validated read-only DDL fingerprints:
    # (abs_path, st_ino, st_mtime_ns, st_size, wal_mtime_ns, wal_size, schema_version)
    # -> has_parse_metadata_index. Every read-only open still checks application_id,
    # user_version, metadata, and gc_guard directly against SQLite.
    _VALIDATED_READ_SCHEMAS: dict[tuple[str, int, int, int, int, int, int], bool] = {}

    @classmethod
    def clear_schema_cache(cls) -> None:
        """Clear process-local read-only schema validation cache."""
        cls._VALIDATED_READ_SCHEMAS.clear()

    @staticmethod
    def _schema_cache_key(path: Path, st: os.stat_result) -> tuple[str, int, int, int, int, int, int]:
        wal_mtime = 0
        wal_size = 0
        try:
            wal_st = Path(f"{path}-wal").stat()
            if wal_st.st_size > 0:
                wal_mtime = wal_st.st_mtime_ns
                wal_size = wal_st.st_size
        except OSError:
            pass
        return (str(path), st.st_ino, st.st_mtime_ns, st.st_size, wal_mtime, wal_size, SCHEMA_VERSION)

    def __init__(
        self,
        path: Path,
        connection: sqlite3.Connection,
        *,
        read_only: bool,
        has_parse_metadata_index: bool | None = None,
    ) -> None:
        self.path = path
        self.connection = connection
        self.read_only = read_only
        self._writer_owned = False
        self._scope_active = False
        self._gc_authorized = False
        self._context_cache: dict[str, IdentityContext] = {}
        self._parents_cache: dict[tuple[str, bytes], tuple[GitOid, ...]] = {}
        self._commit_cache: dict[tuple[str, bytes], sqlite3.Row] = {}
        self._verified_versions: set[str] = set()
        self._member_cache: dict[tuple[str, int], sqlite3.Row] = {}
        self._staging_cache: dict[str, dict[str, Any]] = {}
        self._tx_events: dict[str, ChangeEvent] = {}
        self._recent_defs: dict[str, tuple[str, bytes, GitOid, bytes]] = {}
        self._recent_occs: dict[str, tuple[GitOid, str]] = {}
        self._verified_bindings: set[tuple[str, str, str]] = set()
        if has_parse_metadata_index is None:
            has_parse_metadata_index = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'parse_result_metadata'",
            ).fetchone() is not None
        self._parse_metadata_hint = (
            " INDEXED BY parse_result_metadata" if has_parse_metadata_index else ""
        )
        self.connection.set_authorizer(self._authorize)

    def _authorize(
        self, action: int, first: str | None, second: str | None,
        database: str | None, trigger: str | None,
    ) -> int:
        if first == "gc_guard":
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_OK if self._gc_authorized else sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TEMP_TABLE,
                          sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_VIEW):
                return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_ALTER_TABLE and second == "gc_guard":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    @staticmethod
    def locate(repo: Repo | Any) -> Path:
        """Resolve the common Git directory relative to this Repo's invocation."""
        common_dir = getattr(repo, "common_dir", None)
        if common_dir is not None:
            return (Path(common_dir) / "gita" / "index.sqlite").resolve()
        from ..vcs.git import GitError

        try:
            output = repo._run("rev-parse", "--path-format=absolute", "--git-common-dir")
        except GitError:
            output = repo._run("rev-parse", "--git-common-dir")
        if not output or output.startswith(b"--path-format=absolute\n"):
            output = repo._run("rev-parse", "--git-common-dir")
        raw_path = output.removesuffix(b"\n")
        if not raw_path or b"\0" in raw_path:
            raise IndexStoreError("io_error", "Git returned an invalid common directory")
        common = Path(os.fsdecode(raw_path))
        if not common.is_absolute():
            common = Path(repo.root).resolve() / common
        return (common / "gita" / "index.sqlite").resolve()

    @classmethod
    def create(cls, path: str | os.PathLike[str], *, busy_timeout_ms: int = 2000) -> IndexStore:
        """Reserve a new file exclusively; leave failed creations intact for diagnosis."""
        _timeout(busy_timeout_ms)
        path = Path(path).absolute()
        with _storage_errors(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(path, flags, 0o600)
            except FileExistsError as error:
                raise IndexStoreError("exists", f"Index already exists: {path}") from error
            os.close(descriptor)
            connection = sqlite3.connect(
                path.as_uri() + "?mode=rw", uri=True, isolation_level=None,
                timeout=busy_timeout_ms / 1000,
            )
            try:
                connection.row_factory = sqlite3.Row
                cls._configure(connection, busy_timeout_ms)
                if connection.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() != "wal":
                    raise IndexStoreError("io_error", "SQLite could not enable WAL")
                store = cls(path, connection, read_only=False)
                with store.transaction():
                    for statement in _SCHEMA:
                        connection.execute(statement)
                    connection.executemany("INSERT INTO metadata VALUES (?, ?)", _METADATA.items())
                    connection.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                store._parse_metadata_hint = " INDEXED BY parse_result_metadata"
                cls._validate_schema(connection)
                issues = store.check_integrity()
                if issues:
                    raise IndexStoreError("corrupt", "; ".join(issues))
                return store
            except BaseException:
                connection.close()
                raise

    @classmethod
    def open(
        cls, path: str | os.PathLike[str], *, read_only: bool = True, busy_timeout_ms: int = 2000,
    ) -> IndexStore:
        """Open an existing compatible file without DDL, migration, or journal changes."""
        _timeout(busy_timeout_ms)
        if type(read_only) is not bool:
            raise IndexContractError("invalid_record", "read_only must be bool")
        path = Path(path).absolute()
        with _storage_errors(path):
            try:
                file_stat = path.stat()
            except FileNotFoundError as error:
                raise IndexStoreError("not_built", f"Index has not been built: {path}") from error
            mode = "ro" if read_only else "rw"
            connection = sqlite3.connect(
                path.as_uri() + f"?mode={mode}", uri=True, isolation_level=None,
                timeout=busy_timeout_ms / 1000,
            )
            try:
                connection.row_factory = sqlite3.Row
                cache_key = cls._schema_cache_key(path, file_stat) if read_only else None
                cached_has_meta_idx = (
                    cls._VALIDATED_READ_SCHEMAS.get(cache_key) if cache_key is not None else None
                )
                if cached_has_meta_idx is not None:
                    cls._validate_schema_fast(connection)
                    has_meta_idx = cached_has_meta_idx
                else:
                    has_meta_idx = cls._validate_schema(connection)
                    if cache_key is not None:
                        if len(cls._VALIDATED_READ_SCHEMAS) >= 256:
                            cls._VALIDATED_READ_SCHEMAS.clear()
                        cls._VALIDATED_READ_SCHEMAS[cache_key] = has_meta_idx
                if not read_only:
                    journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
                    if journal.lower() != "wal":
                        raise IndexStoreError("schema_mismatch", "Writable indexes require existing WAL mode")
                cls._configure(connection, busy_timeout_ms)
                return cls(path, connection, read_only=read_only, has_parse_metadata_index=has_meta_idx)
            except BaseException:
                connection.close()
                raise

    @classmethod
    def is_legacy_schema(cls, path: Path | str) -> bool:
        """Return True iff *path* is a recognized older gita schema (never foreign or future DBs)."""
        location = Path(path)
        if not location.is_file():
            return False
        uri = f"{location.resolve().as_uri()}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        except sqlite3.Error:
            return False
        try:
            application = connection.execute("PRAGMA application_id").fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            return application == _APPLICATION_ID and 1 <= version < SCHEMA_VERSION
        except sqlite3.Error:
            return False
        finally:
            connection.close()

    @classmethod
    def open_for_build(cls, path: Path | str, *, rebuild: bool = False) -> IndexStore:
        """Open or create an index for building; when rebuild=True, replace recognized legacy schemas."""
        location = Path(path)
        if location.exists():
            try:
                return cls.open(location, read_only=False)
            except IndexStoreError as error:
                if not (rebuild and error.code == "schema_mismatch" and cls.is_legacy_schema(location)):
                    raise
                for suffix in ("", "-wal", "-shm"):
                    candidate = Path(f"{location}{suffix}")
                    if candidate.exists():
                        candidate.unlink()
                return cls.create(location)
        try:
            return cls.create(location)
        except IndexStoreError as error:
            if error.code != "exists":
                raise
            return cls.open(location, read_only=False)

    @staticmethod
    def _configure(connection: sqlite3.Connection, busy_timeout_ms: int) -> None:
        connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA main.cache_size = -65536")
        connection.execute("PRAGMA temp.cache_size = -65536")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise IndexStoreError("io_error", "SQLite foreign-key enforcement is unavailable")

    @staticmethod
    def _validate_schema_fast(connection: sqlite3.Connection) -> None:
        """Fast invariant check for previously DDL-validated read-only indexes."""
        application = connection.execute("PRAGMA application_id").fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if application != _APPLICATION_ID or version != SCHEMA_VERSION:
            raise IndexStoreError("schema_mismatch", "Unrecognized index application or schema version")
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        if any(metadata.get(key) != value for key, value in _METADATA.items()):
            raise IndexStoreError("schema_mismatch", "Index cache metadata is incompatible")
        if connection.execute("SELECT 1 FROM gc_guard LIMIT 1").fetchone() is not None:
            raise IndexStoreError("corrupt", "Index contains an unfinished collection guard")

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> bool:
        application = connection.execute("PRAGMA application_id").fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if application != _APPLICATION_ID or version != SCHEMA_VERSION:
            raise IndexStoreError("schema_mismatch", "Unrecognized index application or schema version")
        manifest = {(row[0], row[1]): row[2] for row in connection.execute(
            "SELECT type, name, sql FROM sqlite_master",
        )}
        expected = _schema_manifest(SCHEMA_VERSION)
        expected = {key: value for key, value in expected.items()
                if key[0] != "index" or key[1] not in _PERFORMANCE_INDEXES or key in manifest}
        if manifest != expected:
            raise IndexStoreError("schema_mismatch", "Index schema definitions are incompatible")
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'",
        )}
        if not tables.issuperset(_COLUMNS):
            raise IndexStoreError("schema_mismatch", "Index evidence tables are missing")
        for table, expected in _COLUMNS.items():
            columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
            if [row[1] for row in columns] != expected.split() or columns[0][5] != 1:
                raise IndexStoreError("schema_mismatch", f"Unexpected {table} columns or primary key")
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        if any(metadata.get(key) != value for key, value in _METADATA.items()):
            raise IndexStoreError("schema_mismatch", "Index cache metadata is incompatible")
        if connection.execute("SELECT 1 FROM gc_guard LIMIT 1").fetchone() is not None:
            raise IndexStoreError("corrupt", "Index contains an unfinished collection guard")
        foreign_keys = {(row[3], row[2], row[4]) for row in connection.execute(
            "PRAGMA foreign_key_list(definition)",
        )}
        required = {
            ("parse_id", "parse_result", "id"), ("version_id", "version", "id"),
            ("parent_id", "definition", "id"),
        }
        if not foreign_keys.issuperset(required):
            raise IndexStoreError("schema_mismatch", "Index definition foreign keys are missing")
        return ("index", "parse_result_metadata") in manifest

    def __enter__(self) -> IndexStore:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

    def _clear_tx_caches(self) -> None:
        self._context_cache.clear()
        self._parents_cache.clear()
        self._commit_cache.clear()
        self._verified_versions.clear()
        self._member_cache.clear()
        self._staging_cache.clear()
        self._tx_events.clear()
        self._recent_defs.clear()
        self._recent_occs.clear()
        self._verified_bindings.clear()

    def close(self) -> None:
        with _storage_errors(self.path):
            try:
                self.connection.close()
            finally:
                self._writer_owned = False
                self._scope_active = False
                self._clear_tx_caches()

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[IndexStore]:
        if write and self.read_only:
            raise IndexStoreError("read_only", "Index was opened read-only")
        with _storage_errors(self.path):
            if self._scope_active or self.connection.in_transaction:
                raise IndexStoreError("transaction_active", "Nested or externally owned transactions are not supported")
            self.connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._scope_active = True
            self._writer_owned = write
            try:
                if not write:
                    self.connection.execute("SELECT key FROM metadata LIMIT 1").fetchone()
                yield self
                self.connection.commit()
            except BaseException as error:
                try:
                    self.connection.rollback()
                except sqlite3.Error as rollback_error:
                    error.add_note(f"Rollback also failed: {rollback_error}")
                raise
            finally:
                self._writer_owned = False
                self._scope_active = False
                self._clear_tx_caches()

    def transaction(self) -> Any:
        """Own a BEGIN IMMEDIATE write transaction, rolling back even on cancellation."""
        return self._transaction(write=True)

    def snapshot(self) -> Any:
        """Own a stable read snapshot without acquiring a writer lock."""
        return self._transaction(write=False)

    def _require_writer(self) -> None:
        if self.read_only:
            raise IndexStoreError("read_only", "Index was opened read-only")
        if not self._writer_owned or not self.connection.in_transaction:
            raise IndexStoreError("transaction_required", "Writes require an IndexStore transaction")

    @contextmanager
    def _bundle(self) -> Iterator[None]:
        with _storage_errors(self.path):
            self.connection.execute("SAVEPOINT evidence_bundle")
            try:
                yield
                self.connection.execute("RELEASE SAVEPOINT evidence_bundle")
            except BaseException as error:
                self._clear_tx_caches()
                try:
                    self.connection.execute("ROLLBACK TO SAVEPOINT evidence_bundle")
                    self.connection.execute("RELEASE SAVEPOINT evidence_bundle")
                except sqlite3.Error as rollback_error:
                    error.add_note(f"Bundle rollback also failed: {rollback_error}")
                raise

    def _put_version_encoded(
        self, version: EntityVersion, identifier: str, payload: bytes, repr_meta: bytes,
    ) -> str:
        compressed = compress_payload(payload)
        with _storage_errors(self.path):
            row = self.connection.execute(
                "SELECT canonical_payload FROM version WHERE id = ?", (identifier,),
            ).fetchone()
            if row is not None:
                _check_stored_payload(row[0], payload, compressed)
                if identifier not in self._verified_versions:
                    self.get_version(identifier)
                    if self._scope_active:
                        self._verified_versions.add(identifier)
            else:
                self.connection.execute(
                    "INSERT INTO version VALUES (?, ?, ?, ?, ?)",
                    (identifier, compressed, version.parse_fingerprint, version.kind, repr_meta),
                )
                if self._scope_active:
                    self._verified_versions.add(identifier)
        return identifier

    def _put_versions_encoded(
        self, supplied: dict[str, tuple[EntityVersion, bytes, bytes]],
    ) -> None:
        if not supplied:
            return
        if len(supplied) == 1:
            identifier, (version, vpayload, vmeta) = next(iter(supplied.items()))
            self._put_version_encoded(version, identifier, vpayload, vmeta)
            return
        with _storage_errors(self.path):
            ids = list(supplied)
            existing: dict[str, bytes] = {}
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                for row in self.connection.execute(
                    f"SELECT id, canonical_payload FROM version WHERE id IN ({placeholders})", chunk,
                ):
                    existing[row[0]] = row[1]
            new_rows: list[tuple[str, bytes, bytes, str, bytes]] = []
            for identifier, (version, vpayload, vmeta) in supplied.items():
                stored = existing.get(identifier)
                if stored is not None:
                    _check_stored_payload(stored, vpayload)
                    if identifier not in self._verified_versions:
                        self.get_version(identifier)
                        if self._scope_active:
                            self._verified_versions.add(identifier)
                else:
                    new_rows.append((
                        identifier, compress_payload(vpayload),
                        version.parse_fingerprint, version.kind, vmeta,
                    ))
            if new_rows:
                self.connection.executemany(
                    "INSERT INTO version VALUES (?, ?, ?, ?, ?)", new_rows,
                )
                if self._scope_active:
                    self._verified_versions.update(row[0] for row in new_rows)

    def put_version(self, version: EntityVersion) -> str:
        self._require_writer()
        if type(version) is not EntityVersion:
            raise IndexContractError("invalid_record", "expected EntityVersion")
        version.__post_init__()
        payload, repr_meta = encode_version_with_meta(version)
        identifier = (
            content_id_from_payload("ver1", payload)
            if EntityVersion.id is _ENTITY_VERSION_ID_PROP
            else version.id
        )
        return self._put_version_encoded(version, identifier, payload, repr_meta)

    def get_version(self, identifier: str) -> EntityVersion | None:
        _identifier(identifier, ("ver1",))
        with _record_errors():
            row = self.connection.execute("SELECT * FROM version WHERE id = ?", (identifier,)).fetchone()
            if row is None:
                return None
            raw_payload, fields = decode_stored_fields(row["canonical_payload"], "ver1")
            version = EntityVersion(*fields)
            encoded, expected_meta = encode_version_with_meta(version)
            _valid(encoded == raw_payload and content_id_from_payload("ver1", encoded) == identifier,
                   "version identifier or canonical payload disagrees with decoded fields")
            _valid(
                version.parse_fingerprint == row["parse_fp"]
                and version.kind == row["kind"]
                and expected_meta == row["repr_meta"],
                "version columns disagree with payload",
            )
            return version

    def put_parse(self, result: ParseResult, versions: tuple[EntityVersion, ...]) -> str:
        self._require_writer()
        if type(result) is not ParseResult or type(versions) is not tuple:
            raise IndexContractError("invalid_record", "expected ParseResult and immutable versions tuple")
        result.__post_init__()
        _sqlite_bounds(result.byte_length)
        ordered = _parent_first(result)
        for definition in result.definitions:
            _sqlite_bounds(*definition.span.fields())
        parse_id = result.id
        if not versions and not result.definitions:
            with self._write_single():
                row = self.connection.execute(
                    "SELECT id FROM parse_result WHERE id = ?", (parse_id,),
                ).fetchone()
                if row is not None:
                    existing = self.get_parse(parse_id)
                    assert existing is not None
                    if existing.fields() != result.fields():
                        require_same_payload(
                            canonical_encode("par1", existing.fields()),
                            canonical_encode("par1", result.fields()),
                        )
                    return parse_id
                self.connection.execute(
                    "INSERT INTO parse_result VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (parse_id, result.parse_fingerprint,
                     result.blob.object_format, result.blob.digest, result.path,
                     result.status.value, result.byte_length, result.language,
                     _dump(result.diagnostics)),
                )
            return parse_id
        with self._bundle():
            fast_ver_id = EntityVersion.id is _ENTITY_VERSION_ID_PROP
            supplied: dict[str, tuple[EntityVersion, bytes, bytes]] = {}
            for version in versions:
                if type(version) is not EntityVersion:
                    raise IndexContractError("invalid_record", "expected EntityVersion")
                version.__post_init__()
                vpayload, vmeta = encode_version_with_meta(version)
                identifier = content_id_from_payload("ver1", vpayload) if fast_ver_id else version.id
                previous = supplied.get(identifier)
                if previous is not None:
                    require_same_payload(previous[1], vpayload)
                supplied[identifier] = (version, vpayload, vmeta)
            for definition in result.definitions:
                entry = supplied.get(definition.version_id)
                version = entry[0] if entry is not None else self.get_version(definition.version_id)
                if version is None:
                    raise IndexContractError("invalid_record", "definition version is missing")
                if (version.kind != definition.kind
                        or version.parse_fingerprint != result.parse_fingerprint
                        or version.language != result.language):
                    raise IndexContractError(
                        "invalid_record", "definition version kind, fingerprint or language disagrees",
                    )
            row = self.connection.execute(
                "SELECT id FROM parse_result WHERE id = ?", (parse_id,),
            ).fetchone()
            if row is not None:
                existing = self.get_parse(parse_id)
                assert existing is not None
                if existing.fields() != result.fields():
                    require_same_payload(
                        canonical_encode("par1", existing.fields()),
                        canonical_encode("par1", result.fields()),
                    )
                for identifier, (version, vpayload, _vmeta) in supplied.items():
                    previous = self.get_version(identifier)
                    if previous is not None:
                        require_same_payload(canonical_encode("ver1", previous.fields()), vpayload)
                return parse_id
            self._put_versions_encoded(supplied)
            self.connection.execute(
                "INSERT INTO parse_result VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (parse_id, result.parse_fingerprint,
                 result.blob.object_format, result.blob.digest, result.path,
                 result.status.value, result.byte_length, result.language,
                 _dump(result.diagnostics)),
            )
            self.connection.executemany(
                "INSERT INTO definition VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (definition_id, definition.parse_id, definition.version_id, definition.parent_id,
                     *definition.span.fields(), definition.kind, _dump(definition.names),
                     _dump(definition.discriminator), int(definition.synthetic_root), ordinal,
                     definition.names[-1])
                    for ordinal, definition_id, definition in ordered
                ),
            )
            if self._scope_active:
                if len(self._recent_defs) + len(ordered) > _TX_CACHE_LIMIT:
                    self._recent_defs.clear()
                meta = (result.status.value, result.path, result.blob, result.parse_fingerprint)
                for _, definition_id, _ in ordered:
                    self._recent_defs[definition_id] = meta
        return parse_id

    def get_parse(self, identifier: str) -> ParseResult | None:
        _identifier(identifier, ("par1",))
        with _record_errors():
            row = self.connection.execute("SELECT * FROM parse_result WHERE id = ?", (identifier,)).fetchone()
            if row is None:
                return None
            fast_version = "get_version" not in self.__dict__ and type(self).get_version is IndexStore.get_version
            definitions = []
            for ordinal, definition_row in enumerate(self.connection.execute(
                "SELECT * FROM definition WHERE parse_id = ? ORDER BY ordinal", (identifier,),
            )):
                _valid(definition_row["ordinal"] == ordinal, "definition ordinals are not contiguous")
                _valid(definition_row["synthetic_root"] in (0, 1), "invalid synthetic root flag")
                definition = EntityDefinition(
                    definition_row["parse_id"], definition_row["version_id"],
                    SourceSpan(*(definition_row[name] for name in (
                        "start_byte", "end_byte", "start_line", "end_line",
                    ))),
                    definition_row["kind"], _load(definition_row["names_json"]),
                    definition_row["parent_id"], _load(definition_row["discriminator_json"]),
                    bool(definition_row["synthetic_root"]),
                )
                _valid(
                    definition.id == definition_row["id"],
                    "definition identifier disagrees with columns",
                )
                _valid(
                    definition.names[-1] == definition_row["terminal_name"],
                    "definition terminal name disagrees with literal names",
                )
                if fast_version:
                    vrow = self.connection.execute(
                        "SELECT canonical_payload, parse_fp, kind FROM version WHERE id = ?",
                        (definition.version_id,),
                    ).fetchone()
                    _valid(vrow is not None, "definition references a missing version")
                    if vrow is not None:
                        vraw = decompress_payload(vrow["canonical_payload"])
                        _valid(content_id_from_payload("ver1", vraw) == definition.version_id,
                               "version identifier disagrees with payload")
                        v_parse_fp, v_language, v_kind = extract_version_header(vraw)
                        _valid(v_parse_fp == vrow["parse_fp"] and v_kind == vrow["kind"],
                               "version columns disagree with payload")
                        _valid(v_kind == definition.kind
                               and v_parse_fp == row["parse_fp"]
                               and v_language == row["language"],
                               "definition version kind, fingerprint or language disagrees")
                else:
                    version = self.get_version(definition.version_id)
                    _valid(version is not None, "definition references a missing version")
                    if version is not None:
                        _valid(version.kind == definition.kind
                               and version.parse_fingerprint == row["parse_fp"]
                               and version.language == row["language"],
                               "definition version kind, fingerprint or language disagrees")
                definitions.append(definition)
            diagnostics = _load(row["diagnostics_json"])
            result = ParseResult(
                row["parse_fp"], GitOid(row["blob_format"], row["blob_digest"]),
                row["path"], row["language"], ParseStatus(row["status"]),
                row["byte_length"], tuple(definitions), diagnostics,
            )
            _valid(result.id == identifier, "parse identifier disagrees with columns")
            return result

    @contextmanager
    def _write_bundle(self) -> Iterator[None]:
        self._require_writer()
        with self._bundle():
            try:
                yield
            except sqlite3.IntegrityError as error:
                raise IndexContractError("invalid_record", str(error)) from error

    @contextmanager
    def _write_single(self) -> Iterator[None]:
        """Guarded single-statement write inside an active transaction without SAVEPOINT overhead."""
        self._require_writer()
        with _storage_errors(self.path):
            try:
                yield
            except sqlite3.IntegrityError as error:
                raise IndexContractError("invalid_record", str(error)) from error

    def _required(self, table: str, identifier: str) -> sqlite3.Row:
        _text(identifier)
        row = self.connection.execute(f"SELECT * FROM {table} WHERE id = ?", (identifier,)).fetchone()
        _require(row is not None, f"missing {table}: {identifier}")
        assert row is not None
        return row

    def _commit(self, oid: GitOid) -> sqlite3.Row:
        _oids(oid)
        oid.__post_init__()
        key = oid.fields()
        if self._scope_active:
            cached = self._commit_cache.get(key)
            if cached is not None:
                return cached
        row = self.connection.execute(
            "SELECT * FROM commit_object WHERE object_format = ? AND digest = ?", key,
        ).fetchone()
        _require(row is not None, "commit must be stored before its references")
        assert row is not None
        if self._scope_active:
            if len(self._commit_cache) >= 4096:
                self._commit_cache.clear()
            self._commit_cache[key] = row
        return row

    def _parents(self, oid: GitOid) -> tuple[GitOid, ...]:
        key = oid.fields()
        if self._scope_active:
            cached = self._parents_cache.get(key)
            if cached is not None:
                return cached
        row = self._commit(oid)
        with _record_errors():
            parents = tuple(GitOid(*fields) for fields in _load(row["parents_json"]))
            _oids(oid, *parents)
            if self._scope_active:
                self._parents_cache[key] = parents
            return parents

    def _context(self, identifier: str) -> IdentityContext:
        if self._scope_active:
            cached = self._context_cache.get(identifier)
            if cached is not None:
                return cached
        row = self._required("context", identifier)
        with _record_errors():
            parse_row = self._required("interpretation", row["parse_id"])
            match_row = self._required("interpretation", row["match_id"])
            parents = tuple(GitOid(*parent) for parent in _load(row["parents_json"]))
            limits = _load(row["limits_json"])
            context = IdentityContext(
                GitOid(row["anchor_format"], row["anchor_digest"]),
                row["boundary"],
                parents,
                parse_row["fingerprint"],
                match_row["fingerprint"],
                limits,
            )
            _valid(context.id == identifier, "context identifier disagrees with columns")
            if self._scope_active:
                self._context_cache[identifier] = context
            return context

    @staticmethod
    def _page(offset: int, limit: int) -> None:
        _sqlite_bounds(offset, limit)
        _require(1 <= limit <= 1000, "page limit must be between 1 and 1000")

    @staticmethod
    def _row_oid(row: sqlite3.Row | dict[str, Any], prefix: str) -> GitOid | None:
        return (None if row[prefix + "_format"] is None
                else GitOid(row[prefix + "_format"], row[prefix + "_digest"]))

    def put_interpretation(
        self, category: str, fingerprint: bytes, manifest: tuple[tuple[str, CanonicalValue], ...],
    ) -> str:
        with self._write_bundle():
            _text(category)
            _require(category in ("parse", "match"), "unknown interpretation category")
            _digest(fingerprint)
            _named_pairs(manifest)
            identifier = category + "_" + fingerprint.hex()
            manifest_json = _dump(manifest)
            row = self.connection.execute(
                "SELECT category, fingerprint, manifest_json FROM interpretation WHERE id = ?",
                (identifier,),
            ).fetchone()
            if row is not None:
                if (row["category"], row["fingerprint"], row["manifest_json"]) != (
                    category, fingerprint, manifest_json,
                ):
                    require_same_payload(
                        canonical_encode("evd1", (row["category"], row["fingerprint"], _load(row["manifest_json"]))),
                        canonical_encode("evd1", (category, fingerprint, manifest)),
                    )
                return identifier
            self.connection.execute("INSERT INTO interpretation VALUES (?, ?, ?, ?)",
                                    (identifier, category, fingerprint, manifest_json))
            return identifier

    def put_commit(
        self, commit: GitOid, tree: GitOid, parents: tuple[GitOid, ...], message: bytes = b"",
    ) -> None:
        """Store caller-verified committed object metadata, not proof of Git object bytes."""
        with self._write_bundle():
            _tuple(parents)
            _oids(commit, tree, *parents)
            for oid in (commit, tree, *parents):
                oid.__post_init__()
            _require(type(message) is bytes, "commit message must be bytes")
            _require(commit not in parents, "commit cannot parent itself")
            parent_fields = tuple(parent.fields() for parent in parents)
            parents_json = _dump(parent_fields)
            row = self.connection.execute(
                "SELECT tree_format, tree_digest, parents_json, message "
                "FROM commit_object WHERE object_format = ? AND digest = ?",
                commit.fields(),
            ).fetchone()
            if row is not None:
                if (row["tree_format"], row["tree_digest"], row["parents_json"], row["message"]) != (
                    *tree.fields(), parents_json, message,
                ):
                    require_same_payload(
                        canonical_encode("evd1", (commit.fields(), (row["tree_format"], row["tree_digest"]),
                                                  _load(row["parents_json"]), row["message"])),
                        canonical_encode("evd1", (commit.fields(), tree.fields(), parent_fields, message)),
                    )
                return
            self.connection.execute("INSERT INTO commit_object VALUES (?, ?, ?, ?, ?, ?)",
                                    (*commit.fields(), *tree.fields(), parents_json, message))

    def put_context(self, context: IdentityContext) -> str:
        with self._write_bundle():
            _require(type(context) is IdentityContext, "expected IdentityContext")
            context.__post_init__()
            row = self.connection.execute(
                "SELECT id FROM context WHERE id = ?", (context.id,),
            ).fetchone()
            if row is not None:
                existing = self._context(context.id)
                if existing.fields() != context.fields():
                    require_same_payload(
                        canonical_encode("ctx1", existing.fields()),
                        canonical_encode("ctx1", context.fields()),
                    )
                return context.id
            _require(self._parents(context.anchor) == context.parents, "context anchor parents disagree")
            _require(context.boundary != "root" or not context.parents, "root context has parents")
            _require(context.boundary not in ("shallow", "missing_parent") or bool(context.parents),
                     "missing-parent context requires actual parent provenance")
            parse_id = "parse_" + context.parse_fingerprint.hex()
            match_id = "match_" + context.match_fingerprint.hex()
            self._required("interpretation", parse_id)
            self._required("interpretation", match_id)
            self.connection.execute(
                "INSERT INTO context VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (context.id, *context.anchor.fields(), context.boundary,
                 _dump(tuple(parent.fields() for parent in context.parents)),
                 parse_id, match_id, _dump(context.limits)),
            )
            return context.id

    def generation(self, identifier: str) -> dict[str, Any]:
        _text(identifier)
        with _storage_errors(self.path):
            row = self.connection.execute(
                "SELECT generation.*, scope.name AS scope FROM generation JOIN scope ON scope.id = scope_id "
                "WHERE generation.id = ?", (identifier,),
            ).fetchone()
            if row is None:
                raise IndexStoreError("generation_gone", f"Generation is unavailable: {identifier}")
            result = dict(row)
            result["tip"] = self._row_oid(row, "tip")
            return result

    def published_generation(self, scope: str) -> str | None:
        _text(scope)
        with _storage_errors(self.path):
            row = self.connection.execute(
                "SELECT published_generation_id FROM scope WHERE name = ?", (scope,),
            ).fetchone()
            return None if row is None else row[0]

    def _staging(self, identifier: str) -> dict[str, Any]:
        cached = self._staging_cache.get(identifier)
        if cached is not None:
            return cached
        generation = self.generation(identifier)
        _require(generation["state"] == "staging", "published generation is immutable")
        if self._scope_active:
            self._staging_cache[identifier] = generation
        return generation

    def begin_generation(
        self, scope: str, context: IdentityContext, tip: GitOid, *, predecessor: str | None = None,
    ) -> str:
        with self._write_bundle():
            _text(scope)
            _require(type(context) is IdentityContext, "expected IdentityContext")
            context.__post_init__()
            stored_context = self._context(context.id)
            require_same_payload(canonical_encode("ctx1", stored_context.fields()),
                                 canonical_encode("ctx1", context.fields()))
            _oids(tip, context.anchor)
            self._commit(tip)
            if predecessor is not None:
                previous = self.generation(predecessor)
                _require(previous["scope"] == scope and previous["context_id"] == context.id
                         and previous["state"] == "published"
                         and self.published_generation(scope) == predecessor,
                         "predecessor must be the current publication of the same scope and context")
            row = self.connection.execute("SELECT id FROM scope WHERE name = ?", (scope,)).fetchone()
            scope_id = row[0] if row is not None else "scp1_" + uuid4().hex
            if row is None:
                self.connection.execute("INSERT INTO scope VALUES (?, ?, NULL)", (scope_id, scope))
            identifier = "gen1_" + uuid4().hex
            self.connection.execute("INSERT INTO generation VALUES (?, ?, ?, ?, ?, ?, 'staging')",
                                    (identifier, scope_id, context.id, *tip.fields(), predecessor))
            self.connection.execute(
                "INSERT INTO generation_ancestor (generation_id, ancestor_id, depth) VALUES (?, ?, 0)",
                (identifier, identifier),
            )
            if predecessor is not None:
                self.connection.execute(
                    "INSERT INTO generation_ancestor (generation_id, ancestor_id, depth) "
                    "SELECT ?, ancestor_id, depth + 1 FROM generation_ancestor WHERE generation_id = ?",
                    (identifier, predecessor),
                )
            self.check_storage_limit()
            return identifier

    def _member(self, generation: str, sequence: int) -> sqlite3.Row:
        _sqlite_bounds(sequence)
        key = (generation, sequence)
        cached = self._member_cache.get(key)
        if cached is not None:
            return cached
        row = self.connection.execute(
            "SELECT * FROM effective_membership WHERE generation_id = ? AND sequence = ?", (generation, sequence),
        ).fetchone()
        _require(row is not None, "sequence is not a generation member")
        assert row is not None
        if self._scope_active:
            self._member_cache[key] = row
        return row

    def add_member(self, generation: str, sequence: int, commit: GitOid) -> None:
        with self._write_bundle():
            record = self._staging(generation)
            _sqlite_bounds(sequence)
            parents = self._parents(commit)
            duplicate = self.connection.execute(
                "SELECT 1 FROM effective_membership WHERE generation_id = ? "
                "AND commit_format = ? AND commit_digest = ? LIMIT 1",
                (generation, *commit.fields()),
            ).fetchone()
            _require(duplicate is None, "commit is already a generation member")
            last = self.connection.execute(
                "SELECT sequence, commit_format, commit_digest FROM effective_membership WHERE generation_id = ? "
                "ORDER BY sequence DESC LIMIT 1", (generation,),
            ).fetchone()
            if last is None:
                context = self._context(record["context_id"])
                _require(sequence == 0 and commit == context.anchor and parents == context.parents,
                         "first member must be the context anchor with actual parents")
            else:
                _require(sequence == last["sequence"] + 1 and bool(parents)
                         and parents[0] == self._row_oid(last, "commit"),
                         "members must be consecutive actual first-parent neighbors")
            parent = (None, None) if not parents else parents[0].fields()
            self.connection.execute("INSERT INTO membership VALUES (?, ?, ?, ?, ?, ?)",
                                    (generation, sequence, *commit.fields(), *parent))

    def members(self, generation: str, *, offset: int = 0, limit: int = 1000) -> tuple[GitOid, ...]:
        self._page(offset, limit)
        with _storage_errors(self.path):
            self.generation(generation)
            return tuple(GitOid(*row) for row in self.connection.execute(
                "SELECT commit_format, commit_digest FROM effective_membership WHERE generation_id = ? "
                "ORDER BY sequence LIMIT ? OFFSET ?", (generation, limit, offset),
            ))

    def _parse_metadata(self, identifier: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT id, path, blob_format, blob_digest, parse_fp, status, byte_length, language "
            f"FROM parse_result{self._parse_metadata_hint} WHERE id = ?", (identifier,),
        ).fetchone()
        _require(row is not None, "parse_result evidence is missing")
        assert row is not None
        return row

    def _definition(self, identifier: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT definition.*, parse_result.path, parse_result.blob_format, parse_result.blob_digest, "
            "parse_result.parse_fp, parse_result.status, parse_result.language FROM definition "
            f"JOIN parse_result{self._parse_metadata_hint} "
            "ON parse_result.id = definition.parse_id WHERE definition.id = ?", (identifier,),
        ).fetchone()
        _require(row is not None, "definition must belong to a stored parse")
        assert row is not None
        return row

    def put_occurrence(self, occurrence: EntityOccurrence) -> str:
        with self._write_single():
            _require(type(occurrence) is EntityOccurrence, "expected EntityOccurrence")
            occurrence.__post_init__()
            occ_id = occurrence.id
            row = self.connection.execute(
                "SELECT commit_format, commit_digest, path, blob_format, blob_digest, "
                "object_type, mode, definition_id FROM occurrence WHERE id = ?", (occ_id,),
            ).fetchone()
            if row is not None:
                expected = (*occurrence.commit.fields(), occurrence.path, *occurrence.blob.fields(),
                            occurrence.object_type, occurrence.mode, occurrence.definition_id)
                if tuple(row) != expected:
                    stored = EntityOccurrence(
                        GitOid(row["commit_format"], row["commit_digest"]), row["path"],
                        GitOid(row["blob_format"], row["blob_digest"]),
                        row["object_type"], row["mode"], row["definition_id"],
                    )
                    require_same_payload(
                        canonical_encode("occ1", stored.fields()),
                        canonical_encode("occ1", occurrence.fields()),
                    )
                if self._scope_active:
                    if len(self._recent_occs) >= _TX_CACHE_LIMIT:
                        self._recent_occs.clear()
                    self._recent_occs[occ_id] = (occurrence.commit, occurrence.definition_id)
                return occ_id
            self._commit(occurrence.commit)
            cached_def = self._recent_defs.get(occurrence.definition_id) if self._scope_active else None
            if cached_def is not None:
                def_status, def_path, def_blob, _ = cached_def
            else:
                definition = self._definition(occurrence.definition_id)
                def_status = definition["status"]
                def_path = definition["path"]
                def_blob = self._row_oid(definition, "blob")
                if self._scope_active and def_blob is not None:
                    if len(self._recent_defs) >= _TX_CACHE_LIMIT:
                        self._recent_defs.clear()
                    self._recent_defs[occurrence.definition_id] = (
                        def_status, def_path, def_blob, definition["parse_fp"],
                    )
            _require(def_status == "complete" and def_path == occurrence.path
                     and def_blob == occurrence.blob
                     and occurrence.object_type == "blob" and occurrence.mode in (0o100644, 0o100755),
                     "occurrence must identify its exact regular parsed blob entry")
            self.connection.execute("INSERT INTO occurrence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                    (occ_id, *occurrence.commit.fields(),
                                     occurrence.path, *occurrence.blob.fields(), occurrence.object_type,
                                     occurrence.mode, occurrence.definition_id))
            if self._scope_active:
                if len(self._recent_occs) >= _TX_CACHE_LIMIT:
                    self._recent_occs.clear()
                self._recent_occs[occ_id] = (occurrence.commit, occurrence.definition_id)
            return occ_id

    def put_lineage(self, seed: LineageSeed) -> str:
        with self._write_single():
            _require(type(seed) is LineageSeed, "expected LineageSeed")
            seed.__post_init__()
            seed_id = seed.id
            domain = "eid1" if seed_id.startswith("eid1_") else "oeid1"
            row = self.connection.execute(
                "SELECT context_id, commit_format, commit_digest, occurrence_id, reason, evidence_digest "
                "FROM lineage WHERE id = ?", (seed_id,),
            ).fetchone()
            if row is not None:
                expected = (seed.context_id, *seed.commit.fields(), seed.occurrence_id,
                            seed.reason, seed.evidence_digest)
                if tuple(row) != expected:
                    stored = LineageSeed(
                        row["context_id"], GitOid(row["commit_format"], row["commit_digest"]),
                        row["occurrence_id"], row["reason"], row["evidence_digest"],
                    )
                    require_same_payload(
                        canonical_encode(domain, stored.fields()),
                        canonical_encode(domain, seed.fields()),
                    )
                return seed_id
            context = self._context(seed.context_id)
            cached_occ = self._recent_occs.get(seed.occurrence_id) if self._scope_active else None
            if cached_occ is not None:
                occ_commit, def_id = cached_occ
            else:
                occurrence = self._required("occurrence", seed.occurrence_id)
                occ_commit = self._row_oid(occurrence, "commit")
                def_id = occurrence["definition_id"]
            cached_def = self._recent_defs.get(def_id) if self._scope_active else None
            if cached_def is not None:
                def_parse_fp = cached_def[3]
            else:
                definition = self._definition(def_id)
                def_parse_fp = definition["parse_fp"]
            _require(occ_commit == seed.commit
                     and def_parse_fp == context.parse_fingerprint,
                     "seed commit or parse interpretation disagrees with occurrence")
            if seed.reason == "root":
                _require(context.boundary == "root" and seed.commit == context.anchor,
                         "root seed requires a root context anchor")
            if domain == "eid1":
                _require(context.boundary == "root", "genesis seeds require a root context")
            if seed.reason in ("bounded", "shallow", "missing_parent"):
                _require(seed.reason == context.boundary and seed.commit == context.anchor,
                         "boundary seed must agree with context")
            self.connection.execute("INSERT INTO lineage VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    (seed_id, seed.context_id, *seed.commit.fields(),
                                     seed.occurrence_id, seed.reason, seed.evidence_digest))
            return seed_id

    def put_binding_set(self, parse_id: str, members: tuple[tuple[str, str], ...]) -> str:
        with self._write_bundle():
            _identifier(parse_id, ("par1",))
            _tuple(members)
            for pair in members:
                _tuple(pair)
                _require(len(pair) == 2, "binding members must be definition/EID pairs")
                _identifier(pair[0], ("def1",))
                _identifier(pair[1], ("eid1", "oeid1"))
            pairs = tuple(sorted(members))
            fields = (parse_id, pairs)
            payload = canonical_encode("bnd1", fields)
            identifier = content_id_from_payload("bnd1", payload)
            row = self.connection.execute(
                "SELECT parse_id FROM binding_set WHERE id = ?", (identifier,),
            ).fetchone()
            if row is not None:
                stored_pairs = tuple(
                    (b["definition_id"], b["eid"]) for b in self.connection.execute(
                        "SELECT definition_id, eid FROM binding WHERE binding_set_id = ? "
                        "ORDER BY definition_id, eid", (identifier,),
                    )
                )
                if row["parse_id"] != parse_id or stored_pairs != pairs:
                    require_same_payload(
                        canonical_encode("bnd1", (row["parse_id"], stored_pairs)), payload,
                    )
                return identifier
            result = self._parse_metadata(parse_id)
            _require(result["status"] == "complete", "bindings require a complete parse")
            def_ids = {pair[0] for pair in pairs}
            eid_list = [pair[1] for pair in pairs]
            _require(len(def_ids) == len(pairs)
                     and len(set(eid_list)) == len(pairs), "bindings must be one-to-one")
            stored_defs = {
                row[0] for row in self.connection.execute(
                    "SELECT id FROM definition WHERE parse_id = ?", (parse_id,),
                )
            }
            _require(len(stored_defs) == len(pairs), "binding set must cover every definition")
            _require(def_ids == stored_defs, "binding definition belongs to another parse")
            contexts: set[str] = set()
            seen_eids = 0
            for start in range(0, len(eid_list), 500):
                chunk = eid_list[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                for row in self.connection.execute(
                    f"SELECT id, context_id FROM lineage WHERE id IN ({placeholders})", chunk,
                ):
                    seen_eids += 1
                    contexts.add(row[1])
            _require(seen_eids == len(eid_list), "missing lineage for binding member")
            for ctx_id in contexts:
                context = self._context(ctx_id)
                _require(context.parse_fingerprint == result["parse_fp"], "binding parse interpretation disagrees")
            _require(len(contexts) <= 1, "binding set mixes identity contexts")
            self.connection.execute("INSERT INTO binding_set VALUES (?, ?)", (identifier, parse_id))
            self.connection.executemany("INSERT INTO binding VALUES (?, ?, ?)",
                                        ((identifier, definition_id, eid) for definition_id, eid in pairs))
            if self._scope_active and len(contexts) == 1:
                ctx_only = next(iter(contexts))
                if len(self._verified_bindings) >= _TX_CACHE_LIMIT:
                    self._verified_bindings.clear()
                self._verified_bindings.add((identifier, parse_id, ctx_only))
            return identifier

    def _validate_file_payload(
        self, context_id: str, path: bytes, status: str, blob: GitOid | None,
        object_type: str | None, mode: int | None, parse_id: str | None, binding_set: str | None,
    ) -> None:
        _path(path)
        _text(status)
        _require(status in ("present", "unknown", "removed"), "unknown file status")
        context = self._context(context_id)
        if blob is None:
            _require(object_type is None and mode is None and parse_id is None,
                     "missing blob cannot carry entry or parse metadata")
        else:
            _oids(blob, context.anchor)
            blob.__post_init__()
            _sqlite_bounds(mode)
            _require((object_type, mode) in (("blob", 0o100644), ("blob", 0o100755),
                     ("blob", 0o120000), ("commit", 0o160000), ("tree", 0o040000)), "invalid tree entry")
        if status == "removed":
            _require(blob is None and parse_id is None and binding_set is None, "removed entry must be empty")
        if status == "unknown":
            _require(binding_set is None, "unknown population cannot carry bindings")
        if parse_id is not None:
            result = self._parse_metadata(parse_id)
            _require(result["path"] == path and self._row_oid(result, "blob") == blob
                     and result["parse_fp"] == context.parse_fingerprint
                     and object_type == "blob" and mode in (0o100644, 0o100755),
                     "file parse path, blob, interpretation or entry type disagrees")
        if status == "present":
            _require(blob is not None and parse_id is not None and binding_set is not None,
                     "present file requires blob, complete parse and bindings")
            if not (self._scope_active and (binding_set, parse_id, context_id) in self._verified_bindings):
                result = self._parse_metadata(parse_id)
                bindings = self._required("binding_set", binding_set)
                _require(result["status"] == "complete" and bindings["parse_id"] == parse_id,
                         "present binding set must belong to its complete parse")
                mismatch = self.connection.execute(
                    "SELECT 1 FROM binding JOIN lineage ON lineage.id = binding.eid "
                    "JOIN definition ON definition.id = binding.definition_id "
                    "WHERE binding_set_id = ? AND (lineage.context_id != ? OR definition.parse_id != ?) LIMIT 1",
                    (binding_set, context_id, parse_id),
                ).fetchone()
                count = self.connection.execute(
                    "SELECT (SELECT count(*) FROM binding WHERE binding_set_id = ?) = "
                    "(SELECT count(*) FROM definition WHERE parse_id = ?)", (binding_set, parse_id),
                ).fetchone()[0]
                _require(mismatch is None and bool(count), "file bindings have wrong context or incomplete definitions")

    def put_file_state(
        self, generation: str, path: bytes, from_seq: int, to_seq: int | None, status: str,
        blob: GitOid | None, object_type: str | None, mode: int | None,
        parse_id: str | None, binding_set: str | None,
    ) -> int:
        with self._write_single():
            record = self._staging(generation)
            self._member(generation, from_seq)
            if to_seq is not None:
                self._member(generation, to_seq)
                _require(to_seq > from_seq, "file intervals must be nonempty and forward")
            self._validate_file_payload(record["context_id"], path, status, blob,
                                        object_type, mode, parse_id, binding_set)
            overlap = self.connection.execute(
                "SELECT 1 FROM file_state fs "
                "JOIN generation_ancestor ga ON ga.generation_id = ? AND ga.ancestor_id = fs.generation_id "
                "WHERE fs.path = ? AND (? IS NULL OR fs.from_seq < ?) "
                "AND ((fs.to_seq IS NOT NULL AND fs.to_seq > ?) "
                "OR (fs.to_seq IS NULL AND NOT EXISTS ("
                "SELECT 1 FROM file_state_close fc "
                "JOIN generation_ancestor ga2 ON ga2.generation_id = ? AND ga2.ancestor_id = fc.generation_id "
                "WHERE fc.file_state_id = fs.id AND fc.to_seq <= ?))) LIMIT 1",
                (generation, path, to_seq, to_seq, from_seq, generation, from_seq),
            ).fetchone()
            _require(overlap is None, "overlapping file intervals")
            cursor = self.connection.execute(
                "INSERT INTO file_state (generation_id, path, from_seq, to_seq, status, blob_format, blob_digest, "
                "object_type, mode, parse_id, binding_set_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (generation, path, from_seq, to_seq, status, *((None, None) if blob is None else blob.fields()),
                 object_type, mode, parse_id, binding_set),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def close_file_state(self, generation: str, state: int, to_seq: int) -> None:
        with self._write_bundle():
            self._staging(generation)
            _sqlite_bounds(state, to_seq)
            self._member(generation, to_seq)
            row = self.connection.execute(
                "SELECT id, owner_generation_id, from_seq, to_seq FROM effective_file_state "
                "WHERE generation_id = ? AND id = ?", (generation, state),
            ).fetchone()
            _require(row is not None and row["to_seq"] is None and row["from_seq"] < to_seq,
                     "only an owned or inherited open interval can be closed")
            assert row is not None
            if row["owner_generation_id"] == generation:
                self.connection.execute(
                    "DELETE FROM frontier WHERE generation_id = ? AND file_state_id = ?", (generation, state),
                )
                self.connection.execute("UPDATE file_state SET to_seq = ? WHERE id = ?", (to_seq, state))
            else:
                self.connection.execute(
                    "INSERT INTO file_state_close (generation_id, file_state_id, to_seq) VALUES (?, ?, ?)",
                    (generation, state, to_seq),
                )

    def set_frontier(self, generation: str, path: bytes, state: int) -> None:
        with self._write_single():
            self._staging(generation)
            _path(path)
            _sqlite_bounds(state)
            self.connection.execute(
                "INSERT INTO frontier VALUES (?, ?, ?) ON CONFLICT(generation_id, path) "
                "DO UPDATE SET file_state_id = excluded.file_state_id", (generation, path, state),
            )

    def file_states(
        self, generation: str, sequence: int, *, offset: int = 0, limit: int = 1000,
    ) -> tuple[dict[str, Any], ...]:
        self._page(offset, limit)
        with _storage_errors(self.path):
            self.generation(generation)
            self._member(generation, sequence)
            states = []
            for row in self.connection.execute(
                "SELECT id, generation_id, path, from_seq, to_seq, status, "
                "blob_format, blob_digest, object_type, mode, parse_id, binding_set_id "
                "FROM effective_file_state WHERE generation_id = ? AND from_seq <= ? "
                "AND (to_seq IS NULL OR to_seq > ?) ORDER BY path, from_seq LIMIT ? OFFSET ?",
                (generation, sequence, sequence, limit, offset),
            ):
                state = dict(row)
                state["blob"] = self._row_oid(row, "blob")
                state["binding_set"] = row["binding_set_id"]
                states.append(state)
            return tuple(states)

    def _edge(self, parent: GitOid, commit: GitOid) -> None:
        _oids(parent, commit)
        parents = self._parents(commit)
        self._commit(parent)
        _require(bool(parents) and parents[0] == parent, "edge is not the actual first-parent edge")

    def _endpoint(self, identifier: str, commit: GitOid, context: IdentityContext) -> sqlite3.Row:
        occurrence = self._required("occurrence", identifier)
        definition = self._definition(occurrence["definition_id"])
        _require(self._row_oid(occurrence, "commit") == commit
                 and definition["parse_fp"] == context.parse_fingerprint,
                 "endpoint commit or interpretation disagrees")
        return definition

    def _validate_link(self, link: LineageLink) -> None:
        context = self._context(link.context_id)
        self._edge(link.parent, link.commit)
        source = self._endpoint(link.source, link.parent, context)
        destination = self._endpoint(link.destination, link.commit, context)
        if link.status is LinkStatus.ACCEPTED:
            _require(source["kind"] == destination["kind"]
                     and source["synthetic_root"] == destination["synthetic_root"],
                     "accepted link cannot change definition kind or root role")
            _require(source["language"] == destination["language"],
                     "accepted link cannot change language")

    def put_link(self, link: LineageLink) -> str:
        with self._write_single():
            _require(type(link) is LineageLink, "expected LineageLink")
            link.__post_init__()
            link_id = link.id
            evidence_json = _dump(link.evidence)
            row = self.connection.execute(
                "SELECT context_id, parent_format, parent_digest, commit_format, commit_digest, "
                "source, destination, status, method, reason, evidence_json "
                "FROM lineage_link WHERE id = ?", (link_id,),
            ).fetchone()
            if row is not None:
                expected = (link.context_id, *link.parent.fields(), *link.commit.fields(),
                            link.source, link.destination, link.status.value, link.method,
                            link.reason, evidence_json)
                if tuple(row) != expected:
                    stored = LineageLink(
                        row["context_id"], GitOid(row["parent_format"], row["parent_digest"]),
                        GitOid(row["commit_format"], row["commit_digest"]),
                        row["source"], row["destination"], LinkStatus(row["status"]),
                        row["method"], row["reason"], _load(row["evidence_json"]),
                    )
                    require_same_payload(
                        canonical_encode("lnk1", stored.fields()),
                        canonical_encode("lnk1", link.fields()),
                    )
                return link_id
            self._validate_link(link)
            self.connection.execute(
                "INSERT INTO lineage_link VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (link_id, link.context_id, *link.parent.fields(),
                 *link.commit.fields(), link.source, link.destination, link.status.value,
                 link.method, link.reason, evidence_json),
            )
            return link_id

    def _link(self, identifier: str) -> LineageLink:
        row = self._required("lineage_link", identifier)
        with _record_errors():
            link = LineageLink(
                row["context_id"],
                GitOid(row["parent_format"], row["parent_digest"]),
                GitOid(row["commit_format"], row["commit_digest"]),
                row["source"], row["destination"], LinkStatus(row["status"]),
                row["method"], row["reason"], _load(row["evidence_json"]),
            )
            _valid(link.id == identifier, "link identifier disagrees with columns")
            return link

    def _bound_occurrence(self, generation: str, sequence: int, occurrence_id: str, eid: str | None = None) -> str:
        member = self._member(generation, sequence)
        occurrence = self._required("occurrence", occurrence_id)
        _require(self._row_oid(member, "commit") == self._row_oid(occurrence, "commit"),
                 "occurrence is not at the selected member")
        row = self.connection.execute(
            "SELECT binding.eid FROM file_state fs "
            "JOIN generation_ancestor ga ON ga.generation_id = ? AND ga.ancestor_id = fs.generation_id "
            "JOIN binding ON binding.binding_set_id = fs.binding_set_id "
            "WHERE fs.path = ? AND fs.from_seq <= ? "
            "AND fs.status = 'present' AND fs.blob_format = ? AND fs.blob_digest = ? "
            "AND fs.object_type = ? AND fs.mode = ? AND binding.definition_id = ? "
            "AND ((fs.to_seq IS NOT NULL AND fs.to_seq > ?) "
            "OR (fs.to_seq IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM file_state_close fc "
            "JOIN generation_ancestor ga2 ON ga2.generation_id = ? AND ga2.ancestor_id = fc.generation_id "
            "WHERE fc.file_state_id = fs.id AND fc.to_seq <= ?)))",
            (generation, occurrence["path"], sequence,
             occurrence["blob_format"], occurrence["blob_digest"], occurrence["object_type"],
             occurrence["mode"], occurrence["definition_id"], sequence, generation, sequence),
        ).fetchone()
        _require(row is not None and (eid is None or row[0] == eid),
                 "occurrence is not bound at the selected generation state")
        assert row is not None
        return row[0]

    def _bound_occurrences_batch(
        self, generation: str, sequence: int, endpoints: list[tuple[str, str]],
    ) -> None:
        member = self._member(generation, sequence)
        context = self._context(self.generation(generation)["context_id"])
        commit = self._row_oid(member, "commit")
        assert commit is not None
        expected = set(endpoints)
        items = sorted(expected)
        found: set[tuple[str, str]] = set()
        for start in range(0, len(items), 400):
            chunk = items[start:start + 400]
            values = ",".join("(?, ?)" for _ in chunk)
            for row in self.connection.execute(
                f"WITH wanted(id, eid) AS (VALUES {values}) "
                "SELECT wanted.id, wanted.eid FROM wanted "
                "CROSS JOIN occurrence o ON o.id = wanted.id "
                "CROSS JOIN file_state fs ON fs.path = o.path "
                "JOIN generation_ancestor ga ON ga.generation_id = ? AND ga.ancestor_id = fs.generation_id "
                "JOIN binding b ON b.binding_set_id = fs.binding_set_id "
                "AND b.definition_id = o.definition_id AND b.eid = wanted.eid "
                "JOIN parse_result p ON p.id = fs.parse_id "
                "WHERE o.commit_format = ? AND o.commit_digest = ? AND p.parse_fp = ? "
                "AND fs.from_seq <= ? AND fs.status = 'present' "
                "AND fs.blob_format = o.blob_format AND fs.blob_digest = o.blob_digest "
                "AND fs.object_type = o.object_type AND fs.mode = o.mode "
                "AND ((fs.to_seq IS NOT NULL AND fs.to_seq > ?) "
                "OR (fs.to_seq IS NULL AND NOT EXISTS ("
                "SELECT 1 FROM file_state_close fc "
                "JOIN generation_ancestor ga2 ON ga2.generation_id = ? AND ga2.ancestor_id = fc.generation_id "
                "WHERE fc.file_state_id = fs.id AND fc.to_seq <= ?)))",
                (*[value for pair in chunk for value in pair], generation, *commit.fields(),
                 context.parse_fingerprint, sequence, sequence, generation, sequence),
            ):
                found.add((row[0], row[1]))
        _require(found == expected, "occurrence is not bound at the selected generation state")

    def _link_sequence(self, generation: str, link: LineageLink) -> int:
        record = self.generation(generation)
        _require(record["context_id"] == link.context_id, "link belongs to another context")
        self._validate_link(link)
        member = self.connection.execute(
            "SELECT sequence FROM effective_membership WHERE generation_id = ? AND commit_format = ? AND commit_digest = ?",
            (generation, *link.commit.fields()),
        ).fetchone()
        _require(member is not None and member[0] > 0, "link edge is outside generation membership")
        assert member is not None
        sequence = member[0]
        previous = self._member(generation, sequence - 1)
        _require(self._row_oid(previous, "commit") == link.parent, "link parent is not the previous member")
        source_eid = self._bound_occurrence(generation, sequence - 1, link.source)
        destination_eid = self._bound_occurrence(generation, sequence, link.destination)
        _require(link.status is not LinkStatus.ACCEPTED or source_eid == destination_eid,
                 "accepted link endpoints must carry the same EID")
        return sequence

    def attach_link(self, generation: str, link_id: str) -> None:
        with self._write_bundle():
            self._staging(generation)
            link = self._link(link_id)
            self._link_sequence(generation, link)
            self.connection.execute("INSERT OR IGNORE INTO generation_link VALUES (?, ?)", (generation, link_id))

    def _validate_event(self, event: ChangeEvent) -> None:
        context = self._context(event.context_id)
        seed = self._required("lineage", event.eid)
        _require(seed["context_id"] == event.context_id, "event and lineage contexts disagree")
        parents = self._parents(event.commit)
        if event.parent is None:
            _require(event.source is None and event.commit == context.anchor
                     and (not parents or context.boundary != "root"),
                     "parentless event must observe the context anchor without a source")
        else:
            self._edge(event.parent, event.commit)
        matched = False
        for identifier, commit in ((event.source, event.parent), (event.destination, event.commit)):
            if identifier is None:
                continue
            _require(commit is not None, "source requires an actual parent")
            assert commit is not None
            definition = self._endpoint(identifier, commit, context)
            matched = matched or identifier == seed["occurrence_id"] or self.connection.execute(
                "SELECT 1 FROM binding WHERE definition_id = ? AND eid = ? LIMIT 1", (definition["id"], event.eid),
            ).fetchone() is not None
        _require(matched, "event endpoints do not belong to its lineage seed or bindings")
        if event.decision_id is not None:
            decision = self._link(event.decision_id)
            _require(decision.status is LinkStatus.ACCEPTED
                     and (decision.context_id, decision.parent, decision.commit, decision.source, decision.destination)
                     == (event.context_id, event.parent, event.commit, event.source, event.destination),
                     "event decision must be the matching accepted edge and endpoints")

    def put_event(self, event: ChangeEvent) -> str:
        with self._write_single():
            _require(type(event) is ChangeEvent, "expected ChangeEvent")
            event.__post_init__()
            event_id = event.id
            flags_json = _dump(tuple(sorted(event.flags)))
            parent_fields = (None, None) if event.parent is None else event.parent.fields()
            row = self.connection.execute(
                "SELECT context_id, eid, parent_format, parent_digest, commit_format, commit_digest, "
                "source, destination, flags_json, material, decision_id FROM event WHERE id = ?",
                (event_id,),
            ).fetchone()
            if row is not None:
                expected = (event.context_id, event.eid, *parent_fields, *event.commit.fields(),
                            event.source, event.destination, flags_json, int(event.material), event.decision_id)
                if tuple(row) != expected:
                    stored = ChangeEvent(
                        row["context_id"], row["eid"], self._row_oid(row, "parent"),
                        GitOid(row["commit_format"], row["commit_digest"]),
                        row["source"], row["destination"], _load(row["flags_json"]), row["decision_id"],
                    )
                    require_same_payload(
                        canonical_encode("evt1", stored.fields()),
                        canonical_encode("evt1", event.fields()),
                    )
                return event_id
            self._validate_event(event)
            self.connection.execute(
                "INSERT INTO event VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, event.context_id, event.eid, *parent_fields, *event.commit.fields(),
                 event.source, event.destination, flags_json, int(event.material), event.decision_id),
            )
            if self._scope_active:
                self._tx_events[event_id] = event
            return event_id

    def _event_from_row(self, identifier: str, row: sqlite3.Row) -> ChangeEvent:
        with _record_errors():
            event = ChangeEvent(
                row["context_id"], row["eid"], self._row_oid(row, "parent"),
                GitOid(row["commit_format"], row["commit_digest"]),
                row["source"], row["destination"], _load(row["flags_json"]), row["decision_id"],
            )
            _valid(event.id == identifier and int(event.material) == row["material"],
                   "event columns disagree with identifier or materiality")
            return event

    def _event(self, identifier: str) -> ChangeEvent:
        row = self._required("event", identifier)
        return self._event_from_row(identifier, row)

    def _event_sequence(
        self, generation: str, sequence: int, event: ChangeEvent, *,
        record: dict[str, Any] | None = None, skip_validate: bool = False,
    ) -> None:
        if record is None:
            record = self.generation(generation)
        member = self._member(generation, sequence)
        _require(record["context_id"] == event.context_id and self._row_oid(member, "commit") == event.commit,
                 "event context or commit disagrees with generation member")
        if not skip_validate:
            self._validate_event(event)
        if sequence > 0:
            _require(event.parent == self._row_oid(self._member(generation, sequence - 1), "commit"),
                     "event parent is not the previous member")
        if event.source is not None:
            _require(sequence > 0, "event source is outside generation membership")
            self._bound_occurrence(generation, sequence - 1, event.source, event.eid)
        if event.destination is not None:
            self._bound_occurrence(generation, sequence, event.destination, event.eid)

    def attach_event(self, generation: str, sequence: int, event_id: str) -> None:
        with self._write_single():
            record = self._staging(generation)
            cached = self._tx_events.get(event_id)
            if cached is not None:
                self._event_sequence(generation, sequence, cached, record=record, skip_validate=True)
            else:
                event = self._event(event_id)
                self._event_sequence(generation, sequence, event, record=record)
            self.connection.execute("INSERT OR IGNORE INTO generation_event VALUES (?, ?, ?)",
                                    (generation, sequence, event_id))

    def _validate_departure(
        self, generation: str, sequence: int, eid: str, occurrence_id: str, status: str, reason: str,
    ) -> None:
        _sqlite_bounds(sequence)
        _require(sequence > 0, "departure requires an in-scope parent")
        _text(status)
        _text(reason)
        _require(status in ("removed", "unknown"), "departure must be removed or unknown")
        record = self.generation(generation)
        seed = self._required("lineage", eid)
        _require(seed["context_id"] == record["context_id"], "departure belongs to another context")
        self._member(generation, sequence)
        self._bound_occurrence(generation, sequence - 1, occurrence_id, eid)
        present = self.connection.execute(
            "SELECT 1 FROM binding b "
            "CROSS JOIN file_state fs ON fs.binding_set_id = b.binding_set_id "
            "CROSS JOIN generation_ancestor ga ON ga.generation_id = ? AND ga.ancestor_id = fs.generation_id "
            "WHERE b.eid = ? AND ((fs.to_seq IS NOT NULL AND fs.to_seq > ?) "
            "OR (fs.to_seq IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM file_state_close fc "
            "JOIN generation_ancestor ga2 ON ga2.generation_id = ? AND ga2.ancestor_id = fc.generation_id "
            "WHERE fc.file_state_id = fs.id AND fc.to_seq <= ?))) LIMIT 1",
            (generation, eid, sequence, generation, sequence),
        ).fetchone()
        _require(present is None, "departure is terminal; EID is still present or returns later")

    def put_departure(
        self, generation: str, sequence: int, eid: str, occurrence_id: str, status: str, reason: str,
    ) -> None:
        with self._write_single():
            self._staging(generation)
            self._validate_departure(generation, sequence, eid, occurrence_id, status, reason)
            row = self.connection.execute(
                "SELECT sequence, occurrence_id, status, reason FROM effective_departure "
                "WHERE generation_id = ? AND eid = ?", (generation, eid),
            ).fetchone()
            if row is not None:
                _require(tuple(row) == (sequence, occurrence_id, status, reason), "lineage already departed")
                return
            self.connection.execute("INSERT INTO departure VALUES (?, ?, ?, ?, ?, ?)",
                                    (generation, sequence, eid, occurrence_id, status, reason))

    def put_coverage(
        self, generation: str, sequence: int, path: bytes | None, category: str, reason: str, omitted: int | None,
    ) -> None:
        with self._write_single():
            self._staging(generation)
            self._member(generation, sequence)
            if path is not None:
                _path(path)
            _text(category)
            _text(reason)
            if omitted is not None:
                _sqlite_bounds(omitted)
            row = self.connection.execute(
                "SELECT omitted FROM effective_coverage WHERE generation_id = ? AND sequence = ? AND path IS ? "
                "AND category = ? AND reason = ?", (generation, sequence, path, category, reason),
            ).fetchone()
            if row is not None:
                _require(row[0] == omitted, "coverage count disagrees with existing outcome")
                return
            self.connection.execute(
                "INSERT INTO coverage (generation_id, sequence, path, category, reason, omitted, count_known) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", (generation, sequence, path, category, reason, omitted, int(omitted is not None)),
            )

    def put_anchor_batch(
        self,
        generation: str,
        files: list[tuple[
            bytes, str, GitOid | None, str | None, int | None,
            str | None, str, int | None, tuple[str, bytes | None] | None,
        ]],
    ) -> dict[bytes, tuple[str | None, int]]:
        """Batch-write seq=0 occurrences, lineages, bindings, file states, frontier, coverage, and birth events."""
        with self._write_bundle():
            record = self._staging(generation)
            _require(record["predecessor"] is None, "anchor batch requires a root generation")
            member = self._member(generation, 0)
            commit = self._row_oid(member, "commit")
            assert commit is not None
            context = self._context(record["context_id"])
            _require(commit == context.anchor, "anchor batch commit must match context anchor")
            self._commit(commit)
            parents = self._parents(commit)
            _require(not parents or context.boundary != "root",
                     "parentless event must observe the context anchor without a source")
            _require(
                self.connection.execute(
                    "SELECT 1 FROM file_state WHERE generation_id = ? LIMIT 1", (generation,),
                ).fetchone() is None,
                "anchor batch requires empty file_state",
            )
            _require(
                self.connection.execute(
                    "SELECT 1 FROM coverage WHERE generation_id = ? AND sequence = 0 AND category = 'extraction' LIMIT 1",
                    (generation,),
                ).fetchone() is None,
                "anchor batch requires empty extraction coverage",
            )
            seen_paths: set[bytes] = set()
            parse_ids: list[str] = []
            present_parse_ids: list[str] = []
            validated_seeds: set[tuple[str, bytes | None]] = set()
            for path, status, blob, object_type, mode, parse_id, cov_reason, omitted, seed_spec in files:
                _path(path)
                _require(path not in seen_paths, "overlapping file intervals")
                seen_paths.add(path)
                _text(status)
                _require(status in ("present", "unknown", "removed"), "unknown file status")
                _text(cov_reason)
                if omitted is not None:
                    _sqlite_bounds(omitted)
                if blob is None:
                    _require(object_type is None and mode is None and parse_id is None,
                             "missing blob cannot carry entry or parse metadata")
                else:
                    _oids(blob, context.anchor)
                    blob.__post_init__()
                    _sqlite_bounds(mode)
                    _require((object_type, mode) in (("blob", 0o100644), ("blob", 0o100755),
                             ("blob", 0o120000), ("commit", 0o160000), ("tree", 0o040000)), "invalid tree entry")
                if status == "removed":
                    _require(blob is None and parse_id is None and seed_spec is None, "removed entry must be empty")
                elif status == "unknown":
                    _require(seed_spec is None, "unknown population cannot carry bindings")
                else:
                    _require(blob is not None and parse_id is not None and seed_spec is not None,
                             "present file requires blob, complete parse and seed spec")
                    assert seed_spec is not None
                    if seed_spec not in validated_seeds:
                        s_reason, s_digest = seed_spec
                        _text(s_reason)
                        if s_reason in _GENESIS_REASONS:
                            _require(s_digest is None, "genesis seeds cannot carry ignored evidence")
                            _require(context.boundary == "root", "genesis seeds require a root context")
                        else:
                            _require(s_reason in _OBSERVED_REASONS, "invalid observed seed reason")
                            _digest(s_digest)
                            if s_reason in ("bounded", "shallow", "missing_parent"):
                                _require(s_reason == context.boundary, "boundary seed must agree with context")
                        validated_seeds.add(seed_spec)
                    present_parse_ids.append(parse_id)
                if parse_id is not None:
                    _identifier(parse_id, ("par1",))
                    parse_ids.append(parse_id)

            parse_meta: dict[str, tuple[bytes, str, bytes, bytes, str]] = {}
            for start in range(0, len(parse_ids), 500):
                chunk = parse_ids[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                for row in self.connection.execute(
                    f"SELECT id, path, blob_format, blob_digest, parse_fp, status "
                    f"FROM parse_result{self._parse_metadata_hint} WHERE id IN ({placeholders})", chunk,
                ):
                    parse_meta[row[0]] = (row[1], row[2], row[3], row[4], row[5])

            defs_by_parse: dict[str, list[str]] = {}
            for start in range(0, len(present_parse_ids), 500):
                chunk = present_parse_ids[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                for row in self.connection.execute(
                    f"SELECT parse_id, id FROM definition WHERE parse_id IN ({placeholders})", chunk,
                ):
                    defs_by_parse.setdefault(row[0], []).append(row[1])

            commit_fields = commit.fields()
            commit_fmt, commit_dig = commit_fields
            ctx_id = context.id
            flags_cache = {
                "eid1": (("added",), _dump(("added",)), int("added" in _MATERIAL_FLAGS)),
                "oeid1": (("observed",), _dump(("observed",)), int("observed" in _MATERIAL_FLAGS)),
            }

            occ_map: dict[str, tuple[str, str, bytes, bytes, str, bytes, str, int, str]] = {}
            lin_map: dict[str, tuple[str, str, str, bytes, str, str, bytes | None]] = {}
            bs_map: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {}
            evt_map: dict[str, tuple[str, str, str, None, None, str, bytes, None, str, str, int, None]] = {}
            gen_event_rows: list[tuple[str, int, str]] = []
            fs_rows: list[tuple[Any, ...]] = []
            cov_rows: list[tuple[Any, ...]] = []
            path_binding_set: dict[bytes, str | None] = {}

            for path, status, blob, object_type, mode, parse_id, cov_reason, omitted, seed_spec in files:
                if parse_id is not None:
                    pm = parse_meta.get(parse_id)
                    _require(pm is not None, "missing parse_result for file_state")
                    assert pm is not None
                    assert blob is not None
                    _require(
                        pm[0] == path and pm[1] == blob.object_format and pm[2] == blob.digest
                        and pm[3] == context.parse_fingerprint
                        and object_type == "blob" and mode in (0o100644, 0o100755),
                        "file parse path, blob, interpretation or entry type disagrees",
                    )
                    if status == "present":
                        _require(pm[4] == "complete", "present binding set must belong to its complete parse")
                binding_set_id: str | None = None
                if status == "present":
                    assert blob is not None and parse_id is not None and seed_spec is not None and mode is not None
                    blob_fields = blob.fields()
                    blob_fmt, blob_dig = blob_fields
                    s_reason, s_digest = seed_spec
                    is_genesis = s_reason in _GENESIS_REASONS
                    seed_domain = "eid1" if is_genesis else "oeid1"
                    evt_flags, evt_flags_json, evt_material = flags_cache[seed_domain]
                    def_ids = defs_by_parse.get(parse_id, ())
                    members: list[tuple[str, str]] = []
                    for def_id in def_ids:
                        occ_id = content_id("occ1", (commit_fields, path, blob_fields, "blob", mode, def_id))
                        occ_map[occ_id] = (occ_id, commit_fmt, commit_dig, path, blob_fmt, blob_dig, "blob", mode, def_id)
                        seed_fields: tuple[CanonicalValue, ...] = (
                            (ctx_id, commit_fields, occ_id, s_reason)
                            if is_genesis
                            else (ctx_id, commit_fields, occ_id, s_reason, s_digest)
                        )
                        seed_id = content_id(seed_domain, seed_fields)
                        lin_map[seed_id] = (seed_id, ctx_id, commit_fmt, commit_dig, occ_id, s_reason, s_digest)
                        members.append((def_id, seed_id))
                        evt_id = content_id(
                            "evt1",
                            (ctx_id, seed_id, None, commit_fields, None, occ_id, evt_flags, None),
                        )
                        evt_map[evt_id] = (
                            evt_id, ctx_id, seed_id, None, None, commit_fmt, commit_dig,
                            None, occ_id, evt_flags_json, evt_material, None,
                        )
                        gen_event_rows.append((generation, 0, evt_id))
                    pairs = tuple(sorted(members))
                    binding_set_id = content_id("bnd1", (parse_id, pairs))
                    bs_map[binding_set_id] = (parse_id, pairs)
                path_binding_set[path] = binding_set_id
                blob_cols = (None, None) if blob is None else blob.fields()
                fs_rows.append((
                    generation, path, 0, None, status, blob_cols[0], blob_cols[1],
                    object_type, mode, parse_id, binding_set_id,
                ))
                cov_rows.append((
                    generation, 0, path, "extraction", cov_reason, omitted, int(omitted is not None),
                ))

            # Insert content-addressed occurrences (checking any existing rows for collision).
            if occ_map:
                occ_ids = list(occ_map)
                existing_occ: set[str] = set()
                for start in range(0, len(occ_ids), 500):
                    chunk = occ_ids[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        "SELECT id, commit_format, commit_digest, path, blob_format, blob_digest, "
                        f"object_type, mode, definition_id FROM occurrence WHERE id IN ({placeholders})", chunk,
                    ):
                        rid = row[0]
                        existing_occ.add(rid)
                        incoming = occ_map[rid]
                        if tuple(row) != incoming:
                            stored = EntityOccurrence(
                                GitOid(row[1], row[2]), row[3], GitOid(row[4], row[5]), row[6], row[7], row[8],
                            )
                            inc = EntityOccurrence(
                                commit, incoming[3], GitOid(incoming[4], incoming[5]),
                                incoming[6], incoming[7], incoming[8],
                            )
                            require_same_payload(
                                canonical_encode("occ1", stored.fields()),
                                canonical_encode("occ1", inc.fields()),
                            )
                new_occs = [v for k, v in occ_map.items() if k not in existing_occ]
                if new_occs:
                    self.connection.executemany(
                        "INSERT INTO occurrence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", new_occs,
                    )

            # Insert content-addressed lineages (checking any existing rows for collision).
            if lin_map:
                lin_ids = list(lin_map)
                existing_lin: set[str] = set()
                for start in range(0, len(lin_ids), 500):
                    chunk = lin_ids[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        "SELECT id, context_id, commit_format, commit_digest, occurrence_id, reason, "
                        f"evidence_digest FROM lineage WHERE id IN ({placeholders})", chunk,
                    ):
                        rid = row[0]
                        existing_lin.add(rid)
                        incoming = lin_map[rid]
                        if tuple(row) != incoming:
                            domain = "eid1" if rid.startswith("eid1_") else "oeid1"
                            stored = LineageSeed(
                                row[1], GitOid(row[2], row[3]), row[4], row[5], row[6],
                            )
                            inc = LineageSeed(
                                incoming[1], commit, incoming[4], incoming[5], incoming[6],
                            )
                            require_same_payload(
                                canonical_encode(domain, stored.fields()),
                                canonical_encode(domain, inc.fields()),
                            )
                new_lins = [v for k, v in lin_map.items() if k not in existing_lin]
                if new_lins:
                    self.connection.executemany(
                        "INSERT INTO lineage VALUES (?, ?, ?, ?, ?, ?, ?)", new_lins,
                    )

            # Insert content-addressed binding sets and bindings.
            if bs_map:
                bs_ids = list(bs_map)
                existing_bs: set[str] = set()
                for start in range(0, len(bs_ids), 500):
                    chunk = bs_ids[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        f"SELECT id, parse_id FROM binding_set WHERE id IN ({placeholders})", chunk,
                    ):
                        rid = row[0]
                        existing_bs.add(rid)
                        inc_parse_id, inc_pairs = bs_map[rid]
                        stored_pairs = tuple(
                            (b[0], b[1]) for b in self.connection.execute(
                                "SELECT definition_id, eid FROM binding WHERE binding_set_id = ? "
                                "ORDER BY definition_id, eid", (rid,),
                            )
                        )
                        if row[1] != inc_parse_id or stored_pairs != inc_pairs:
                            require_same_payload(
                                canonical_encode("bnd1", (row[1], stored_pairs)),
                                canonical_encode("bnd1", (inc_parse_id, inc_pairs)),
                            )
                new_bs = [(k, v[0]) for k, v in bs_map.items() if k not in existing_bs]
                if new_bs:
                    self.connection.executemany("INSERT INTO binding_set VALUES (?, ?)", new_bs)
                    new_bindings = [
                        (bs_id, def_id, eid)
                        for bs_id, (_, pairs) in bs_map.items()
                        if bs_id not in existing_bs
                        for def_id, eid in pairs
                    ]
                    if new_bindings:
                        self.connection.executemany("INSERT INTO binding VALUES (?, ?, ?)", new_bindings)

            # Insert file states, frontier, and extraction coverage.
            if fs_rows:
                self.connection.executemany(
                    "INSERT INTO file_state (generation_id, path, from_seq, to_seq, status, "
                    "blob_format, blob_digest, object_type, mode, parse_id, binding_set_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    fs_rows,
                )
            state_ids: dict[bytes, int] = {
                row[0]: row[1]
                for row in self.connection.execute(
                    "SELECT path, id FROM file_state WHERE generation_id = ? AND from_seq = 0",
                    (generation,),
                )
            }
            if state_ids:
                self.connection.executemany(
                    "INSERT INTO frontier VALUES (?, ?, ?) ON CONFLICT(generation_id, path) "
                    "DO UPDATE SET file_state_id = excluded.file_state_id",
                    [(generation, path, sid) for path, sid in state_ids.items()],
                )
            if cov_rows:
                self.connection.executemany(
                    "INSERT INTO coverage (generation_id, sequence, path, category, reason, omitted, count_known) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    cov_rows,
                )

            # Insert content-addressed birth/observed events and attach to generation.
            if evt_map:
                evt_ids = list(evt_map)
                existing_evt: set[str] = set()
                for start in range(0, len(evt_ids), 500):
                    chunk = evt_ids[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        "SELECT id, context_id, eid, parent_format, parent_digest, commit_format, commit_digest, "
                        "source, destination, flags_json, material, decision_id "
                        f"FROM event WHERE id IN ({placeholders})", chunk,
                    ):
                        rid = row[0]
                        existing_evt.add(rid)
                        incoming = evt_map[rid]
                        if tuple(row) != incoming:
                            stored = ChangeEvent(
                                row[1], row[2], self._row_oid(row, "parent"),
                                GitOid(row[5], row[6]), row[7], row[8], _load(row[9]), row[11],
                            )
                            inc = ChangeEvent(
                                incoming[1], incoming[2], None, commit,
                                None, incoming[8], _load(incoming[9]), None,
                            )
                            require_same_payload(
                                canonical_encode("evt1", stored.fields()),
                                canonical_encode("evt1", inc.fields()),
                            )
                new_evts = [v for k, v in evt_map.items() if k not in existing_evt]
                if new_evts:
                    self.connection.executemany(
                        "INSERT INTO event VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", new_evts,
                    )
            if gen_event_rows:
                self.connection.executemany(
                    "INSERT OR IGNORE INTO generation_event VALUES (?, ?, ?)", gen_event_rows,
                )
            return {path: (path_binding_set[path], state_ids[path]) for path in path_binding_set}

    def _upsert_occurrences_batch(
        self, occurrences: list[EntityOccurrence], parse_fingerprint: bytes,
    ) -> None:
        """Validate and batch-insert content-addressed EntityOccurrence rows."""
        if not occurrences:
            return
        occ_map: dict[str, tuple] = {}
        occ_objs: dict[str, EntityOccurrence] = {}
        def_ids: set[str] = set()
        commits: set[GitOid] = set()
        for occ in occurrences:
            _require(type(occ) is EntityOccurrence, "expected EntityOccurrence")
            occ.__post_init__()
            oid = occ.id
            if oid in occ_map:
                continue
            occ_map[oid] = (
                oid, *occ.commit.fields(), occ.path, *occ.blob.fields(),
                occ.object_type, occ.mode, occ.definition_id,
            )
            occ_objs[oid] = occ
            def_ids.add(occ.definition_id)
            commits.add(occ.commit)
        for commit in commits:
            self._commit(commit)
        # Validate every referenced definition and parse_result once in chunks.
        def_list = sorted(def_ids)
        def_parse: dict[str, str] = {}
        for start in range(0, len(def_list), 500):
            chunk = def_list[start:start + 500]
            ph = ",".join("?" * len(chunk))
            for row in self.connection.execute(
                f"SELECT id, parse_id FROM definition WHERE id IN ({ph})", chunk,
            ):
                def_parse[row[0]] = row[1]
        _require(len(def_parse) == len(def_list), "missing required definition")
        parse_ids = sorted(set(def_parse.values()))
        parse_info: dict[str, tuple] = {}
        for start in range(0, len(parse_ids), 500):
            chunk = parse_ids[start:start + 500]
            ph = ",".join("?" * len(chunk))
            for row in self.connection.execute(
                "SELECT id, path, blob_format, blob_digest, parse_fp, status "
                f"FROM parse_result WHERE id IN ({ph})", chunk,
            ):
                parse_info[row[0]] = tuple(row)[1:]
        for occ in occ_objs.values():
            p_path, p_fmt, p_dig, p_fp, p_status = parse_info[def_parse[occ.definition_id]]
            _require(p_path == occ.path and (p_fmt, p_dig) == occ.blob.fields()
                     and p_fp == parse_fingerprint and p_status == "complete"
                     and occ.object_type == "blob" and occ.mode in (0o100644, 0o100755),
                     "occurrence does not match definition parse evidence")
        occ_ids = list(occ_map)
        existing_occ: set[str] = set()
        for start in range(0, len(occ_ids), 500):
            chunk = occ_ids[start:start + 500]
            ph = ",".join("?" * len(chunk))
            for row in self.connection.execute(
                "SELECT id, commit_format, commit_digest, path, blob_format, blob_digest, "
                f"object_type, mode, definition_id FROM occurrence WHERE id IN ({ph})", chunk,
            ):
                rid = row[0]
                existing_occ.add(rid)
                incoming = occ_map[rid]
                if tuple(row) != incoming:
                    stored = EntityOccurrence(
                        GitOid(row[1], row[2]), row[3], GitOid(row[4], row[5]), row[6], row[7], row[8],
                    )
                    require_same_payload(
                        canonical_encode("occ1", stored.fields()),
                        canonical_encode("occ1", occ_objs[rid].fields()),
                    )
        new_occs = [v for k, v in occ_map.items() if k not in existing_occ]
        if new_occs:
            self.connection.executemany(
                "INSERT INTO occurrence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", new_occs,
            )

    def put_seeds_batch(
        self, generation: str, commit: GitOid, items: list[tuple[EntityOccurrence, LineageSeed]],
    ) -> list[str]:
        """Batch-write occurrences and lineage seeds for one commit."""
        if not items:
            return []
        with self._write_bundle():
            record = self._staging(generation)
            context_id = record["context_id"]
            context = self._context(context_id)
            self._upsert_occurrences_batch([occ for occ, _ in items], context.parse_fingerprint)
            lin_map: dict[str, tuple] = {}
            lin_objs: dict[str, LineageSeed] = {}
            result_ids: list[str] = []
            for occ, seed in items:
                _require(type(seed) is LineageSeed, "expected LineageSeed")
                seed.__post_init__()
                _require(seed.context_id == context_id, "lineage seed belongs to another context")
                _require(seed.commit == commit == occ.commit and seed.occurrence_id == occ.id,
                         "lineage seed commit or occurrence disagrees")
                if seed.reason == "root":
                    _require(commit == context.anchor and context.boundary == "root",
                             "root seed requires a root context anchor")
                if seed.id.startswith("eid1_"):
                    _require(context.boundary == "root", "genesis seeds require a root context")
                if seed.reason in ("bounded", "shallow", "missing_parent"):
                    _require(commit == context.anchor and context.boundary == seed.reason,
                             "boundary lineage requires matching context anchor")
                lid = seed.id
                result_ids.append(lid)
                if lid not in lin_map:
                    lin_map[lid] = (
                        lid, seed.context_id, *seed.commit.fields(),
                        seed.occurrence_id, seed.reason, seed.evidence_digest,
                    )
                    lin_objs[lid] = seed
            lin_ids = list(lin_map)
            existing_lin: set[str] = set()
            for start in range(0, len(lin_ids), 500):
                chunk = lin_ids[start:start + 500]
                ph = ",".join("?" * len(chunk))
                for row in self.connection.execute(
                    "SELECT id, context_id, commit_format, commit_digest, occurrence_id, reason, "
                    f"evidence_digest FROM lineage WHERE id IN ({ph})", chunk,
                ):
                    rid = row[0]
                    existing_lin.add(rid)
                    incoming = lin_map[rid]
                    if tuple(row) != incoming:
                        domain = "eid1" if rid.startswith("eid1_") else "oeid1"
                        stored = LineageSeed(row[1], GitOid(row[2], row[3]), row[4], row[5], row[6])
                        require_same_payload(
                            canonical_encode(domain, stored.fields()),
                            canonical_encode(domain, lin_objs[rid].fields()),
                        )
            new_lins = [v for k, v in lin_map.items() if k not in existing_lin]
            if new_lins:
                self.connection.executemany(
                    "INSERT INTO lineage VALUES (?, ?, ?, ?, ?, ?, ?)", new_lins,
                )
            return result_ids

    def put_births_and_departures_batch(
        self,
        generation: str,
        sequence: int,
        parent: GitOid | None,
        commit: GitOid,
        births: list[ChangeEvent],
        departures: list[tuple[str, EntityOccurrence, str, str, ChangeEvent]],
    ) -> None:
        """Batch-write birth events, departures, and departure events for one commit."""
        if not births and not departures:
            return
        with self._write_bundle():
            record = self._staging(generation)
            context_id = record["context_id"]
            context = self._context(context_id)
            member = self._member(generation, sequence)
            _require((member["commit_format"], member["commit_digest"]) == commit.fields(),
                     "event commit disagrees with generation member")
            if parent is None:
                parents = self._parents(commit)
                _require(sequence == 0 and commit == context.anchor
                         and (not parents or context.boundary != "root"),
                         "parentless event must observe the context anchor")
            else:
                _require(sequence > 0, "parented events require sequence > 0")
                self._edge(parent, commit)
                prev_member = self._member(generation, sequence - 1)
                _require((prev_member["commit_format"], prev_member["commit_digest"]) == parent.fields(),
                         "event parent disagrees with prior generation member")

            if departures:
                _require(sequence > 0 and parent is not None, "departure requires an in-scope parent")
                self._upsert_occurrences_batch(
                    [occ for _, occ, _, _, _ in departures], context.parse_fingerprint,
                )
                self._bound_occurrences_batch(
                    generation, sequence - 1, [(occ.id, eid) for eid, occ, _, _, _ in departures],
                )
                dep_eids = sorted({eid for eid, _, _, _, _ in departures})
                # Verify all departing EIDs belong to this context and are not active at sequence.
                found_ctx: dict[str, str] = {}
                for start in range(0, len(dep_eids), 500):
                    chunk = dep_eids[start:start + 500]
                    ph = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        f"SELECT id, context_id FROM lineage WHERE id IN ({ph})", chunk,
                    ):
                        found_ctx[row[0]] = row[1]
                    still_present = self.connection.execute(
                        "SELECT b.eid FROM binding b "
                        "CROSS JOIN file_state fs ON fs.binding_set_id = b.binding_set_id "
                        "CROSS JOIN generation_ancestor ga ON ga.generation_id = ? AND ga.ancestor_id = fs.generation_id "
                        f"WHERE b.eid IN ({ph}) AND ((fs.to_seq IS NOT NULL AND fs.to_seq > ?) "
                        "OR (fs.to_seq IS NULL AND NOT EXISTS ("
                        "SELECT 1 FROM file_state_close fc "
                        "JOIN generation_ancestor ga2 ON ga2.generation_id = ? AND ga2.ancestor_id = fc.generation_id "
                        "WHERE fc.file_state_id = fs.id AND fc.to_seq <= ?))) LIMIT 1",
                        (generation, *chunk, sequence, generation, sequence),
                    ).fetchone()
                    _require(still_present is None, "departing lineage is still bound at this commit")
                _require(len(found_ctx) == len(dep_eids), "missing required lineage")
                for eid, ctx in found_ctx.items():
                    _require(ctx == context_id, "departure belongs to another context")
                existing_deps: dict[str, tuple] = {}
                for start in range(0, len(dep_eids), 500):
                    chunk = dep_eids[start:start + 500]
                    ph = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        "SELECT eid, sequence, occurrence_id, status, reason FROM effective_departure "
                        f"WHERE generation_id = ? AND eid IN ({ph})",
                        (generation, *chunk),
                    ):
                        existing_deps[row[0]] = (row[1], row[2], row[3], row[4])
                new_dep_rows: list[tuple] = []
                for eid, occ, status, reason, evt in departures:
                    _text(status)
                    _text(reason)
                    _require(status in ("removed", "unknown"), "departure must be removed or unknown")
                    _require(evt.eid == eid and evt.source == occ.id
                             and evt.destination is None and evt.decision_id is None,
                             "departure event must match its lineage and source occurrence")
                    prev_dep = existing_deps.get(eid)
                    if prev_dep is not None:
                        _require(prev_dep == (sequence, occ.id, status, reason), "lineage already departed")
                    else:
                        existing_deps[eid] = (sequence, occ.id, status, reason)
                        new_dep_rows.append((generation, sequence, eid, occ.id, status, reason))
                if new_dep_rows:
                    self.connection.executemany(
                        "INSERT INTO departure VALUES (?, ?, ?, ?, ?, ?)", new_dep_rows,
                    )

            all_events: list[ChangeEvent] = list(births) + [evt for _, _, _, _, evt in departures]
            evt_map: dict[str, tuple] = {}
            evt_objs: dict[str, ChangeEvent] = {}
            gen_evt_rows: list[tuple[str, int, str]] = []
            parent_fields = (None, None) if parent is None else parent.fields()
            commit_fields = commit.fields()
            birth_checks: list[tuple[str, str]] = []
            for event in births:
                _require(event.source is None and event.destination is not None and event.decision_id is None,
                         "birth event requires only a destination occurrence")
            for event in all_events:
                _require(type(event) is ChangeEvent, "expected ChangeEvent")
                event.__post_init__()
                _require(event.context_id == context_id and event.commit == commit and event.parent == parent,
                         "event context or commit edge disagrees")
                if event.source is None and event.destination is not None:
                    birth_checks.append((event.eid, event.destination))
                eid_str = event.id
                if eid_str not in evt_map:
                    flags_json = _dump(tuple(sorted(event.flags)))
                    evt_map[eid_str] = (
                        eid_str, event.context_id, event.eid, *parent_fields, *commit_fields,
                        event.source, event.destination, flags_json, int(event.material), event.decision_id,
                    )
                    evt_objs[eid_str] = event
                gen_evt_rows.append((generation, sequence, eid_str))
            if birth_checks:
                b_eids = sorted({eid for eid, _ in birth_checks})
                seed_occs: dict[str, tuple[str, str]] = {}
                for start in range(0, len(b_eids), 500):
                    chunk = b_eids[start:start + 500]
                    ph = ",".join("?" * len(chunk))
                    for row in self.connection.execute(
                        f"SELECT id, context_id, occurrence_id FROM lineage WHERE id IN ({ph})", chunk,
                    ):
                        seed_occs[row[0]] = (row[1], row[2])
                for eid, dest in birth_checks:
                    info = seed_occs.get(eid)
                    _require(info is not None and info[0] == context_id and info[1] == dest,
                             "birth event destination must match lineage seed occurrence")
                self._bound_occurrences_batch(
                    generation, sequence, [(dest, eid) for eid, dest in birth_checks],
                )
            evt_ids = list(evt_map)
            existing_evt: set[str] = set()
            for start in range(0, len(evt_ids), 500):
                chunk = evt_ids[start:start + 500]
                ph = ",".join("?" * len(chunk))
                for row in self.connection.execute(
                    "SELECT id, context_id, eid, parent_format, parent_digest, commit_format, commit_digest, "
                    f"source, destination, flags_json, material, decision_id FROM event WHERE id IN ({ph})",
                    chunk,
                ):
                    rid = row[0]
                    existing_evt.add(rid)
                    incoming = evt_map[rid]
                    if tuple(row) != incoming:
                        stored = ChangeEvent(
                            row[1], row[2], self._row_oid(row, "parent"),
                            GitOid(row[5], row[6]), row[7], row[8], _load(row[9]), row[11],
                        )
                        require_same_payload(
                            canonical_encode("evt1", stored.fields()),
                            canonical_encode("evt1", evt_objs[rid].fields()),
                        )
            new_evts = [v for k, v in evt_map.items() if k not in existing_evt]
            if new_evts:
                self.connection.executemany(
                    "INSERT INTO event VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", new_evts,
                )
            if gen_evt_rows:
                self.connection.executemany(
                    "INSERT OR IGNORE INTO generation_event VALUES (?, ?, ?)", gen_evt_rows,
                )

    def publish_generation(self, generation: str, *, max_storage_bytes: int = 10 * 1024 ** 3) -> None:
        """Validate stored checkpoints, not Git inventory completeness or F4 source/policy proofs."""
        with self._write_bundle():
            self._staging_cache.pop(generation, None)
            record = self._staging(generation)
            self.check_storage_limit(max_storage_bytes)
            context = self._context(record["context_id"])
            _require(self._parents(context.anchor) == context.parents
                     and (context.boundary != "root" or not context.parents), "invalid anchor provenance")
            expected_sequence = 0
            previous_commit = None
            for member in self.connection.execute(
                "SELECT sequence, commit_format, commit_digest, parent_format, parent_digest "
                "FROM effective_membership WHERE generation_id = ? ORDER BY sequence", (generation,),
            ):
                commit = GitOid(member["commit_format"], member["commit_digest"])
                parents = self._parents(commit)
                _require(member["sequence"] == expected_sequence, "membership is not contiguous")
                _require(self._row_oid(member, "parent") == (parents[0] if parents else None),
                         "membership parent metadata disagrees with committed parents")
                if expected_sequence == 0:
                    _require(commit == context.anchor, "first member is not the context anchor")
                else:
                    _require(bool(parents) and parents[0] == previous_commit, "membership is not first-parent history")
                previous_commit = commit
                expected_sequence += 1
            _require(expected_sequence > 0 and previous_commit == record["tip"],
                     "generation membership must reach its pinned tip")

            eff_cte = (
                "WITH anc AS (SELECT ancestor_id FROM generation_ancestor WHERE generation_id = ?), "
                "closes AS (SELECT fc.file_state_id, fc.to_seq FROM file_state_close fc "
                "JOIN anc ON anc.ancestor_id = fc.generation_id), "
                "eff AS (SELECT fs.id, fs.generation_id AS owner_gen, fs.path, fs.from_seq, "
                "COALESCE(fs.to_seq, c.to_seq) AS to_seq, fs.status, fs.blob_format, fs.blob_digest, "
                "fs.object_type, fs.mode, fs.parse_id, fs.binding_set_id "
                "FROM file_state fs JOIN anc ON anc.ancestor_id = fs.generation_id "
                "LEFT JOIN closes c ON c.file_state_id = fs.id) "
            )
            bad_close = self.connection.execute(
                "WITH anc AS (SELECT ancestor_id FROM generation_ancestor WHERE generation_id = ?), "
                "closes AS (SELECT fc.file_state_id, fc.to_seq FROM file_state_close fc "
                "JOIN anc ON anc.ancestor_id = fc.generation_id) "
                "SELECT 1 FROM closes GROUP BY file_state_id HAVING count(*) > 1 "
                "UNION ALL SELECT 1 FROM closes c JOIN file_state fs ON fs.id = c.file_state_id "
                "WHERE fs.to_seq IS NOT NULL OR c.to_seq <= fs.from_seq OR c.to_seq >= ? LIMIT 1",
                (generation, expected_sequence),
            ).fetchone()
            _require(bad_close is None, "invalid file state close interval")

            if record["predecessor"] is not None:
                path_eff_cte = (
                    "WITH anc AS (SELECT ancestor_id FROM generation_ancestor WHERE generation_id = ?), "
                    "delta_paths AS ("
                    "SELECT path FROM file_state WHERE generation_id = ? "
                    "UNION SELECT fs.path FROM file_state_close fc "
                    "JOIN file_state fs ON fs.id = fc.file_state_id WHERE fc.generation_id = ? "
                    "UNION SELECT path FROM frontier WHERE generation_id = ?), "
                    "closes AS (SELECT fc.file_state_id, fc.to_seq FROM file_state_close fc "
                    "JOIN anc ON anc.ancestor_id = fc.generation_id), "
                    "eff AS (SELECT fs.id, fs.generation_id AS owner_gen, fs.path, fs.from_seq, "
                    "COALESCE(fs.to_seq, c.to_seq) AS to_seq, fs.status, fs.blob_format, fs.blob_digest, "
                    "fs.object_type, fs.mode, fs.parse_id, fs.binding_set_id "
                    "FROM delta_paths dp JOIN file_state fs ON fs.path = dp.path "
                    "JOIN anc ON anc.ancestor_id = fs.generation_id "
                    "LEFT JOIN closes c ON c.file_state_id = fs.id) "
                )
                path_params: tuple[Any, ...] = (generation, generation, generation, generation)
                invalid_interval = self.connection.execute(
                    path_eff_cte + "SELECT 1 FROM (SELECT to_seq, lead(from_seq) OVER (PARTITION BY path ORDER BY from_seq) "
                    "AS next_seq FROM eff) WHERE to_seq IS NOT next_seq LIMIT 1", path_params,
                ).fetchone()
                _require(invalid_interval is None, "file intervals have gaps, overlap, or a closed final state")

                missing_frontier = self.connection.execute(
                    path_eff_cte + "SELECT 1 FROM eff LEFT JOIN frontier f "
                    "ON f.generation_id = eff.owner_gen AND f.path = eff.path AND f.file_state_id = eff.id "
                    "WHERE eff.to_seq IS NULL AND f.file_state_id IS NULL LIMIT 1", path_params,
                ).fetchone()
                invalid_frontier = self.connection.execute(
                    path_eff_cte + "SELECT 1 FROM delta_paths dp "
                    "JOIN frontier f ON f.path = dp.path JOIN anc ON anc.ancestor_id = f.generation_id "
                    "LEFT JOIN closes c ON c.file_state_id = f.file_state_id "
                    "LEFT JOIN eff ON eff.id = f.file_state_id "
                    "WHERE c.file_state_id IS NULL AND (eff.id IS NULL OR eff.owner_gen != f.generation_id "
                    "OR eff.path != f.path OR eff.to_seq IS NOT NULL OR eff.from_seq >= ?) LIMIT 1",
                    (*path_params, expected_sequence),
                ).fetchone()
                _require(missing_frontier is None and invalid_frontier is None,
                         "frontier must equal every open interval at the final member")
            else:
                invalid_interval = self.connection.execute(
                    eff_cte + "SELECT 1 FROM (SELECT to_seq, lead(from_seq) OVER (PARTITION BY path ORDER BY from_seq) "
                    "AS next_seq FROM eff) WHERE to_seq IS NOT next_seq LIMIT 1", (generation,),
                ).fetchone()
                _require(invalid_interval is None, "file intervals have gaps, overlap, or a closed final state")

                missing_frontier = self.connection.execute(
                    eff_cte + "SELECT 1 FROM eff LEFT JOIN frontier f "
                    "ON f.generation_id = eff.owner_gen AND f.path = eff.path AND f.file_state_id = eff.id "
                    "WHERE eff.to_seq IS NULL AND f.file_state_id IS NULL LIMIT 1", (generation,),
                ).fetchone()
                invalid_frontier = self.connection.execute(
                    eff_cte + "SELECT 1 FROM frontier f JOIN anc ON anc.ancestor_id = f.generation_id "
                    "LEFT JOIN closes c ON c.file_state_id = f.file_state_id "
                    "LEFT JOIN eff ON eff.id = f.file_state_id "
                    "WHERE c.file_state_id IS NULL AND (eff.id IS NULL OR eff.owner_gen != f.generation_id "
                    "OR eff.path != f.path OR eff.to_seq IS NOT NULL OR eff.from_seq >= ?) LIMIT 1",
                    (generation, expected_sequence),
                ).fetchone()
                _require(missing_frontier is None and invalid_frontier is None,
                         "frontier must equal every open interval at the final member")

            missing_coverage = self.connection.execute(
                "WITH anc AS (SELECT ancestor_id FROM generation_ancestor WHERE generation_id = ?) "
                "SELECT 1 FROM file_state fs WHERE fs.generation_id = ? AND NOT EXISTS ("
                "SELECT 1 FROM coverage c JOIN anc ON anc.ancestor_id = c.generation_id "
                "WHERE c.sequence = fs.from_seq AND c.path = fs.path AND c.category = 'extraction') LIMIT 1",
                (generation, generation),
            ).fetchone()
            _require(missing_coverage is None, "every file interval needs an extraction coverage outcome")

            if record["predecessor"] is not None:
                eid_cte = (
                    eff_cte + ", touched AS ("
                    "SELECT DISTINCT b.eid FROM file_state fs "
                    "JOIN binding b ON b.binding_set_id = fs.binding_set_id "
                    "WHERE fs.generation_id = ? AND fs.status = 'present' "
                    "UNION SELECT DISTINCT b.eid FROM file_state_close fc "
                    "JOIN file_state fs ON fs.id = fc.file_state_id "
                    "JOIN binding b ON b.binding_set_id = fs.binding_set_id "
                    "WHERE fc.generation_id = ? AND fs.status = 'present'), "
                    "eid_intervals AS ("
                    "SELECT b.eid, fs.id, fs.from_seq, COALESCE(fs.to_seq, c.to_seq) AS to_seq, "
                    "fs.path, fs.blob_format, fs.blob_digest, fs.object_type, fs.mode, fs.binding_set_id "
                    "FROM touched t "
                    "CROSS JOIN binding b INDEXED BY binding_eid ON b.eid = t.eid "
                    "CROSS JOIN file_state fs INDEXED BY file_state_binding "
                    "ON fs.binding_set_id = b.binding_set_id AND fs.status = 'present' "
                    "CROSS JOIN anc ON anc.ancestor_id = fs.generation_id "
                    "LEFT JOIN closes c ON c.file_state_id = fs.id) "
                )
                eid_params: tuple[Any, ...] = (generation, generation, generation)
            else:
                eid_cte = (
                    eff_cte + ", eid_intervals AS ("
                    "SELECT b.eid, eff.id, eff.from_seq, eff.to_seq, eff.path, eff.blob_format, "
                    "eff.blob_digest, eff.object_type, eff.mode, eff.binding_set_id "
                    "FROM eff JOIN binding b ON b.binding_set_id = eff.binding_set_id "
                    "WHERE eff.status = 'present') "
                )
                eid_params = (generation,)

            interval_anomaly = self.connection.execute(
                eid_cte + "SELECT CASE WHEN prev_end IS NULL OR prev_end > from_seq THEN 'overlap' ELSE 'gap' END "
                "FROM (SELECT from_seq, lag(to_seq, 1, from_seq) OVER (PARTITION BY eid ORDER BY from_seq, id) "
                "AS prev_end FROM eid_intervals) WHERE prev_end IS NOT from_seq LIMIT 1", eid_params,
            ).fetchone()
            if interval_anomaly is not None:
                _require(False, "one EID occupies multiple active locations"
                         if interval_anomaly[0] == "overlap" else "lineage presence cannot resume after a gap")

            invalid_seed = self.connection.execute(
                eid_cte + ", presence AS (SELECT eid, min(from_seq) AS first_seq FROM eid_intervals GROUP BY eid), "
                "em AS (SELECT m.sequence, m.commit_format, m.commit_digest FROM membership m "
                "JOIN anc ON anc.ancestor_id = m.generation_id) "
                "SELECT 1 FROM presence JOIN lineage seed ON seed.id = presence.eid "
                "LEFT JOIN em ON em.commit_format = seed.commit_format AND em.commit_digest = seed.commit_digest "
                "WHERE em.sequence IS NULL OR presence.first_seq != em.sequence OR NOT EXISTS ("
                "SELECT 1 FROM occurrence occ JOIN eff ei ON ei.status = 'present' "
                "AND ei.path = occ.path AND ei.blob_format = occ.blob_format "
                "AND ei.blob_digest = occ.blob_digest AND ei.object_type = occ.object_type AND ei.mode = occ.mode "
                "JOIN binding b ON b.binding_set_id = ei.binding_set_id "
                "AND b.definition_id = occ.definition_id AND b.eid = seed.id "
                "WHERE occ.id = seed.occurrence_id AND occ.commit_format = em.commit_format "
                "AND occ.commit_digest = em.commit_digest AND ei.from_seq <= em.sequence "
                "AND (ei.to_seq IS NULL OR ei.to_seq > em.sequence)) LIMIT 1", eid_params,
            ).fetchone()
            _require(invalid_seed is None, "lineage must first appear at its exact seed occurrence in membership")

            missing_departure = self.connection.execute(
                eid_cte + ", closed_presence AS (SELECT eid, max(to_seq) AS end_seq FROM eid_intervals "
                "GROUP BY eid HAVING count(to_seq) = count(*)) "
                "SELECT 1 FROM closed_presence cp WHERE NOT EXISTS ("
                "SELECT 1 FROM departure d JOIN anc ON anc.ancestor_id = d.generation_id "
                "WHERE d.eid = cp.eid AND d.sequence = cp.end_seq) LIMIT 1", eid_params,
            ).fetchone()
            _require(missing_departure is None, "closed lineage presence requires an exact terminal departure")

            bad_file_payload = self.connection.execute(
                f"SELECT 1 FROM file_state fs LEFT JOIN parse_result pr{self._parse_metadata_hint} "
                "ON pr.id = fs.parse_id LEFT JOIN binding_set bs ON bs.id = fs.binding_set_id "
                "WHERE fs.generation_id = ? AND ("
                "(fs.blob_format IS NOT NULL AND fs.blob_format != ?) "
                "OR (fs.parse_id IS NOT NULL AND (pr.id IS NULL OR pr.path != fs.path "
                "OR pr.blob_format != fs.blob_format OR pr.blob_digest != fs.blob_digest "
                "OR pr.parse_fp != ? OR fs.object_type != 'blob' OR fs.mode NOT IN (33188, 33261))) "
                "OR (fs.status = 'present' AND (pr.status != 'complete' OR bs.id IS NULL OR bs.parse_id != fs.parse_id))) "
                "LIMIT 1",
                (generation, context.anchor.object_format, context.parse_fingerprint),
            ).fetchone()
            _require(bad_file_payload is None, "file state parse, blob, interpretation or binding set is invalid")

            bad_file_bindings = self.connection.execute(
                "WITH delta_bs AS (SELECT DISTINCT binding_set_id, parse_id FROM file_state "
                "WHERE generation_id = ? AND status = 'present') "
                "SELECT 1 FROM delta_bs db JOIN binding b ON b.binding_set_id = db.binding_set_id "
                "JOIN lineage l ON l.id = b.eid JOIN definition d ON d.id = b.definition_id "
                "WHERE l.context_id != ? OR d.parse_id != db.parse_id "
                "UNION ALL SELECT 1 FROM delta_bs db WHERE "
                "(SELECT count(*) FROM binding WHERE binding_set_id = db.binding_set_id) != "
                "(SELECT count(*) FROM definition WHERE parse_id = db.parse_id) LIMIT 1",
                (generation, record["context_id"]),
            ).fetchone()
            _require(bad_file_bindings is None, "file bindings have wrong context or incomplete definitions")

            bad_link = self.connection.execute(
                eff_cte + ", em AS (SELECT m.sequence, m.commit_format, m.commit_digest FROM membership m "
                "JOIN anc ON anc.ancestor_id = m.generation_id) "
                "SELECT 1 FROM generation_link gl "
                "LEFT JOIN lineage_link ll ON ll.id = gl.link_id "
                "LEFT JOIN em cur ON cur.commit_format = ll.commit_format AND cur.commit_digest = ll.commit_digest "
                "LEFT JOIN em prev ON prev.sequence = cur.sequence - 1 "
                "LEFT JOIN occurrence s_occ ON s_occ.id = ll.source "
                "LEFT JOIN occurrence d_occ ON d_occ.id = ll.destination "
                "LEFT JOIN definition s_def ON s_def.id = s_occ.definition_id "
                "LEFT JOIN definition d_def ON d_def.id = d_occ.definition_id "
                f"LEFT JOIN parse_result s_pr{self._parse_metadata_hint} ON s_pr.id = s_def.parse_id "
                f"LEFT JOIN parse_result d_pr{self._parse_metadata_hint} ON d_pr.id = d_def.parse_id "
                "LEFT JOIN eff s_fs ON s_fs.path = s_occ.path AND s_fs.status = 'present' "
                "AND s_fs.from_seq <= prev.sequence AND (s_fs.to_seq IS NULL OR s_fs.to_seq > prev.sequence) "
                "AND s_fs.blob_format = s_occ.blob_format AND s_fs.blob_digest = s_occ.blob_digest "
                "AND s_fs.object_type = s_occ.object_type AND s_fs.mode = s_occ.mode "
                "LEFT JOIN binding s_b ON s_b.binding_set_id = s_fs.binding_set_id AND s_b.definition_id = s_occ.definition_id "
                "LEFT JOIN eff d_fs ON d_fs.path = d_occ.path AND d_fs.status = 'present' "
                "AND d_fs.from_seq <= cur.sequence AND (d_fs.to_seq IS NULL OR d_fs.to_seq > cur.sequence) "
                "AND d_fs.blob_format = d_occ.blob_format AND d_fs.blob_digest = d_occ.blob_digest "
                "AND d_fs.object_type = d_occ.object_type AND d_fs.mode = d_occ.mode "
                "LEFT JOIN binding d_b ON d_b.binding_set_id = d_fs.binding_set_id AND d_b.definition_id = d_occ.definition_id "
                "WHERE gl.generation_id = ? AND ("
                "ll.id IS NULL OR ll.context_id != ? OR cur.sequence IS NULL OR cur.sequence <= 0 "
                "OR prev.commit_format != ll.parent_format OR prev.commit_digest != ll.parent_digest "
                "OR s_occ.commit_format != ll.parent_format OR s_occ.commit_digest != ll.parent_digest "
                "OR d_occ.commit_format != ll.commit_format OR d_occ.commit_digest != ll.commit_digest "
                "OR s_pr.parse_fp != ? OR d_pr.parse_fp != ? OR s_b.eid IS NULL OR d_b.eid IS NULL "
                "OR (ll.status = 'accepted' AND (s_b.eid != d_b.eid OR s_def.kind != d_def.kind "
                "OR s_def.synthetic_root != d_def.synthetic_root OR s_pr.language IS NOT d_pr.language))) LIMIT 1",
                (generation, generation, record["context_id"], context.parse_fingerprint, context.parse_fingerprint),
            ).fetchone()
            _require(bad_link is None, "generation link violates membership, binding, or accepted invariants")

            bad_event = self.connection.execute(
                eff_cte + ", em AS (SELECT m.sequence, m.commit_format, m.commit_digest FROM membership m "
                "JOIN anc ON anc.ancestor_id = m.generation_id) "
                "SELECT 1 FROM generation_event ge "
                "LEFT JOIN event e ON e.id = ge.event_id "
                "LEFT JOIN lineage l ON l.id = e.eid "
                "LEFT JOIN em cur ON cur.sequence = ge.sequence "
                "LEFT JOIN em prev ON prev.sequence = ge.sequence - 1 "
                "LEFT JOIN occurrence s_occ ON s_occ.id = e.source "
                "LEFT JOIN occurrence d_occ ON d_occ.id = e.destination "
                "LEFT JOIN eff s_fs ON s_occ.id IS NOT NULL AND s_fs.path = s_occ.path AND s_fs.status = 'present' "
                "AND s_fs.from_seq <= prev.sequence AND (s_fs.to_seq IS NULL OR s_fs.to_seq > prev.sequence) "
                "AND s_fs.blob_format = s_occ.blob_format AND s_fs.blob_digest = s_occ.blob_digest "
                "AND s_fs.object_type = s_occ.object_type AND s_fs.mode = s_occ.mode "
                "LEFT JOIN binding s_b ON s_b.binding_set_id = s_fs.binding_set_id "
                "AND s_b.definition_id = s_occ.definition_id AND s_b.eid = e.eid "
                "LEFT JOIN eff d_fs ON d_occ.id IS NOT NULL AND d_fs.path = d_occ.path AND d_fs.status = 'present' "
                "AND d_fs.from_seq <= cur.sequence AND (d_fs.to_seq IS NULL OR d_fs.to_seq > cur.sequence) "
                "AND d_fs.blob_format = d_occ.blob_format AND d_fs.blob_digest = d_occ.blob_digest "
                "AND d_fs.object_type = d_occ.object_type AND d_fs.mode = d_occ.mode "
                "LEFT JOIN binding d_b ON d_b.binding_set_id = d_fs.binding_set_id "
                "AND d_b.definition_id = d_occ.definition_id AND d_b.eid = e.eid "
                "LEFT JOIN lineage_link dec ON dec.id = e.decision_id "
                "WHERE ge.generation_id = ? AND ("
                "e.id IS NULL OR e.context_id != ? OR l.context_id != ? "
                "OR cur.sequence IS NULL OR e.commit_format != cur.commit_format OR e.commit_digest != cur.commit_digest "
                "OR (ge.sequence = 0 AND (e.parent_format IS NOT NULL OR e.source IS NOT NULL)) "
                "OR (ge.sequence > 0 AND (prev.sequence IS NULL OR e.parent_format != prev.commit_format OR e.parent_digest != prev.commit_digest)) "
                "OR (e.source IS NOT NULL AND (s_occ.id IS NULL OR s_occ.commit_format != e.parent_format "
                "OR s_occ.commit_digest != e.parent_digest OR s_b.eid IS NULL)) "
                "OR (e.destination IS NOT NULL AND (d_occ.id IS NULL OR d_occ.commit_format != e.commit_format "
                "OR d_occ.commit_digest != e.commit_digest OR d_b.eid IS NULL)) "
                "OR (e.decision_id IS NOT NULL AND (dec.id IS NULL OR dec.status != 'accepted' "
                "OR dec.context_id != e.context_id OR dec.parent_format != e.parent_format "
                "OR dec.parent_digest != e.parent_digest OR dec.commit_format != e.commit_format "
                "OR dec.commit_digest != e.commit_digest OR dec.source != e.source OR dec.destination != e.destination "
                "OR NOT EXISTS (SELECT 1 FROM generation_link gl JOIN anc ON anc.ancestor_id = gl.generation_id "
                "WHERE gl.link_id = e.decision_id)))) LIMIT 1",
                (generation, generation, record["context_id"], record["context_id"]),
            ).fetchone()
            _require(bad_event is None, "generation event violates membership, binding, or decision invariants")

            bad_departure = self.connection.execute(
                eff_cte + ", em AS (SELECT m.sequence, m.commit_format, m.commit_digest FROM membership m "
                "JOIN anc ON anc.ancestor_id = m.generation_id) "
                "SELECT 1 FROM departure d "
                "LEFT JOIN lineage l ON l.id = d.eid "
                "LEFT JOIN em cur ON cur.sequence = d.sequence "
                "LEFT JOIN em prev ON prev.sequence = d.sequence - 1 "
                "LEFT JOIN occurrence occ ON occ.id = d.occurrence_id "
                "LEFT JOIN eff s_fs ON s_fs.path = occ.path AND s_fs.status = 'present' "
                "AND s_fs.from_seq <= prev.sequence AND (s_fs.to_seq IS NULL OR s_fs.to_seq > prev.sequence) "
                "AND s_fs.blob_format = occ.blob_format AND s_fs.blob_digest = occ.blob_digest "
                "AND s_fs.object_type = occ.object_type AND s_fs.mode = occ.mode "
                "LEFT JOIN binding s_b ON s_b.binding_set_id = s_fs.binding_set_id "
                "AND s_b.definition_id = occ.definition_id AND s_b.eid = d.eid "
                "WHERE d.generation_id = ? AND ("
                "d.sequence <= 0 OR l.context_id != ? OR cur.sequence IS NULL OR prev.sequence IS NULL "
                "OR occ.id IS NULL OR occ.commit_format != prev.commit_format OR occ.commit_digest != prev.commit_digest "
                "OR s_b.eid IS NULL OR EXISTS ("
                "SELECT 1 FROM binding lb CROSS JOIN eff later ON later.binding_set_id = lb.binding_set_id "
                "WHERE lb.eid = d.eid AND (later.to_seq IS NULL OR later.to_seq > d.sequence))) LIMIT 1",
                (generation, generation, record["context_id"]),
            ).fetchone()
            _require(bad_departure is None, "departure violates context, binding, or terminality invariants")

            issues = self.check_integrity()
            if issues:
                raise IndexStoreError("corrupt", "; ".join(issues))
            self.connection.execute("UPDATE generation SET state = 'published' WHERE id = ?", (generation,))
            self.connection.execute("UPDATE scope SET published_generation_id = ? WHERE id = ?",
                                    (generation, record["scope_id"]))
            self._staging_cache.pop(generation, None)
            self.check_storage_limit(max_storage_bytes, reserve_commit=True)

    def collect_generation(self, generation: str) -> None:
        """Collect one unused checkpoint and unreachable evidence without unlinking storage."""
        with self._write_bundle():
            self.generation(generation)
            in_use = self.connection.execute(
                "SELECT 1 FROM scope WHERE published_generation_id = ? "
                "UNION ALL SELECT 1 FROM generation WHERE predecessor = ? "
                "UNION ALL SELECT 1 FROM generation_ancestor WHERE ancestor_id = ? AND generation_id != ? LIMIT 1",
                (generation, generation, generation, generation),
            ).fetchone()
            if in_use is not None:
                raise IndexStoreError("generation_in_use", "Generation is published or retained as a predecessor")
            self._gc_authorized = True
            try:
                self.connection.execute("INSERT INTO gc_guard VALUES (1)")
                for table in ("frontier", "file_state_close", "generation_event", "generation_link",
                              "departure", "coverage", "file_state", "membership", "generation_ancestor"):
                    self.connection.execute(f"DELETE FROM {table} WHERE generation_id = ?", (generation,))
                self.connection.execute("DELETE FROM generation WHERE id = ?", (generation,))
                self.connection.execute(
                    "DELETE FROM binding WHERE binding_set_id NOT IN "
                    "(SELECT id FROM generation_evidence WHERE kind = 'binding_set')",
                )
                for table in ("event", "lineage_link", "binding_set", "lineage", "occurrence",
                              "definition", "parse_result", "version", "context", "interpretation"):
                    self.connection.execute(
                        f"DELETE FROM {table} WHERE id NOT IN (SELECT id FROM generation_evidence WHERE kind = ?)", (table,),
                    )
                self.connection.execute(
                    "DELETE FROM commit_object WHERE NOT EXISTS ("
                    "SELECT 1 FROM generation WHERE tip_format = object_format AND tip_digest = digest "
                    "UNION ALL SELECT 1 FROM context WHERE anchor_format = object_format AND anchor_digest = digest "
                    "UNION ALL SELECT 1 FROM membership WHERE commit_format = object_format AND commit_digest = digest "
                    "UNION ALL SELECT 1 FROM occurrence WHERE commit_format = object_format AND commit_digest = digest "
                    "UNION ALL SELECT 1 FROM lineage WHERE commit_format = object_format AND commit_digest = digest "
                    "UNION ALL SELECT 1 FROM lineage_link WHERE (commit_format = object_format AND commit_digest = digest) "
                    "OR (parent_format = object_format AND parent_digest = digest) "
                    "UNION ALL SELECT 1 FROM event WHERE (commit_format = object_format AND commit_digest = digest) "
                    "OR (parent_format = object_format AND parent_digest = digest))",
                )
                self.connection.execute("DELETE FROM gc_guard")
            finally:
                self._gc_authorized = False
                self.connection.set_authorizer(self._authorize)

    def check_storage_limit(self, max_bytes: int = 10 * 1024 ** 3, *, reserve_commit: bool = False) -> None:
        """Measure physical storage, optionally reserving a conservative whole-page commit bound."""
        _sqlite_bounds(max_bytes)
        _require(max_bytes > 0, "storage limit must be positive")
        _require(type(reserve_commit) is bool, "reserve_commit must be bool")
        with _storage_errors(self.path):
            database_bytes = self.path.stat().st_size
            wal_bytes = 0
            try:
                wal_bytes = self.path.with_name(self.path.name + "-wal").stat().st_size
            except FileNotFoundError:
                pass
            measured = database_bytes + wal_bytes
            if reserve_commit:
                self._require_writer()
                page_count = self.connection.execute("PRAGMA page_count").fetchone()[0]
                page_size = self.connection.execute("PRAGMA page_size").fetchone()[0]
                measured = (max(database_bytes, page_count * page_size) + wal_bytes
                            + 32 + page_count * (page_size + 24))
            if measured > max_bytes:
                measure = "commit storage reservation" if reserve_commit else "database plus WAL"
                raise IndexStoreError("resource_limit", f"Index {measure} requires {measured} bytes "
                                      f"(limit {max_bytes}); run explicit generation gc to reduce retention")

    def check_integrity(self) -> tuple[str, ...]:
        """Report SQLite structural and foreign-key issues without repairing anything."""
        with _storage_errors(self.path):
            issues = [f"quick_check: {row[0]}" for row in self.connection.execute("PRAGMA quick_check")
                      if row[0] != "ok"]
            issues.extend(
                f"foreign_key_check: table={row[0]} rowid={row[1]} parent={row[2]} key={row[3]}"
                for row in self.connection.execute("PRAGMA foreign_key_check")
            )
            return tuple(issues)