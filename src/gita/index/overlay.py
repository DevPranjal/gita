"""Live working-tree overlay on top of a pinned committed entity index.

Reads ``base`` entity bindings directly from a published SQLite generation
(zero parsing of ``base`` or unchanged files), parses only dirty and untracked
working-tree files in memory under the generation's exact parse policy, and
matches changes strictly without ever writing to ``index.sqlite``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from hashlib import blake2b
import os
from pathlib import Path
from typing import Any

from ..diff.changes import ChangeKind, ChangeSet, EntityChange
from ..entities.model import Entity, EntityKind
from ..vcs.git import WORKTREE, ChangedFile, CommittedRepo, GitOid, Repo
from . import evidence, matching, model
from .evidence import EvidenceLimits
from .model import EntityDefinition, EntityOccurrence, EntityVersion, ParseStatus
from .query import IndexSession, QueryError, open_index

_BINARY_SNIFF = 8000
_COSMETIC_ONLY = frozenset({"cosmetic", "mode_changed"})
_REGULAR_FILE_MODES = frozenset({0o100644, 0o100755})


def _oid_json(oid: GitOid) -> dict[str, str]:
    return {"object_format": oid.object_format, "hex": oid.digest.hex()}


@dataclass(slots=True)
class _OverlayNode:
    path: bytes
    path_str: str
    definition: EntityDefinition
    version: EntityVersion
    blob: GitOid
    mode: int
    depth: int
    container: bool
    parent_def_id: str | None
    eid: str | None = None
    matched: bool = False


def _short_digest(value: Any) -> str:
    if value is None:
        return ""
    return blake2b(repr(value).encode("utf-8"), digest_size=8).hexdigest()


def _signature_text(version: EntityVersion) -> str:
    tokens = getattr(version, "signature", None)
    if not tokens:
        return ""
    return " ".join(str(token) for token in tokens)[:200]


def _to_entity(node: _OverlayNode) -> Entity:
    names = list(node.definition.names)
    try:
        kind = EntityKind(node.definition.kind)
    except ValueError:
        kind = EntityKind.MODULE if node.definition.synthetic_root else EntityKind.TYPE
    synthetic = bool(node.definition.synthetic_root)
    entity_id = node.path_str if synthetic else (f"{node.path_str}::{'::'.join(names)}" if names else node.path_str)
    if synthetic or node.parent_def_id is None:
        parent_entity_id = None
    elif len(names) > 1:
        parent_entity_id = f"{node.path_str}::{'::'.join(names[:-1])}"
    else:
        parent_entity_id = node.path_str
    return Entity(
        id=entity_id,
        kind=kind,
        name=names[-1] if names else node.path_str,
        path=node.path_str,
        start_line=node.definition.span.start_line,
        end_line=node.definition.span.end_line,
        raw_hash=node.version.source_digest.hex() if node.version.source_digest else "",
        content_hash=node.version.id,
        signature_hash=_short_digest(node.version.signature),
        body_hash=_short_digest(node.version.body),
        body_size=len(node.version.body or ()),
        signature=_signature_text(node.version),
        parent_id=parent_entity_id,
        synthetic=synthetic,
    )


def _classify(flags: tuple[str, ...], material: bool) -> ChangeKind:
    flag_set = set(flags)
    if "renamed" in flag_set:
        kind = ChangeKind.RENAMED
    elif "moved" in flag_set:
        kind = ChangeKind.MOVED
    elif "signature_changed" in flag_set:
        kind = ChangeKind.SIGNATURE_CHANGED
    elif flag_set & {"body_changed", "own_content_changed", "descendant_changed"}:
        kind = ChangeKind.BODY_CHANGED
    elif flag_set and not flag_set - _COSMETIC_ONLY:
        kind = ChangeKind.COSMETIC
    else:
        kind = ChangeKind.UNCHANGED
    if not material:
        return ChangeKind.COSMETIC
    return kind


def _parse_limits(session: IndexSession) -> EvidenceLimits:
    limits = dict(session.context.limits)
    return EvidenceLimits(
        max_blob_bytes=limits["max_blob_bytes"],
        max_definitions=limits["max_definitions"],
        max_representation_bytes=limits["max_representation_bytes"],
    )


def _file_mode(path: Path) -> int:
    try:
        mode = path.stat().st_mode
    except OSError:
        return 0o100644
    return 0o100755 if (os.name != "nt" and (mode & 0o111)) else 0o100644


def _load_base_nodes(
    session: IndexSession, base_seq: int, dirty_paths: set[bytes],
) -> tuple[dict[bytes, list[_OverlayNode]], dict[str, _OverlayNode]]:
    """Read committed entity definitions for ONLY dirty/deleted paths from SQLite."""
    by_path: dict[bytes, list[_OverlayNode]] = {}
    by_def: dict[str, _OverlayNode] = {}
    if not dirty_paths:
        return by_path, by_def
    for path in sorted(dirty_paths):
        state = session._one(
            "SELECT * FROM effective_file_state WHERE generation_id = ? AND path = ? "
            "AND from_seq <= ? AND (to_seq IS NULL OR to_seq > ?)",
            (session.generation, path, base_seq, base_seq),
        )
        if state is None or state["status"] != "present":
            continue
        try:
            path_str = path.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            continue
        bindings = session._file_bindings(state["binding_set_id"])
        blob = GitOid(state["blob_format"], state["blob_digest"])
        mode = state["mode"]
        loaded: list[tuple[EntityDefinition, EntityVersion, str]] = []
        parent_ids: set[str] = set()
        for def_id, eid in bindings:
            definition, version = session._definition(def_id)
            loaded.append((definition, version, eid))
            if definition.parent_id is not None:
                parent_ids.add(definition.parent_id)
        nodes: list[_OverlayNode] = []
        for definition, version, eid in loaded:
            node = _OverlayNode(
                path=path,
                path_str=path_str,
                definition=definition,
                version=version,
                blob=blob,
                mode=mode,
                depth=len(definition.discriminator),
                container=definition.id in parent_ids,
                parent_def_id=definition.parent_id,
                eid=eid,
            )
            nodes.append(node)
            by_def[definition.id] = node
        by_path[path] = nodes
    return by_path, by_def


_PART_META_SLOTS = {
    "own": (2, 3, 4, 1),      # (start_idx, end_idx, count_idx, repr_tuple_idx)
    "body": (5, 6, 7, 3),
    "subtree": (8, 9, 10, 5),
}


def _unchanged_has_matching_version(
    session: IndexSession,
    base_seq: int,
    dirty_paths: set[bytes],
    candidate: _OverlayNode,
    part: str,
    meta_cache: dict[str, list[tuple[str, bytes]]] | None = None,
) -> bool:
    """Check whether any unchanged committed file at ``base_seq`` has the same representation."""
    target_tokens = getattr(candidate.version, part)
    if target_tokens is None:
        return False

    slot = _PART_META_SLOTS.get(part)
    if slot is None:
        return False
    s_idx, e_idx, c_idx, repr_idx = slot

    # Pre-filter candidate versions using the 45-byte O(1) repr_meta offset table
    # before decompressing any canonical_payload blobs or probing file_state.
    target_payload, target_meta = model.encode_version_with_meta(candidate.version)
    t_unpacked = model._REPR_META_STRUCT.unpack(target_meta)
    t_lang_len = t_unpacked[1] - t_unpacked[0]
    t_part_len = t_unpacked[e_idx] - t_unpacked[s_idx]
    t_part_count = t_unpacked[c_idx]
    target_part_payload = model.extract_version_representations(target_payload, target_meta)[repr_idx]
    target_lang = candidate.version.language

    conn = session._store.connection
    unpack_meta = model._REPR_META_STRUCT.unpack
    kind = candidate.definition.kind
    if meta_cache is not None and kind in meta_cache:
        meta_rows = meta_cache[kind]
    else:
        meta_rows = [
            (r["id"], r["repr_meta"])
            for r in conn.execute("SELECT id, repr_meta FROM version WHERE kind = ?", (kind,)).fetchall()
        ]
        if meta_cache is not None:
            meta_cache[kind] = meta_rows
    candidate_ver_ids: list[str] = []
    for vid, rmeta in meta_rows:
        u = unpack_meta(rmeta)
        if (u[1] - u[0]) == t_lang_len and (u[e_idx] - u[s_idx]) == t_part_len and u[c_idx] == t_part_count:
            candidate_ver_ids.append(vid)
    if not candidate_ver_ids:
        return False

    # Verify exact (language, part_payload) on only the handful of length+count matches.
    matched_ver_ids: list[str] = []
    for i in range(0, len(candidate_ver_ids), 400):
        chunk = candidate_ver_ids[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        for vrow in conn.execute(
            f"SELECT id, canonical_payload, repr_meta FROM version WHERE id IN ({ph})",
            chunk,
        ):
            reps = model.extract_version_representations(vrow["canonical_payload"], vrow["repr_meta"])
            if reps[0] == target_lang and reps[repr_idx] == target_part_payload:
                matched_ver_ids.append(vrow["id"])
    if not matched_ver_ids:
        return False

    # Probe indexed definition_version(version_id) -> file_state_parse(parse_id, generation_id).
    for i in range(0, len(matched_ver_ids), 400):
        chunk = matched_ver_ids[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT fs.path, "
            f"COALESCE(fs.to_seq, ("
            f"    SELECT fc.to_seq FROM file_state_close fc "
            f"    JOIN generation_ancestor ga2 ON ga2.ancestor_id = fc.generation_id "
            f"    WHERE ga2.generation_id = ? AND fc.file_state_id = fs.id LIMIT 1"
            f")) AS eff_to_seq, "
            f"EXISTS(SELECT 1 FROM definition child WHERE child.parent_id = d.id) AS container "
            f"FROM definition d "
            f"CROSS JOIN file_state fs ON fs.parse_id = d.parse_id "
            f"CROSS JOIN generation_ancestor ga ON ga.generation_id = ? AND ga.ancestor_id = fs.generation_id "
            f"WHERE d.version_id IN ({ph}) "
            f"AND d.synthetic_root = ? "
            f"AND fs.status = 'present' "
            f"AND fs.from_seq <= ?",
            (
                session.generation,
                session.generation,
                *chunk,
                int(candidate.definition.synthetic_root),
                base_seq,
            ),
        ).fetchall()
        for row in rows:
            eff_to = row["eff_to_seq"]
            if (
                (eff_to is None or eff_to > base_seq)
                and row["path"] not in dirty_paths
                and bool(row["container"]) == candidate.container
            ):
                return True
    return False


def _match_overlay(
    session: IndexSession,
    base_seq: int,
    dirty_paths: set[bytes],
    before_nodes: list[_OverlayNode],
    after_nodes: list[_OverlayNode],
    before_by_def: dict[str, _OverlayNode],
    after_by_def: dict[str, _OverlayNode],
) -> list[tuple[_OverlayNode, _OverlayNode]]:
    """Strict, evidence-based matching between dirty committed entities and worktree entities."""
    pairs: list[tuple[_OverlayNode, _OverlayNode]] = []
    before_by_eid: dict[str, _OverlayNode] = {n.eid: n for n in before_nodes if n.eid is not None}

    def parent_eid(node: _OverlayNode, lookup: dict[str, _OverlayNode]) -> str | None:
        if node.parent_def_id is None:
            return None
        parent = lookup.get(node.parent_def_id)
        return None if parent is None else parent.eid

    # Tier 1: structural locator (top-down by depth so parent_eid is established first).
    for depth in sorted({n.depth for n in after_nodes}):
        before_by_key: dict[tuple[bytes, str, str, str, str | None], list[_OverlayNode]] = defaultdict(list)
        for b in before_nodes:
            before_by_key[(
                b.path, b.definition.names[-1], b.definition.kind, b.version.language,
                parent_eid(b, before_by_def),
            )].append(b)
        after_by_key: dict[tuple[bytes, str, str, str, str | None], list[_OverlayNode]] = defaultdict(list)
        for a in after_nodes:
            after_by_key[(
                a.path, a.definition.names[-1], a.definition.kind, a.version.language,
                parent_eid(a, after_by_def),
            )].append(a)
        proposed: list[tuple[_OverlayNode, _OverlayNode]] = []
        for after in sorted((n for n in after_nodes if n.depth == depth and n.eid is None),
                            key=lambda n: (n.path, n.definition.span.start_byte, n.definition.id)):
            p_eid = parent_eid(after, after_by_def)
            if not after.definition.synthetic_root and p_eid is None:
                continue
            key = (after.path, after.definition.names[-1], after.definition.kind, after.version.language, p_eid)
            b_group = before_by_key.get(key, ())
            a_group = after_by_key.get(key, ())
            if len(b_group) == 1 and len(a_group) == 1:
                before = b_group[0]
                if not before.matched:
                    proposed.append((before, after))
            elif b_group and p_eid is not None:
                # Repeated-name siblings (e.g., overloads): exact unique own/subtree tie-break.
                part = "subtree" if after.container else "own"
                tokens = getattr(after.version, part)
                if tokens is not None:
                    b_exact = [b for b in b_group if not b.matched and b.container == after.container
                               and getattr(b.version, part) == tokens]
                    a_exact = [a for a in a_group if a.container == after.container
                               and getattr(a.version, part) == tokens]
                    if len(b_exact) == 1 and len(a_exact) == 1:
                        proposed.append((b_exact[0], after))
        for before, after in proposed:
            if not before.matched and after.eid is None:
                before.matched = True
                after.matched = True
                after.eid = before.eid
                pairs.append((before, after))

    # Tier 2: exact relocations (modules by blob, containers by subtree, leaves by own then body).
    after_paths = {n.path for n in after_nodes}
    after_roots_by_blob: dict[tuple[str, GitOid, int], list[_OverlayNode]] = defaultdict(list)
    for a in after_nodes:
        if a.eid is None and a.definition.synthetic_root:
            after_roots_by_blob[(a.version.language, a.blob, a.mode)].append(a)
    for before in before_nodes:
        if before.matched or not before.definition.synthetic_root or before.path in after_paths:
            continue
        candidates = [
            a for a in after_roots_by_blob.get((before.version.language, before.blob, before.mode), ())
            if a.eid is None
        ]
        if len(candidates) == 1:
            after = candidates[0]
            before.matched = True
            after.matched = True
            after.eid = before.eid
            pairs.append((before, after))

    def _loc(node: _OverlayNode, lookup: dict[str, _OverlayNode]) -> tuple:
        p = lookup.get(node.parent_def_id) if node.parent_def_id else None
        p_names = () if p is None else p.definition.names
        return (node.path, node.version.language, node.definition.kind, node.definition.names[-1], p_names)

    after_locators = {_loc(a, after_by_def) for a in after_nodes}
    meta_cache: dict[str, list[tuple[str, bytes]]] = {}
    for part, container_flag in (("subtree", True), ("own", False), ("body", False)):
        before_by_tok: dict[tuple[str, str, tuple[str, ...]], list[_OverlayNode]] = defaultdict(list)
        for b in before_nodes:
            if not b.definition.synthetic_root and b.container == container_flag:
                b_tokens = getattr(b.version, part)
                if b_tokens is not None:
                    before_by_tok[(b.version.language, b.definition.kind, b_tokens)].append(b)
        after_by_tok: dict[tuple[str, str, tuple[str, ...]], list[_OverlayNode]] = defaultdict(list)
        for a in after_nodes:
            if not a.definition.synthetic_root and a.container == container_flag:
                a_tokens = getattr(a.version, part)
                if a_tokens is not None:
                    after_by_tok[(a.version.language, a.definition.kind, a_tokens)].append(a)
        relocations: list[tuple[_OverlayNode, _OverlayNode]] = []
        for after in (n for n in after_nodes if n.eid is None and not n.definition.synthetic_root
                      and n.container == container_flag):
            tokens = getattr(after.version, part)
            count_tokens_len = len((after.version.subtree if container_flag else after.version.body) or ())
            if tokens is None or count_tokens_len < matching.MIN_BODY_TOKENS:
                continue
            tok_key = (after.version.language, after.definition.kind, tokens)
            b_matches = before_by_tok.get(tok_key, ())
            a_matches = after_by_tok.get(tok_key, ())
            if len(b_matches) != 1 or len(a_matches) != 1:
                continue
            before = b_matches[0]
            if before.matched or _loc(before, before_by_def) in after_locators:
                continue
            if _unchanged_has_matching_version(session, base_seq, dirty_paths, before, part, meta_cache):
                continue
            relocations.append((before, after))
        for before, after in relocations:
            if not before.matched and after.eid is None:
                before.matched = True
                after.matched = True
                after.eid = before.eid
                pairs.append((before, after))

    # Re-run Tier 1 for children whose parent just moved/renamed in Tier 2.
    if pairs:
        for depth in sorted({n.depth for n in after_nodes if n.eid is None}):
            before_by_child_key: dict[tuple[str, str, str, str | None], list[_OverlayNode]] = defaultdict(list)
            for b in before_nodes:
                if not b.matched:
                    before_by_child_key[(
                        b.definition.names[-1], b.definition.kind, b.version.language,
                        parent_eid(b, before_by_def),
                    )].append(b)
            after_by_child_key: dict[tuple[str, str, str, str | None], list[_OverlayNode]] = defaultdict(list)
            for a in after_nodes:
                if a.eid is None:
                    after_by_child_key[(
                        a.definition.names[-1], a.definition.kind, a.version.language,
                        parent_eid(a, after_by_def),
                    )].append(a)
            for after in [n for n in after_nodes if n.depth == depth and n.eid is None]:
                p_eid = parent_eid(after, after_by_def)
                if p_eid is None:
                    continue
                b_parent = before_by_eid.get(p_eid)
                if b_parent is None:
                    continue
                key = (after.definition.names[-1], after.definition.kind, after.version.language, p_eid)
                b_group = [b for b in before_by_child_key.get(key, ()) if not b.matched]
                a_group = [a for a in after_by_child_key.get(key, ()) if a.eid is None]
                if len(b_group) == 1 and len(a_group) == 1:
                    before = b_group[0]
                    before.matched = True
                    after.matched = True
                    after.eid = before.eid
                    pairs.append((before, after))

    return pairs


def _compare_worktree_in_session(
    repo: Repo,
    committed: CommittedRepo,
    session: IndexSession,
    base: str = "HEAD",
) -> tuple[ChangeSet, dict[str, Any], list[dict[str, Any]]]:
    """Compare committed ``base`` against the live working tree within an open session.

    Returns ``(changeset, coverage, changed_entries)`` where ``changed_entries``
    preserves exact persistent EIDs for modified/removed entities and locators
    for newly added entities.
    """
    changeset = ChangeSet()
    entries: list[dict[str, Any]] = []
    base_oid, base_seq = session._at(base)
    coverage = session._coverage(base_seq)
    coverage["working_tree"] = "overlay"
    parse_limits = _parse_limits(session)

    changed = repo.changed_files(base, WORKTREE, supported_only=False)
    known = {item.path for item in changed}
    changed += [ChangedFile("?", path) for path in repo.untracked() if path not in known]

    if not changed:
        return changeset, coverage, entries

    dirty_paths: set[bytes] = set()
    worktree_files: dict[bytes, tuple[str, str]] = {}
    for item in changed:
        if item.is_deleted:
            dirty_paths.add(item.source_path.encode("utf-8"))
            changeset.file_status[item.source_path] = "D"
        else:
            path_bytes = item.path.encode("utf-8")
            dirty_paths.add(path_bytes)
            if item.status == "R":
                dirty_paths.add(item.source_path.encode("utf-8"))
            worktree_files[path_bytes] = (item.path, item.status)
            changeset.file_status[item.path] = item.status

    base_by_path, before_by_def = _load_base_nodes(session, base_seq, dirty_paths)
    before_nodes = [node for nodes in base_by_path.values() for node in nodes]

    after_nodes: list[_OverlayNode] = []
    after_by_def: dict[str, _OverlayNode] = {}
    touched_paths: set[str] = set()
    for path_bytes, (path_str, status) in sorted(worktree_files.items()):
        disk_path = repo.root / path_str
        if not disk_path.is_file() or disk_path.is_symlink():
            changeset.files_skipped += 1
            continue
        try:
            raw = disk_path.read_bytes()
        except OSError:
            changeset.files_skipped += 1
            continue
        if b"\x00" in raw[:_BINARY_SNIFF]:
            changeset.files_skipped += 1
            continue
        bundle = evidence._parse_evidence(
            raw, path_bytes, committed.object_format, parse_limits,
            session.context.parse_fingerprint,
        )
        if not bundle.result.complete:
            if bundle.result.status is ParseStatus.PARSE_ERROR:
                changeset.parse_errors += 1
                coverage["gaps"] = (coverage.get("gaps") or 0) + 1
                coverage["status"] = "partial"
            else:
                changeset.files_skipped += 1
            continue
        versions = {v.id: v for v in bundle.versions}
        parent_ids = {d.parent_id for d in bundle.result.definitions if d.parent_id is not None}
        mode = _file_mode(disk_path)
        for definition in bundle.result.definitions:
            node = _OverlayNode(
                path=path_bytes,
                path_str=path_str,
                definition=definition,
                version=versions[definition.version_id],
                blob=bundle.result.blob,
                mode=mode,
                depth=len(definition.discriminator),
                container=definition.id in parent_ids,
                parent_def_id=definition.parent_id,
            )
            after_nodes.append(node)
            after_by_def[definition.id] = node

    matched_pairs = _match_overlay(
        session, base_seq, dirty_paths, before_nodes, after_nodes,
        before_by_def, after_by_def,
    )

    # Synthetic commit OID for working-tree transition classification (never persisted).
    worktree_oid = GitOid(committed.object_format, b"\xff" * (20 if committed.object_format == "sha1" else 32))

    def _parent_eid(node: _OverlayNode, lookup: dict[str, _OverlayNode], *, ephemeral: bool = False) -> str | None:
        if node.parent_def_id is None:
            return None
        parent = lookup.get(node.parent_def_id)
        if parent is None:
            return None
        if parent.eid is not None:
            return parent.eid
        if ephemeral:
            return "oeid1_" + blake2b(parent.path + b"\0" + parent.definition.id.encode("ascii"), digest_size=32).hexdigest()
        return None

    emitted: list[tuple[tuple[str, int, str], EntityChange, dict[str, Any]]] = []
    for before, after in matched_pairs:
        b_occ = EntityOccurrence(base_oid, before.path, before.blob, "blob", before.mode, before.definition.id)
        a_occ = EntityOccurrence(worktree_oid, after.path, after.blob, "blob", after.mode, after.definition.id)
        flags = matching.classify_transition(
            b_occ, a_occ, before.definition, after.definition, before.version, after.version,
            source_parent_identity=_parent_eid(before, before_by_def),
            destination_parent_identity=_parent_eid(after, after_by_def, ephemeral=True),
        )
        if not flags:
            continue
        material = bool(set(flags) & model._MATERIAL_FLAGS)
        kind = _classify(flags, material)
        current_ent = _to_entity(after)
        change = EntityChange(
            kind=kind,
            current=current_ent,
            previous=_to_entity(before),
            signature_changed="signature_changed" in flags,
            body_changed=bool(set(flags) & {"body_changed", "own_content_changed"}),
            similarity=None,
        )
        entry = {
            "eid": before.eid,
            "locator": current_ent.id,
            "path": after.path_str,
            "names": list(after.definition.names),
            "kind": after.definition.kind,
            "language": after.version.language,
            "synthetic_root": bool(after.definition.synthetic_root),
            "change_kind": kind.value,
            "material": material,
        }
        emitted.append(((after.path_str, after.definition.span.start_byte, change.id), change, entry))
        touched_paths.add(after.path_str)

    for after in after_nodes:
        if not after.matched:
            current_ent = _to_entity(after)
            change = EntityChange(kind=ChangeKind.ADDED, current=current_ent, previous=None, similarity=None)
            entry = {
                "eid": None,
                "locator": current_ent.id,
                "path": after.path_str,
                "names": list(after.definition.names),
                "kind": after.definition.kind,
                "language": after.version.language,
                "synthetic_root": bool(after.definition.synthetic_root),
                "change_kind": ChangeKind.ADDED.value,
                "material": True,
            }
            emitted.append(((after.path_str, after.definition.span.start_byte, change.id), change, entry))
            touched_paths.add(after.path_str)

    for before in before_nodes:
        if not before.matched:
            prev_ent = _to_entity(before)
            change = EntityChange(kind=ChangeKind.REMOVED, current=None, previous=prev_ent, similarity=None)
            entry = {
                "eid": before.eid,
                "locator": prev_ent.id,
                "path": before.path_str,
                "names": list(before.definition.names),
                "kind": before.definition.kind,
                "language": before.version.language,
                "synthetic_root": bool(before.definition.synthetic_root),
                "change_kind": ChangeKind.REMOVED.value,
                "material": True,
            }
            emitted.append(((before.path_str, before.definition.span.start_byte, change.id), change, entry))
            touched_paths.add(before.path_str)

    emitted.sort(key=lambda item: item[0])
    for _, change, entry in emitted:
        changeset.add(change)
        entries.append(entry)
    changeset.files_changed = len(touched_paths)
    return changeset, coverage, entries


def worktree_changed_entities(
    repo: Repo,
    committed: CommittedRepo,
    session: IndexSession,
    base: str = "HEAD",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return non-synthetic changed entities (with persistent EIDs) in the live worktree."""
    _, coverage, entries = _compare_worktree_in_session(repo, committed, session, base)
    return [e for e in entries if e["material"] and not e["synthetic_root"]], coverage


