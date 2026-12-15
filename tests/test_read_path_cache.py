"""Focused tests for contract-safe read-path schema & policy caches (#23)."""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path

from gita.entities import languages
from gita.index import evidence, matching
from gita.index.store import IndexStore


def test_read_only_schema_cache_hit_and_invalidation(tmp_path: Path) -> None:
    db_path = tmp_path / "index.db"
    IndexStore.clear_schema_cache()

    with IndexStore.create(db_path) as rw:
        assert rw.read_only is False

    assert len(IndexStore._VALIDATED_READ_SCHEMAS) == 0

    with IndexStore.open(db_path, read_only=True) as ro1:
        assert ro1.read_only is True
        assert len(IndexStore._VALIDATED_READ_SCHEMAS) == 1
        first_key = next(iter(IndexStore._VALIDATED_READ_SCHEMAS))

    # Warm second read-only open hits the same cache entry.
    with IndexStore.open(db_path, read_only=True) as ro2:
        assert ro2.read_only is True
        assert len(IndexStore._VALIDATED_READ_SCHEMAS) == 1
        assert next(iter(IndexStore._VALIDATED_READ_SCHEMAS)) == first_key

    # Mutating the DB changes file/WAL metadata and invalidates the old cache key.
    with IndexStore.open(db_path, read_only=False) as rw2:
        rw2.connection.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('test_key', 'v2')"
        )
        rw2.connection.commit()
    # Bump mtime explicitly in case filesystem timestamp granularity is coarse.
    st = os.stat(db_path)
    os.utime(db_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))

    with IndexStore.open(db_path, read_only=True) as ro3:
        row = ro3.connection.execute(
            "SELECT value FROM metadata WHERE key = 'test_key'"
        ).fetchone()
        assert row is not None and row[0] == "v2"
        assert len(IndexStore._VALIDATED_READ_SCHEMAS) == 2

    IndexStore.clear_schema_cache()
    assert len(IndexStore._VALIDATED_READ_SCHEMAS) == 0


def test_policy_fingerprint_caches_respect_clear_and_extension_mutation(monkeypatch) -> None:
    evidence.clear_policy_cache()
    matching.clear_policy_cache()

    fp1 = evidence.parse_fingerprint()
    fp2 = evidence.parse_fingerprint()
    assert fp1 == fp2

    mf1 = matching.match_fingerprint(matching.match_manifest(max_candidates=64, max_pairs=512))
    mf2 = matching.match_fingerprint(matching.match_manifest(max_candidates=64, max_pairs=512))
    assert mf1 == mf2

    # Replacing a LanguageSpec entry in BY_EXTENSION must produce a new cache key.
    from gita.entities.model import EntityKind

    py_spec = languages.BY_EXTENSION[".py"]
    cloned = replace(py_spec, kinds={**py_spec.kinds, "function_definition": EntityKind.METHOD})
    monkeypatch.setitem(languages.BY_EXTENSION, ".py", cloned)

    fp_mutated = evidence.parse_fingerprint()
    assert fp_mutated != fp1

    evidence.clear_policy_cache()
    matching.clear_policy_cache()