def worktree_entity_delta(
    repo: Repo,
    committed: CommittedRepo,
    session: IndexSession,
    eid: str,
    path_str: str,
    base: GitOid | str = "HEAD",
) -> dict[str, Any]:
    """Fast single-file working-tree status & entity delta for one resolved entity.

    Only parses ``path_str`` if Git reports it dirty against ``base``, keeping
    one-shot context queries fast even when many unrelated files are modified.
    """
    base_oid, base_seq = session._at(base)
    base_ref = base_oid.digest.hex() if isinstance(base, GitOid) else base
    try:
        status_out = repo.text("diff", "--name-status", base_ref, "--", path_str, check=False).strip()
    except GitError:
        return {"status": "unchecked"}

    disk_path = repo.root / path_str
    if not status_out:
        if disk_path.exists():
            return {"status": "clean"}
        return {"status": "removed", "change_kind": "removed"}

    if not disk_path.is_file() or disk_path.is_symlink():
        return {"status": "removed", "change_kind": "removed"}

    path_bytes = path_str.encode("utf-8")
    try:
        raw = disk_path.read_bytes()
    except OSError:
        return {"status": "unchecked"}
    if b"\x00" in raw[:_BINARY_SNIFF]:
        return {"status": "unchecked"}

    parse_limits = _parse_limits(session)
    base_by_path, before_by_def = _load_base_nodes(session, base_seq, {path_bytes})
    before_nodes = base_by_path.get(path_bytes, [])
    target_before = next((n for n in before_nodes if n.eid == eid), None)
    if target_before is None:
        return {"status": "clean"}

    bundle = evidence._parse_evidence(
        raw, path_bytes, committed.object_format, parse_limits,
        session.context.parse_fingerprint,
    )
    if not bundle.result.complete:
        return {"status": "parse_error", "note": "Working-tree file failed to parse cleanly."}

    versions = {v.id: v for v in bundle.versions}
    parent_ids = {d.parent_id for d in bundle.result.definitions if d.parent_id is not None}
    mode = _file_mode(disk_path)
    after_nodes: list[_OverlayNode] = []
    after_by_def: dict[str, _OverlayNode] = {}
    for definition in bundle.result.definitions:
        node = _OverlayNode(
            path=path_bytes,
            path_str=path_str,
            definition=definition,
            version=versions[definition.version_id],
            blob=bundle.result.blob,
            mode=mode,
            depth=len(definition.discriminator),
            container=definition.id in parent_ids,
            parent_def_id=definition.parent_id,
        )
        after_nodes.append(node)
        after_by_def[definition.id] = node

    matched = _match_overlay(
        session, base_seq, {path_bytes},
        before_nodes, after_nodes, before_by_def, after_by_def,
    )
    matched_after: _OverlayNode | None = None
    for b_node, a_node in matched:
        if b_node.eid == eid:
            matched_after = a_node
            break

    if matched_after is None:
        return {"status": "removed", "change_kind": "removed"}

    def _parent_eid_local(node: _OverlayNode, lookup: dict[str, _OverlayNode], ephemeral: bool = False) -> str | None:
        if node.parent_def_id is None:
            return None
        parent = lookup.get(node.parent_def_id)
        if parent is None:
            return None
        if parent.eid is not None:
            return parent.eid
        return f"ephemeral:{parent.definition.id}" if ephemeral else None

    worktree_oid = GitOid(committed.object_format, bytes(len(base_oid.digest)))
    b_occ = EntityOccurrence(
        base_oid, target_before.path, target_before.blob, "blob",
        target_before.mode, target_before.definition.id,
    )
    a_occ = EntityOccurrence(
        worktree_oid, matched_after.path, matched_after.blob, "blob",
        matched_after.mode, matched_after.definition.id,
    )
    flags = matching.classify_transition(
        b_occ, a_occ, target_before.definition, matched_after.definition,
        target_before.version, matched_after.version,
        source_parent_identity=_parent_eid_local(target_before, before_by_def),
        destination_parent_identity=_parent_eid_local(matched_after, after_by_def, ephemeral=True),
    )
    material = bool(set(flags) & model._MATERIAL_FLAGS)
    if not material:
        return {
            "status": "clean",
            "file_dirty": True,
            "span": {
                "start_line": matched_after.definition.span.start_line,
                "end_line": matched_after.definition.span.end_line,
            },
        }

    before_obj = committed.read_object(target_before.blob)
    if before_obj is None or before_obj.object_type != "blob":
        before_raw = b""
    else:
        b_span = target_before.definition.span
        before_raw = before_obj.data[b_span.start_byte:b_span.end_byte]
    after_raw = raw[matched_after.definition.span.start_byte:matched_after.definition.span.end_byte]
    before_text = before_raw.decode("utf-8", errors="replace")
    after_text = after_raw.decode("utf-8", errors="replace")
    change_kind = _classify(flags, material).value
    return {
        "status": "modified",
        "file_dirty": True,
        "change_kind": change_kind,
        "flags": list(sorted(flags)),
        "span": {
            "start_line": matched_after.definition.span.start_line,
            "end_line": matched_after.definition.span.end_line,
        },
        "before_source": before_text,
        "after_source": after_text,
    }


def _compare_committed_overlay_in_session(
    committed: CommittedRepo,
    session: IndexSession,
    base_oid: GitOid,
    head_oid: GitOid,
    head_seq: int,
) -> tuple[ChangeSet, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare an off-first-parent ancestor ``base_oid`` against indexed ``head_oid``.

    Reads ``head_oid`` entity bindings and persistent EIDs directly from SQLite at
    ``head_seq`` (zero parsing of ``head`` or unchanged files), parses only the
    changed blobs at ``base_oid`` in memory under the generation's exact parse
    policy, and never mutates ``index.sqlite``.
    """
    changeset = ChangeSet()
    entries: list[dict[str, Any]] = []
    unparsed_changes: list[dict[str, Any]] = []
    excluded_changes: list[dict[str, Any]] = []
    coverage = {
        **session._coverage(head_seq),
        "comparison_mode": "committed_overlay",
        "indexed_endpoint": "head",
        "generation": session.generation,
        "head_sequence": head_seq,
    }
    if base_oid == head_oid:
        return changeset, coverage, entries, unparsed_changes, excluded_changes

    parse_limits = _parse_limits(session)
    file_changes: dict[bytes, Any] = {}
    for page in committed.changes(base_oid, head_oid):
        for change in page:
            file_changes[change.path] = change

    if not file_changes:
        return changeset, coverage, entries, unparsed_changes, excluded_changes

    dirty_paths: set[bytes] = set()
    clean_head_paths: set[bytes] = set()
    overlay_base_nodes: list[_OverlayNode] = []
    base_by_def: dict[str, _OverlayNode] = {}
    touched_paths: set[str] = set()
    undecodable = 0

    for path_bytes in sorted(file_changes):
        change = file_changes[path_bytes]
        try:
            path_str = path_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            undecodable += 1
            continue

        dirty_paths.add(path_bytes)
        head_state = session._one(
            "SELECT * FROM effective_file_state WHERE generation_id = ? AND path = ? "
            "AND from_seq <= ? AND (to_seq IS NULL OR to_seq > ?)",
            (session.generation, path_bytes, head_seq, head_seq),
        )
        head_status: str | None = None
        head_unparsed = False
        after_entry = change.after
        before_entry = change.before
        if after_entry is not None:
            if after_entry.object_type != "blob" or after_entry.mode not in _REGULAR_FILE_MODES:
                head_status = "non_source_object"
            elif head_state is None:
                head_unparsed = True
                head_status = "missing_state"
            elif head_state["status"] != "unknown":
                head_status = str(head_state["status"])
            else:
                parsed = session._one("SELECT status FROM parse_result WHERE id = ?", (head_state["parse_id"],))
                head_status = str(parsed["status"]) if parsed is not None else "unknown"
                if head_status not in model.EXCLUDED_EXTRACTION:
                    head_unparsed = True

        base_status: str | None = None
        base_unparsed = False
        parsed_base_nodes: list[_OverlayNode] = []
        if before_entry is not None:
            if before_entry.object_type != "blob" or before_entry.mode not in _REGULAR_FILE_MODES:
                base_status = "non_source_object"
            else:
                obj = committed.read_object(before_entry.oid)
                if obj is None or obj.object_type != "blob":
                    base_unparsed = True
                    base_status = "missing_object"
                else:
                    bundle = evidence._parse_evidence(
                        obj.data, path_bytes, committed.object_format, parse_limits,
                        session.context.parse_fingerprint,
                    )
                    if bundle.result.complete:
                        base_status = "present"
                        versions = {v.id: v for v in bundle.versions}
                        parent_ids = {
                            d.parent_id for d in bundle.result.definitions if d.parent_id is not None
                        }
                        for definition in bundle.result.definitions:
                            parsed_base_nodes.append(_OverlayNode(
                                path=path_bytes,
                                path_str=path_str,
                                definition=definition,
                                version=versions[definition.version_id],
                                blob=before_entry.oid,
                                mode=before_entry.mode,
                                depth=len(definition.discriminator),
                                container=definition.id in parent_ids,
                                parent_def_id=definition.parent_id,
                            ))
                    else:
                        base_status = bundle.result.status.value
                        if base_status not in model.EXCLUDED_EXTRACTION:
                            base_unparsed = True

        if base_unparsed or head_unparsed:
            change_type = "added" if before_entry is None else ("removed" if after_entry is None else "modified")
            unparsed_changes.append({
                "path": path_str,
                "change_type": change_type,
                "base_status": base_status,
                "head_status": head_status,
                "base_blob": None if before_entry is None else _oid_json(before_entry.oid),
                "head_blob": None if after_entry is None else _oid_json(after_entry.oid),
            })
            continue
        if (
            "unsupported_language" in (base_status, head_status)
            and "non_source_object" not in (base_status, head_status)
        ):
            change_type = "added" if before_entry is None else ("removed" if after_entry is None else "modified")
            excluded_changes.append({
                "path": path_str,
                "change_type": change_type,
                "base_status": base_status,
                "head_status": head_status,
                "base_blob": None if before_entry is None else _oid_json(before_entry.oid),
                "head_blob": None if after_entry is None else _oid_json(after_entry.oid),
            })
            continue

        if head_status == "present":
            clean_head_paths.add(path_bytes)
        for node in parsed_base_nodes:
            overlay_base_nodes.append(node)
            base_by_def[node.definition.id] = node

    head_by_path, head_by_def = _load_base_nodes(session, head_seq, clean_head_paths)
    indexed_head_nodes = [node for nodes in head_by_path.values() for node in nodes]

    # Match using indexed head nodes as the EID-bearing anchor side and base
    # overlay nodes as the counterpart, then classify chronologically base -> head.
    matched_pairs = _match_overlay(
        session, head_seq, dirty_paths, indexed_head_nodes, overlay_base_nodes,
        head_by_def, base_by_def,
    )

    def _parent_eid(node: _OverlayNode, lookup: dict[str, _OverlayNode], *, ephemeral: bool = False) -> str | None:
        if node.parent_def_id is None:
            return None
        parent = lookup.get(node.parent_def_id)
        if parent is None:
            return None
        if parent.eid is not None:
            return parent.eid
        if ephemeral:
            return "oeid1_" + blake2b(parent.path + b"\0" + parent.definition.id.encode("ascii"), digest_size=32).hexdigest()
        return None

    emitted: list[tuple[tuple[str, int, str], EntityChange, dict[str, Any]]] = []
    for head_node, base_node in matched_pairs:
        b_occ = EntityOccurrence(base_oid, base_node.path, base_node.blob, "blob", base_node.mode, base_node.definition.id)
        h_occ = EntityOccurrence(head_oid, head_node.path, head_node.blob, "blob", head_node.mode, head_node.definition.id)
        flags = matching.classify_transition(
            b_occ, h_occ, base_node.definition, head_node.definition, base_node.version, head_node.version,
            source_parent_identity=_parent_eid(base_node, base_by_def, ephemeral=True),
            destination_parent_identity=_parent_eid(head_node, head_by_def),
        )
        if not flags:
            continue
        material = bool(set(flags) & model._MATERIAL_FLAGS)
        kind = _classify(flags, material)
        current_ent = _to_entity(head_node)
        change = EntityChange(
            kind=kind,
            current=current_ent,
            previous=_to_entity(base_node),
            signature_changed="signature_changed" in flags,
            body_changed=bool(set(flags) & {"body_changed", "own_content_changed"}),
            similarity=None,
        )
        entry = {
            "eid": head_node.eid,
            "locator": current_ent.id,
            "path": head_node.path_str,
            "names": list(head_node.definition.names),
            "kind": head_node.definition.kind,
            "language": head_node.version.language,
            "synthetic_root": bool(head_node.definition.synthetic_root),
            "change_kind": kind.value,
            "material": material,
        }
        emitted.append(((head_node.path_str, head_node.definition.span.start_byte, change.id), change, entry))
        touched_paths.add(head_node.path_str)

    for head_node in indexed_head_nodes:
        if not head_node.matched:
            current_ent = _to_entity(head_node)
            change = EntityChange(kind=ChangeKind.ADDED, current=current_ent, previous=None, similarity=None)
            entry = {
                "eid": head_node.eid,
                "locator": current_ent.id,
                "path": head_node.path_str,
                "names": list(head_node.definition.names),
                "kind": head_node.definition.kind,
                "language": head_node.version.language,
                "synthetic_root": bool(head_node.definition.synthetic_root),
                "change_kind": ChangeKind.ADDED.value,
                "material": True,
            }
            emitted.append(((head_node.path_str, head_node.definition.span.start_byte, change.id), change, entry))
            touched_paths.add(head_node.path_str)

    for base_node in overlay_base_nodes:
        if not base_node.matched:
            prev_ent = _to_entity(base_node)
            change = EntityChange(kind=ChangeKind.REMOVED, current=None, previous=prev_ent, similarity=None)
            entry = {
                "eid": None,
                "locator": prev_ent.id,
                "path": base_node.path_str,
                "names": list(base_node.definition.names),
                "kind": base_node.definition.kind,
                "language": base_node.version.language,
                "synthetic_root": bool(base_node.definition.synthetic_root),
                "change_kind": ChangeKind.REMOVED.value,
                "material": True,
            }
            emitted.append(((base_node.path_str, base_node.definition.span.start_byte, change.id), change, entry))
            touched_paths.add(base_node.path_str)

    emitted.sort(key=lambda item: item[0])
    for _, change, entry in emitted:
        changeset.add(change)
        entries.append(entry)
    changeset.files_changed = len(touched_paths)
    changeset.files_skipped = undecodable
    return changeset, coverage, entries, unparsed_changes, excluded_changes


def committed_overlay_changed_entities(
    committed: CommittedRepo,
    session: IndexSession,
    base_oid: GitOid,
    head_oid: GitOid,
    head_seq: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return non-synthetic changed entities (with persistent EIDs) for an off-spine ancestor diff."""
    _, coverage, entries, _, _ = _compare_committed_overlay_in_session(
        committed, session, base_oid, head_oid, head_seq,
    )
    return [e for e in entries if e["material"] and not e["synthetic_root"]], coverage


def compare_worktree(
    repo: Repo,
    base: str = "HEAD",
    *,
    scope: str = "default",
    generation: str | None = None,
) -> tuple[ChangeSet, dict[str, Any]]:
    """Compare committed ``base`` (from the read-only index) against the live working tree."""
    with CommittedRepo(repo.root) as committed, open_index(committed, scope=scope, generation=generation) as session:
        changeset, coverage, _ = _compare_worktree_in_session(repo, committed, session, base)
        return changeset, coverage
