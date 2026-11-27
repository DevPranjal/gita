"""Immutable evidence records and canonical identifiers for the entity index."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from hashlib import blake2b
import re
import struct
from typing import TypeAlias
import zlib


CanonicalValue: TypeAlias = bytes | str | int | None | tuple["CanonicalValue", ...]

_DOMAINS = frozenset({
    "par1", "ver1", "def1", "occ1", "ctx1", "eid1", "oeid1", "lnk1",
    "evt1", "bnd1", "evd1",
})
_ID_PATTERN = re.compile(r"([a-z]+1)_([0-9a-f]{64})")
_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_BOUNDARIES = frozenset({"root", "bounded", "shallow", "missing_parent"})
_GENESIS_REASONS = frozenset({"root", "observed_addition_with_complete_predecessor"})
_OBSERVED_REASONS = frozenset({
    "bounded", "shallow", "missing_parent", "parse_gap", "ambiguous", "unmatched",
    "kind_changed", "side_parent_origin_unresolved", "merged_from_side_parent",
})
_ACCEPTED_METHODS = frozenset({
    "structural_locator", "exact_own", "exact_body", "exact_subtree", "exact_blob",
})
_MATERIAL_FLAGS = frozenset({
    "added", "removed", "renamed", "moved", "signature_changed", "body_changed",
    "own_content_changed",
})
_EVENT_FLAGS = _MATERIAL_FLAGS | frozenset({
    "cosmetic", "descendant_changed", "lineage_gap", "observed",
    "representation_unknown", "mode_changed",
})


class IndexContractError(ValueError):
    """A typed validation or integrity failure in the index contract."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise IndexContractError("invalid_record", message)


def _uint64(value: int) -> None:
    _require(type(value) is int and 0 <= value < 1 << 64, "expected uint64, excluding bool")


@lru_cache(maxsize=8192)
def _short_utf8(value: str) -> bytes:
    return value.encode("utf-8", errors="strict")


def _text(value: str, *, nonempty: bool = True) -> bytes:
    _require(type(value) is str, "expected strict UTF-8 text")
    _require(not nonempty or bool(value), "text must not be empty")
    try:
        return _short_utf8(value) if len(value) <= 128 else value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as error:
        raise IndexContractError("invalid_record", "text is not strict UTF-8") from error


def _digest(value: bytes) -> None:
    _require(type(value) is bytes and len(value) == 32, "expected a 32-byte digest")


def _tuple(value: tuple[object, ...]) -> None:
    _require(type(value) is tuple, "expected an immutable tuple")


def _identifier(value: str, prefixes: tuple[str, ...]) -> None:
    _text(value)
    match = _ID_PATTERN.fullmatch(value)
    _require(match is not None and match.group(1) in prefixes, "invalid typed content identifier")


def _path(value: bytes) -> None:
    _require(type(value) is bytes, "Git paths must be raw bytes")
    _require(b"\0" not in value, "Git paths cannot contain NUL")
    _require(
        all(component not in (b"", b".", b"..") for component in value.split(b"/")),
        "Git paths must be relative with nonempty, non-dot components",
    )


@lru_cache(maxsize=8192)
def _encode_short_text(value: str) -> bytes:
    encoded = _text(value, nonempty=False)
    return b"\x01t" + len(encoded).to_bytes(8, "big") + encoded


def _encode(value: CanonicalValue, depth: int) -> bytes:
    if value is None:
        return b"\x00"
    value_type = type(value)
    if value_type is bytes:
        return b"\x01b" + len(value).to_bytes(8, "big") + value
    if value_type is str:
        if len(value) <= 128:
            return _encode_short_text(value)
        encoded = _text(value, nonempty=False)
        return b"\x01t" + len(encoded).to_bytes(8, "big") + encoded
    if value_type is int:
        _uint64(value)
        return b"\x01u" + value.to_bytes(8, "big")
    if value_type is tuple:
        _require(depth < 64, "canonical tuples exceed maximum depth 64")
        next_depth = depth + 1
        parts: list[bytes] = []
        encode_short = _encode_short_text
        for item in value:
            if type(item) is str and len(item) <= 128:
                parts.append(encode_short(item))
            else:
                parts.append(_encode(item, next_depth))
        return b"\x01l" + len(value).to_bytes(8, "big") + b"".join(parts)
    raise IndexContractError("invalid_record", "unsupported canonical value type")


def canonical_encode(domain: str, fields: tuple[CanonicalValue, ...]) -> bytes:
    """Encode domain, format version 1, and a typed tuple, without normalization."""
    encoded_domain = _text(domain)
    _require(encoded_domain.isascii() and len(encoded_domain) <= 64, "domain must be 1-64 ASCII bytes")
    _tuple(fields)
    return (len(encoded_domain).to_bytes(8, "big") + encoded_domain
            + (1).to_bytes(8, "big") + _encode(fields, 0))


_COMPRESSED_MAGIC = b"GZ1\x00"
_UNPACK_U64 = struct.Struct(">Q").unpack_from
_REPR_PREFIX = (
    len(b"representation").to_bytes(8, "big")
    + b"representation"
    + (1).to_bytes(8, "big")
    + b"\x01l"
    + (1).to_bytes(8, "big")
)
_VER1_HEADER = len(b"ver1").to_bytes(8, "big") + b"ver1" + (1).to_bytes(8, "big") + b"\x01l" + (8).to_bytes(8, "big")
_REPR_META_STRUCT = struct.Struct(">11IB")
_NONE_U32 = 0xFFFFFFFF


def encode_version_with_meta(version: "EntityVersion") -> tuple[bytes, bytes]:
    """Encode an EntityVersion to canonical ver1 bytes and its 45-byte O(1) repr_meta index."""
    p_fp = _encode(version.parse_fingerprint, 1)
    lang_bytes = _text(version.language, nonempty=False)
    p_lang = b"\x01t" + len(lang_bytes).to_bytes(8, "big") + lang_bytes
    p_kind = _encode(version.kind, 1)
    p_sd = _encode(version.source_digest, 1)
    p_own = _encode(version.own, 1)
    p_sig = _encode(version.signature, 1)
    p_body = _encode(version.body, 1)
    p_sub = _encode(version.subtree, 1)
    pos = len(_VER1_HEADER) + len(p_fp)
    lang_s = pos + 10
    lang_e = lang_s + len(lang_bytes)
    pos += len(p_lang) + len(p_kind) + len(p_sd)
    own_s = pos
    pos += len(p_own)
    own_e = pos
    own_c = _NONE_U32 if version.own is None else len(version.own)
    pos += len(p_sig)
    sig_none = 1 if version.signature is None else 0
    body_s = pos
    pos += len(p_body)
    body_e = pos
    body_c = _NONE_U32 if version.body is None else len(version.body)
    sub_s = pos
    pos += len(p_sub)
    sub_e = pos
    sub_c = _NONE_U32 if version.subtree is None else len(version.subtree)
    if pos >= _NONE_U32:
        raise IndexContractError("invalid_record", "ver1 payload exceeds uint32 offset range")
    payload = _VER1_HEADER + p_fp + p_lang + p_kind + p_sd + p_own + p_sig + p_body + p_sub
    repr_meta = _REPR_META_STRUCT.pack(
        lang_s, lang_e, own_s, own_e, own_c, body_s, body_e, body_c, sub_s, sub_e, sub_c, sig_none,
    )
    return payload, repr_meta


def _decode_value(data: bytes, offset: int, depth: int) -> tuple[CanonicalValue, int]:
    total = len(data)
    if offset >= total:
        raise ValueError("truncated canonical payload")
    tag = data[offset]
    if tag == 0:
        return None, offset + 1
    if tag != 1 or offset + 2 > total:
        raise ValueError("invalid canonical value tag")
    kind = data[offset + 1]
    pos = offset + 2
    unpack_u64 = _UNPACK_U64
    if kind == 117:  # b'u' uint64
        if pos + 8 > total:
            raise ValueError("truncated canonical uint64")
        return unpack_u64(data, pos)[0], pos + 8
    if kind == 98:  # b'b' bytes
        if pos + 8 > total:
            raise ValueError("truncated canonical bytes length")
        length = unpack_u64(data, pos)[0]
        pos += 8
        end = pos + length
        if end > total:
            raise ValueError("truncated canonical bytes payload")
        return data[pos:end], end
    if kind == 116:  # b't' utf-8 text
        if pos + 8 > total:
            raise ValueError("truncated canonical text length")
        length = unpack_u64(data, pos)[0]
        pos += 8
        end = pos + length
        if end > total:
            raise ValueError("truncated canonical text payload")
        try:
            return data[pos:end].decode("utf-8", errors="strict"), end
        except UnicodeDecodeError as error:
            raise ValueError("canonical text is not strict UTF-8") from error
    if kind == 108:  # b'l' tuple
        if depth >= 64:
            raise ValueError("canonical tuple exceeds maximum depth 64")
        if pos + 8 > total:
            raise ValueError("truncated canonical tuple length")
        count = unpack_u64(data, pos)[0]
        pos += 8
        items: list[CanonicalValue] = []
        append = items.append
        next_depth = depth + 1
        for _ in range(count):
            if pos + 10 <= total and data[pos] == 1 and data[pos + 1] == 116:
                length = unpack_u64(data, pos + 2)[0]
                start = pos + 10
                end = start + length
                if end > total:
                    raise ValueError("truncated canonical text payload")
                try:
                    append(data[start:end].decode("utf-8", errors="strict"))
                except UnicodeDecodeError as error:
                    raise ValueError("canonical text is not strict UTF-8") from error
                pos = end
            else:
                item, pos = _decode_value(data, pos, next_depth)
                append(item)
        return tuple(items), pos
    raise ValueError(f"unknown canonical value kind: {kind!r}")


def canonical_decode(payload: bytes) -> tuple[str, tuple[CanonicalValue, ...]]:
    """Decode a canonical_encode payload back into (domain, fields) without loss."""
    if type(payload) is not bytes:
        raise ValueError("canonical payload must be bytes")
    total = len(payload)
    if total < 17:
        raise ValueError("canonical payload is too short")
    domain_len = _UNPACK_U64(payload, 0)[0]
    if not 1 <= domain_len <= 64 or 8 + domain_len + 8 > total:
        raise ValueError("invalid canonical domain length")
    domain_bytes = payload[8:8 + domain_len]
    if not domain_bytes.isascii():
        raise ValueError("canonical domain must be ASCII")
    domain = domain_bytes.decode("ascii")
    version_pos = 8 + domain_len
    version = _UNPACK_U64(payload, version_pos)[0]
    if version != 1:
        raise ValueError(f"unsupported canonical format version: {version}")
    value, end = _decode_value(payload, version_pos + 8, 0)
    if end != total:
        raise ValueError("trailing bytes in canonical payload")
    if type(value) is not tuple:
        raise ValueError("canonical payload root must be a tuple")
    return domain, value


def _skip_ver1_str_tuple(raw: bytes, pos: int, total: int) -> tuple[int, int, int | None, int]:
    """Advance past an optional tuple[str, ...] in a ver1 payload without decoding tokens.

    Returns (start, end, count_or_None, next_pos).
    """
    if pos >= total:
        raise ValueError("truncated ver1 payload")
    tag = raw[pos]
    if tag == 0:
        return pos, pos + 1, None, pos + 1
    if tag != 1 or pos + 10 > total or raw[pos + 1] != 108:
        raise ValueError("expected tuple or None in ver1 representation")
    start = pos
    unpack_u64 = _UNPACK_U64
    count = unpack_u64(raw, pos + 2)[0]
    pos += 10
    for _ in range(count):
        if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
            raise ValueError("expected text token in ver1 representation")
        pos += 10 + unpack_u64(raw, pos + 2)[0]
        if pos > total:
            raise ValueError("truncated text token in ver1 representation")
    return start, pos, count, pos


def validate_version_payload(
    stored: bytes,
    expected_id: str,
    expected_repr_meta: bytes | None = None,
) -> tuple[bytes, str, str, bytes]:
    """Cryptographically and structurally verify a stored ver1 payload without allocating tokens.

    Proves: (1) decompress_payload(stored) hashes to expected_id under domain 'ver1',
    (2) exact canonical ver1 framing (no trailing bytes, canonical tags),
    (3) 32-byte parse_fingerprint & source_digest, nonempty strict UTF-8 language & kind,
    (4) all 4 optional token tuples contain only strict UTF-8 text elements,
    (5) optional repr_meta agrees with exact byte offsets and counts.
    Returns (parse_fingerprint, language, kind, source_digest).
    """
    raw = decompress_payload(stored)
    if content_id_from_payload("ver1", raw) != expected_id:
        raise ValueError("version id disagrees with canonical payload")
    total = len(raw)
    if not raw.startswith(_VER1_HEADER):
        raise ValueError("invalid ver1 canonical payload header")
    pos = len(_VER1_HEADER)
    unpack_u64 = _UNPACK_U64
    # Field 0: parse_fingerprint (32 bytes)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 98:
        raise ValueError("expected parse_fingerprint bytes in ver1")
    fp_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if fp_len != 32 or pos + 32 > total:
        raise ValueError("invalid parse_fingerprint length in ver1")
    parse_fp = raw[pos:pos + 32]
    pos += 32
    # Field 1: language (nonempty strict UTF-8 text)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
        raise ValueError("expected language text in ver1")
    lang_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    lang_s = pos
    if lang_len == 0 or pos + lang_len > total:
        raise ValueError("invalid language text in ver1")
    lang_e = pos + lang_len
    try:
        language = raw[lang_s:lang_e].decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("ver1 language is not strict UTF-8") from error
    pos = lang_e
    # Field 2: kind (nonempty strict UTF-8 text)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
        raise ValueError("expected kind text in ver1")
    kind_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if kind_len == 0 or pos + kind_len > total:
        raise ValueError("invalid kind text in ver1")
    try:
        kind = raw[pos:pos + kind_len].decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("ver1 kind is not strict UTF-8") from error
    pos += kind_len
    # Field 3: source_digest (32 bytes)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 98:
        raise ValueError("expected source_digest bytes in ver1")
    sd_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if sd_len != 32 or pos + 32 > total:
        raise ValueError("invalid source_digest length in ver1")
    source_digest = raw[pos:pos + 32]
    pos += 32
    # Fields 4..7: own, signature, body, subtree (each None or tuple[strict UTF-8 str, ...])
    spans: list[tuple[int, int, int]] = []
    for _ in range(4):
        if pos >= total:
            raise ValueError("truncated ver1 payload")
        field_start = pos
        tag = raw[pos]
        if tag == 0:
            pos += 1
            spans.append((field_start, pos, _NONE_U32))
            continue
        if tag != 1 or pos + 10 > total or raw[pos + 1] != 108:
            raise ValueError("expected tuple or None in ver1 representation")
        count = unpack_u64(raw, pos + 2)[0]
        pos += 10
        start = pos
        for _ in range(count):
            if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
                raise ValueError("expected text token in ver1 representation")
            pos += 10 + unpack_u64(raw, pos + 2)[0]
            if pos > total:
                raise ValueError("truncated text token in ver1 representation")
        # Every byte <= 0x7F in the token stream proves every token is strict UTF-8
        # in one C-speed scan; only validate individual tokens if a high byte appears.
        if not raw[start:pos].isascii():
            scan = start
            for _ in range(count):
                tok_len = unpack_u64(raw, scan + 2)[0]
                tok_start = scan + 10
                scan = tok_start + tok_len
                tok_bytes = raw[tok_start:scan]
                if not tok_bytes.isascii():
                    try:
                        tok_bytes.decode("utf-8", errors="strict")
                    except UnicodeDecodeError as error:
                        raise ValueError("ver1 token is not strict UTF-8") from error
        spans.append((field_start, pos, count))
    if pos != total:
        raise ValueError("trailing bytes in ver1 canonical payload")
    if expected_repr_meta is not None:
        own_s, own_e, own_c = spans[0]
        sig_none = 1 if spans[1][2] == _NONE_U32 else 0
        body_s, body_e, body_c = spans[2]
        sub_s, sub_e, sub_c = spans[3]
        actual_meta = _REPR_META_STRUCT.pack(
            lang_s, lang_e, own_s, own_e, own_c, body_s, body_e, body_c, sub_s, sub_e, sub_c, sig_none,
        )
        if actual_meta != expected_repr_meta:
            raise ValueError("version repr_meta disagrees with canonical payload")
    return parse_fp, language, kind, source_digest


def extract_version_header(raw: bytes) -> tuple[bytes, str, str]:
    """Extract (parse_fingerprint, language, kind) from raw ver1 canonical bytes without decoding tokens."""
    total = len(raw)
    if not raw.startswith(_VER1_HEADER):
        raise ValueError("invalid ver1 canonical payload header")
    pos = len(_VER1_HEADER)
    unpack_u64 = _UNPACK_U64
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 98:
        raise ValueError("expected parse_fingerprint bytes in ver1")
    fp_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if pos + fp_len > total:
        raise ValueError("truncated parse_fingerprint in ver1")
    parse_fp = raw[pos:pos + fp_len]
    pos += fp_len
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
        raise ValueError("expected language text in ver1")
    lang_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if pos + lang_len > total:
        raise ValueError("truncated language text in ver1")
    try:
        language = raw[pos:pos + lang_len].decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("ver1 language is not strict UTF-8") from error
    pos += lang_len
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
        raise ValueError("expected kind text in ver1")
    kind_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if pos + kind_len > total:
        raise ValueError("truncated kind text in ver1")
    try:
        kind = raw[pos:pos + kind_len].decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("ver1 kind is not strict UTF-8") from error
    return parse_fp, language, kind


def extract_version_representations(
    stored: bytes,
    repr_meta: bytes | None = None,
) -> tuple[str, bytes | None, int | None, bytes | None, int | None, bytes | None, int | None, int]:
    """Extract (language, own_payload, own_count, body_payload, body_count, subtree_payload, subtree_count, sig_none)
    directly from a stored ver1 payload without decoding or re-encoding individual tokens.

    When repr_meta (45-byte offset table) is supplied, slices in O(1) without scanning tokens.
    Each returned payload is byte-for-byte identical to canonical_encode('representation', (tokens,)).
    """
    raw = decompress_payload(stored)
    total = len(raw)
    if repr_meta is not None:
        if type(repr_meta) is not bytes or len(repr_meta) != 45:
            raise ValueError("invalid version repr_meta")
        (
            lang_s, lang_e,
            own_s, own_e, own_c_raw,
            body_s, body_e, body_c_raw,
            sub_s, sub_e, sub_c_raw,
            sig_none,
        ) = _REPR_META_STRUCT.unpack(repr_meta)
        if not (
            0 <= lang_s < lang_e <= own_s < own_e <= body_s < body_e <= sub_s < sub_e == total
            and sig_none in (0, 1)
        ):
            raise ValueError("version repr_meta offsets out of bounds")
        try:
            language = raw[lang_s:lang_e].decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise ValueError("ver1 language is not strict UTF-8") from error
        prefix = _REPR_PREFIX
        if own_c_raw == _NONE_U32:
            own_p, own_c = None, None
        else:
            own_p, own_c = prefix + raw[own_s:own_e], own_c_raw
        if body_c_raw == _NONE_U32:
            body_p, body_c = None, None
        else:
            body_p, body_c = prefix + raw[body_s:body_e], body_c_raw
        if sub_c_raw == _NONE_U32:
            sub_p, sub_c = None, None
        else:
            sub_p, sub_c = prefix + raw[sub_s:sub_e], sub_c_raw
        return language, own_p, own_c, body_p, body_c, sub_p, sub_c, sig_none
    if not raw.startswith(_VER1_HEADER):
        raise ValueError("invalid ver1 canonical payload header")
    pos = len(_VER1_HEADER)
    unpack_u64 = _UNPACK_U64
    # Field 0: parse_fingerprint (bytes)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 98:
        raise ValueError("expected parse_fingerprint bytes in ver1")
    pos += 10 + unpack_u64(raw, pos + 2)[0]
    # Field 1: language (text)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
        raise ValueError("expected language text in ver1")
    lang_len = unpack_u64(raw, pos + 2)[0]
    pos += 10
    if pos + lang_len > total:
        raise ValueError("truncated language text in ver1")
    try:
        language = raw[pos:pos + lang_len].decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("ver1 language is not strict UTF-8") from error
    pos += lang_len
    # Field 2: kind (text)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 116:
        raise ValueError("expected kind text in ver1")
    pos += 10 + unpack_u64(raw, pos + 2)[0]
    # Field 3: source_digest (bytes)
    if pos + 10 > total or raw[pos] != 1 or raw[pos + 1] != 98:
        raise ValueError("expected source_digest bytes in ver1")
    pos += 10 + unpack_u64(raw, pos + 2)[0]
    if pos > total:
        raise ValueError("truncated ver1 header fields")
    # Field 4: own
    own_s, own_e, own_c, pos = _skip_ver1_str_tuple(raw, pos, total)
    # Field 5: signature
    _, _, sig_c, pos = _skip_ver1_str_tuple(raw, pos, total)
    # Field 6: body
    body_s, body_e, body_c, pos = _skip_ver1_str_tuple(raw, pos, total)
    # Field 7: subtree
    sub_s, sub_e, sub_c, pos = _skip_ver1_str_tuple(raw, pos, total)
    if pos != total:
        raise ValueError("trailing bytes in ver1 payload")
    prefix = _REPR_PREFIX
    own_p = None if own_c is None else prefix + raw[own_s:own_e]
    body_p = None if body_c is None else prefix + raw[body_s:body_e]
    sub_p = None if sub_c is None else prefix + raw[sub_s:sub_e]
    return language, own_p, own_c, body_p, body_c, sub_p, sub_c, int(sig_c is None)


def decode_representation_tokens(payload: bytes) -> tuple[str, ...]:
    """Fast-decode a canonical_encode('representation', (tokens,)) payload into tuple[str, ...]."""
    if not payload.startswith(_REPR_PREFIX):
        raise ValueError("invalid representation payload header")
    pos = len(_REPR_PREFIX)
    total = len(payload)
    if pos + 10 > total or payload[pos] != 1 or payload[pos + 1] != 108:
        raise ValueError("expected token tuple in representation payload")
    unpack_u64 = _UNPACK_U64
    count = unpack_u64(payload, pos + 2)[0]
    pos += 10
    tokens: list[str] = []
    append = tokens.append
    for _ in range(count):
        if pos + 10 > total or payload[pos] != 1 or payload[pos + 1] != 116:
            raise ValueError("expected text token in representation payload")
        tlen = unpack_u64(payload, pos + 2)[0]
        start = pos + 10
        end = start + tlen
        if end > total:
            raise ValueError("truncated text token in representation payload")
        try:
            append(payload[start:end].decode("utf-8", errors="strict"))
        except UnicodeDecodeError as error:
            raise ValueError("representation token is not strict UTF-8") from error
        pos = end
    if pos != total:
        raise ValueError("trailing bytes in representation payload")
    return tuple(tokens)


def extract_representation_shingles(payload: bytes, width: int) -> frozenset[bytes]:
    """Build exact canonical byte-slice k-shingles from a representation payload without str allocation."""
    if not payload.startswith(_REPR_PREFIX):
        raise ValueError("invalid representation payload header")
    pos = len(_REPR_PREFIX)
    total = len(payload)
    if pos + 10 > total or payload[pos] != 1 or payload[pos + 1] != 108:
        raise ValueError("expected token tuple in representation payload")
    unpack_u64 = _UNPACK_U64
    count = unpack_u64(payload, pos + 2)[0]
    pos += 10
    all_ascii = payload[pos:].isascii()
    offsets: list[int] = [pos]
    append = offsets.append
    for _ in range(count):
        if pos + 10 > total or payload[pos] != 1 or payload[pos + 1] != 116:
            raise ValueError("expected text token in representation payload")
        tlen = unpack_u64(payload, pos + 2)[0]
        start = pos + 10
        end = start + tlen
        if end > total:
            raise ValueError("truncated text token in representation payload")
        if not all_ascii:
            chunk = payload[start:end]
            if not chunk.isascii():
                try:
                    chunk.decode("utf-8", errors="strict")
                except UnicodeDecodeError as error:
                    raise ValueError("representation token is not strict UTF-8") from error
        pos = end
        append(pos)
    if pos != total:
        raise ValueError("trailing bytes in representation payload")
    if count < width:
        return frozenset()
    return frozenset(payload[offsets[i]:offsets[i + width]] for i in range(count - width + 1))


def compress_payload(payload: bytes) -> bytes:
    """Compress canonical payload bytes using a disjoint GZ1 envelope when smaller."""
    if len(payload) < 64:
        return payload
    compressed = _COMPRESSED_MAGIC + zlib.compress(payload, level=6)
    return compressed if len(compressed) < len(payload) else payload


def decompress_payload(stored: bytes) -> bytes:
    """Recover raw canonical_encode bytes from a stored (optionally GZ1-compressed) blob."""
    if type(stored) is not bytes:
        raise ValueError("stored payload must be bytes")
    if stored[:4] == _COMPRESSED_MAGIC:
        try:
            raw = zlib.decompress(stored[4:])
        except zlib.error as error:
            raise ValueError(f"corrupt compressed canonical payload: {error}") from error
        if not raw or raw[0] != 0:
            raise ValueError("decompressed canonical payload has invalid header")
        return raw
    return stored


def decode_stored_fields(stored: bytes, expected_domain: str) -> tuple[bytes, tuple[CanonicalValue, ...]]:
    """Decompress and decode a stored canonical payload, verifying its domain tag."""
    raw = decompress_payload(stored)
    domain, fields = canonical_decode(raw)
    if domain != expected_domain:
        raise ValueError(f"expected canonical domain {expected_domain!r}, got {domain!r}")
    return raw, fields


def content_id_from_payload(domain: str, payload: bytes) -> str:
    """Derive a domain-separated BLAKE2b-256 identifier from an already-encoded canonical payload."""
    _text(domain)
    _require(domain in _DOMAINS, "unsupported content identifier domain")
    return domain + "_" + blake2b(payload, digest_size=32).hexdigest()


def content_id(domain: str, fields: tuple[CanonicalValue, ...]) -> str:
    """Return a full, domain-separated BLAKE2b-256 identifier."""
    _text(domain)
    _require(domain in _DOMAINS, "unsupported content identifier domain")
    return domain + "_" + blake2b(canonical_encode(domain, fields), digest_size=32).hexdigest()


def require_same_payload(existing: bytes, incoming: bytes) -> None:
    """Refuse unequal canonical payloads sharing a digest key."""
    _require(type(existing) is bytes and type(incoming) is bytes, "payloads must be bytes")
    if existing != incoming:
        raise IndexContractError("digest_collision", "different payloads share a content identifier")


def _representation(value: tuple[str, ...] | None) -> None:
    if value is not None:
        _tuple(value)
        if not value:
            return
        try:
            "".join(value).encode("utf-8", errors="strict")
        except TypeError as error:
            raise IndexContractError("invalid_record", "expected strict UTF-8 text") from error
        except UnicodeEncodeError as error:
            raise IndexContractError("invalid_record", "text is not strict UTF-8") from error
        if any(type(token) is not str for token in value):
            raise IndexContractError("invalid_record", "expected strict UTF-8 text")


def _named_pairs(values: tuple[tuple[str, CanonicalValue], ...], *, integers: bool = False) -> None:
    """Validate sorted unique ASCII keys and values at their record nesting depth."""
    _tuple(values)
    previous = ""
    for pair in values:
        _tuple(pair)
        _require(len(pair) == 2, "named entries must be pairs")
        key, value = pair
        _text(key)
        _require(_KEY_PATTERN.fullmatch(key) is not None, "expected a stable ASCII key")
        _require(key > previous, "named pairs must have sorted unique keys")
        if integers:
            _uint64(value)
        else:
            _encode(value, 3)
        previous = key


class ParseStatus(str, Enum):
    """Outcomes determined only from available source bytes and parse policy."""

    COMPLETE = "complete"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    UNSUPPORTED_ENCODING = "unsupported_encoding"
    PARSE_ERROR = "parse_error"
    OVERSIZED = "oversized"
    DEFINITION_LIMIT = "definition_limit"
    REPRESENTATION_LIMIT = "representation_limit"


#: Deliberate exclusions: a file the parse policy will never cover. A LICENSE
#: has no grammar and never will, so this is a settled answer about that file,
#: not an absence of one.
EXCLUDED_EXTRACTION = ("unsupported_language", "non_source_object")

#: Extraction outcomes that cannot break entity continuity. Everything else --
#: parse errors, missing objects, oversized files, definition and representation
#: limits -- means evidence really is missing, and an entity may be reported as
#: removed and added rather than changed.
SETTLED_EXTRACTION = (ParseStatus.COMPLETE.value, "removed") + EXCLUDED_EXTRACTION

#: Categories recording work deferred by policy rather than evidence missing.
#: Cached parses are reused without rechecking every old object's availability;
#: `source()` verifies bytes on demand, so this cannot orphan a lineage.
DEFERRED_COVERAGE = ("source_availability",)


def _quoted(values) -> str:
    return ", ".join(f"'{value}'" for value in values)


#: True for a `coverage` row that can actually cost a reader entity continuity.
#:
#: Deliberately narrower than `UNCOVERED_SQL`. Both numbers are real and they
#: answer different questions: "is every file in this tree indexed" is not the
#: same as "could this index report an edit as a delete plus an add". Indexing
#: gita itself produced 27 uncovered records -- 15 unsupported files, 10
#: unchecked cached sources and 2 real omissions -- and reporting all 27 as gaps
#: told the reader to rebuild an index that could never improve.
GAP_SQL = (
    "(CASE WHEN category = 'extraction' "
    f"THEN reason NOT IN ({_quoted(SETTLED_EXTRACTION)}) "
    f"WHEN category IN ({_quoted(DEFERRED_COVERAGE)}) THEN 0 ELSE 1 END)"
)

#: True for a `coverage` row meaning some part of the tree is not indexed.
#:
#: This is what `status` reports, and an unsupported file belongs in it: the
#: index genuinely does not cover that file. It just cannot break a lineage,
#: which is why matching ignores it and `GAP_SQL` excludes it.
UNCOVERED_SQL = (
    f"(category != 'extraction' OR reason NOT IN ({_quoted((ParseStatus.COMPLETE.value, 'removed'))}))"
)

#: True for a `coverage` row that records a deliberate exclusion.
EXCLUDED_SQL = (
    f"(category = 'extraction' AND reason IN ({_quoted(EXCLUDED_EXTRACTION)}))"
)


class LinkStatus(str, Enum):
    """Stable decision statuses; only accepted links establish continuity."""
    ACCEPTED = "accepted"
    CANDIDATE = "candidate"
    REJECTED = "rejected"
    AMBIGUOUS = "ambiguous"


class LifeCycle(str, Enum):
    """Evidence-qualified historical presence, distinct from parse outcomes."""

    PRESENT = "present"
    REMOVED = "removed"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class GitOid:
    """An object-format-qualified raw Git digest."""

    object_format: str
    digest: bytes

    def __post_init__(self) -> None:
        _text(self.object_format)
        _require(self.object_format in ("sha1", "sha256"), "unsupported Git object format")
        size = 20 if self.object_format == "sha1" else 32
        _require(type(self.digest) is bytes and len(self.digest) == size, "invalid Git digest length or type")

    @classmethod
    def from_hex(cls, object_format: str, text: str) -> GitOid:
        """Accept exact-length hexadecimal text, including uppercase, without whitespace."""
        _text(object_format)
        _require(object_format in ("sha1", "sha256"), "unsupported Git object format")
        _text(text)
        size = 40 if object_format == "sha1" else 64
        _require(len(text) == size and re.fullmatch(r"[0-9a-fA-F]+", text) is not None, "invalid Git hex digest")
        return cls(object_format, bytes.fromhex(text))

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.object_format, self.digest)


def _oids(*values: GitOid) -> None:
    _require(all(type(value) is GitOid for value in values), "expected GitOid records")
    _require(len({value.object_format for value in values}) <= 1, "Git object formats must agree")


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """Half-open original byte bounds and inclusive 1-based display lines."""

    start_byte: int
    end_byte: int
    start_line: int
    end_line: int

    def __post_init__(self) -> None:
        for value in (self.start_byte, self.end_byte, self.start_line, self.end_line):
            _uint64(value)
        _require(self.end_byte >= self.start_byte, "byte bounds are reversed")
        _require(1 <= self.start_line <= self.end_line, "invalid display line bounds")
        _require(self.start_byte != self.end_byte or self.start_line == self.end_line,
                 "empty spans must end on their start line")

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.start_byte, self.end_byte, self.start_line, self.end_line)


@dataclass(frozen=True)
class EntityVersion:
    """Location-free source digest and normalized text tokens; None means unavailable."""

    parse_fingerprint: bytes
    language: str
    kind: str
    source_digest: bytes
    own: tuple[str, ...] | None
    signature: tuple[str, ...] | None
    body: tuple[str, ...] | None
    subtree: tuple[str, ...] | None

    def __post_init__(self) -> None:
        _digest(self.parse_fingerprint)
        _text(self.language)
        _text(self.kind)
        _digest(self.source_digest)
        for value in (self.own, self.signature, self.body, self.subtree):
            _representation(value)

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.parse_fingerprint, self.language, self.kind, self.source_digest,
                self.own, self.signature, self.body, self.subtree)

    @property
    def id(self) -> str:
        current = self.fields()
        cached = self.__dict__.get("_identity_cache")
        if cached is None or cached[0] != current:
            cached = (current, content_id("ver1", current))
            object.__setattr__(self, "_identity_cache", cached)
        return cached[1]


@dataclass(frozen=True, slots=True)
class EntityDefinition:
    """A parse-local definition with literal name components and byte-based identity."""

    parse_id: str
    version_id: str
    span: SourceSpan
    kind: str
    names: tuple[str, ...]
    parent_id: str | None
    discriminator: tuple[int, ...]
    synthetic_root: bool = False

    def __post_init__(self) -> None:
        _identifier(self.parse_id, ("par1",))
        _identifier(self.version_id, ("ver1",))
        _require(type(self.span) is SourceSpan, "expected SourceSpan")
        _text(self.kind)
        _tuple(self.names)
        _require(bool(self.names), "names must contain at least one component")
        for name in self.names:
            _text(name)
        if self.parent_id is not None:
            _identifier(self.parent_id, ("def1",))
        _require(type(self.synthetic_root) is bool, "synthetic_root must be bool")
        _require(not self.synthetic_root or self.parent_id is None,
                 "synthetic roots cannot have a parent")
        _tuple(self.discriminator)
        for ordinal in self.discriminator:
            _uint64(ordinal)

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.parse_id, self.version_id, self.span.start_byte, self.span.end_byte,
                self.kind, self.names, self.parent_id, self.discriminator)

    @property
    def id(self) -> str:
        return content_id("def1", self.fields())


@dataclass(frozen=True, slots=True)
class ParseResult:
    """Complete definitions or unknown children, addressed by a parse cache key."""

    parse_fingerprint: bytes
    blob: GitOid
    path: bytes
    language: str | None
    status: ParseStatus
    byte_length: int
    definitions: tuple[EntityDefinition, ...]
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _digest(self.parse_fingerprint)
        _oids(self.blob)
        _path(self.path)
        _require(type(self.status) is ParseStatus, "expected ParseStatus")
        _uint64(self.byte_length)
        _tuple(self.definitions)
        _tuple(self.diagnostics)
        for diagnostic in self.diagnostics:
            _text(diagnostic)
        if self.language is not None:
            _text(self.language)
        if self.complete:
            _require(self.language is not None, "complete parses require a language")
        else:
            _require(not self.definitions, "incomplete parses cannot publish definitions")
            _require(bool(self.diagnostics), "incomplete parses require diagnostics")

        parse_id = self.id
        definitions_by_id: dict[str, EntityDefinition] = {}
        for definition in self.definitions:
            _require(type(definition) is EntityDefinition, "expected EntityDefinition")
            _require(definition.parse_id == parse_id, "definition belongs to another parse")
            _require(definition.span.end_byte <= self.byte_length, "definition exceeds source length")
            definition_id = definition.id
            _require(definition_id not in definitions_by_id, "duplicate definition identifier")
            definitions_by_id[definition_id] = definition
        for definition in self.definitions:
            if definition.parent_id is None:
                continue
            _require(definition.parent_id in definitions_by_id, "definition parent is missing")
            parent = definitions_by_id[definition.parent_id]
            _require(
                parent.span.start_byte <= definition.span.start_byte
                and definition.span.end_byte <= parent.span.end_byte
                and parent.span.start_line <= definition.span.start_line
                and definition.span.end_line <= parent.span.end_line,
                "parent must enclose child byte and line bounds",
            )

    def key_fields(self) -> tuple[CanonicalValue, ...]:
        """Return only parse identity: fingerprint, qualified blob, and literal path."""
        return (self.parse_fingerprint, self.blob.fields(), self.path)

    def fields(self) -> tuple[CanonicalValue, ...]:
        """Return the full collision-check payload, including outcome and display lines."""
        definitions = tuple(
            (definition.parse_id, definition.version_id, definition.span.fields(),
             definition.kind, definition.names, definition.parent_id, definition.discriminator,
             int(definition.synthetic_root))
            for definition in self.definitions
        )
        return self.key_fields() + (
            self.language, self.status.value, self.byte_length, definitions, self.diagnostics,
        )

    @property
    def id(self) -> str:
        """Hash key_fields(), not the source-dependent outcome in fields()."""
        return content_id("par1", self.key_fields())

    @property
    def complete(self) -> bool:
        """Whether definitions are authoritative, including an empty file."""
        return self.status is ParseStatus.COMPLETE


@dataclass(frozen=True, slots=True)
class PageCounts:
    """Exact page counts, or jointly unknown total and omitted populations."""

    total: int | None
    shown: int
    omitted: int | None

    def __post_init__(self) -> None:
        _uint64(self.shown)
        if self.total is None:
            _require(self.omitted is None, "unknown total requires unknown omitted count")
        else:
            _uint64(self.total)
            _uint64(self.omitted)
            _require(self.total == self.shown + self.omitted, "total must equal shown plus omitted")


@dataclass(frozen=True, slots=True)
class EntityOccurrence:
    """A definition situated at an exact commit and literal Git tree entry."""

    commit: GitOid
    path: bytes
    blob: GitOid
    object_type: str
    mode: int
    definition_id: str

    def __post_init__(self) -> None:
        _oids(self.commit, self.blob)
        _path(self.path)
        _text(self.object_type)
        _require(self.object_type in ("blob", "tree", "commit", "tag"), "invalid Git object type")
        _uint64(self.mode)
        _identifier(self.definition_id, ("def1",))

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.commit.fields(), self.path, self.blob.fields(), self.object_type,
                self.mode, self.definition_id)

    @property
    def id(self) -> str:
        return content_id("occ1", self.fields())


@dataclass(frozen=True, slots=True)
class IdentityContext:
    """Boundary and interpretation provenance, excluding local scope metadata."""

    anchor: GitOid
    boundary: str
    parents: tuple[GitOid, ...]
    parse_fingerprint: bytes
    match_fingerprint: bytes
    limits: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        _tuple(self.parents)
        _oids(self.anchor, *self.parents)
        _text(self.boundary)
        _require(self.boundary in _BOUNDARIES, "invalid context boundary")
        _digest(self.parse_fingerprint)
        _digest(self.match_fingerprint)
        _named_pairs(self.limits, integers=True)

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.anchor.fields(), self.boundary, tuple(parent.fields() for parent in self.parents),
                self.parse_fingerprint, self.match_fingerprint, self.limits)

    @property
    def id(self) -> str:
        return content_id("ctx1", self.fields())


@dataclass(frozen=True, slots=True)
class LineageSeed:
    """A known genesis or a separately addressed, evidence-qualified observation."""

    context_id: str
    commit: GitOid
    occurrence_id: str
    reason: str
    evidence_digest: bytes | None = None

    def __post_init__(self) -> None:
        _identifier(self.context_id, ("ctx1",))
        _oids(self.commit)
        _identifier(self.occurrence_id, ("occ1",))
        _text(self.reason)
        if self.reason in _GENESIS_REASONS:
            _require(self.evidence_digest is None, "genesis seeds cannot carry ignored evidence")
        else:
            _require(self.reason in _OBSERVED_REASONS, "invalid observed seed reason")
            _digest(self.evidence_digest)

    def fields(self) -> tuple[CanonicalValue, ...]:
        base = (self.context_id, self.commit.fields(), self.occurrence_id, self.reason)
        return base if self.reason in _GENESIS_REASONS else base + (self.evidence_digest,)

    @property
    def id(self) -> str:
        domain = "eid1" if self.reason in _GENESIS_REASONS else "oeid1"
        return content_id(domain, self.fields())


@dataclass(frozen=True, slots=True)
class LineageLink:
    """An explicit edge decision; similarity is never accepted by strict-v1."""

    context_id: str
    parent: GitOid
    commit: GitOid
    source: str
    destination: str
    status: LinkStatus
    method: str
    reason: str
    evidence: tuple[tuple[str, CanonicalValue], ...]

    def __post_init__(self) -> None:
        _identifier(self.context_id, ("ctx1",))
        _oids(self.parent, self.commit)
        _identifier(self.source, ("occ1",))
        _identifier(self.destination, ("occ1",))
        _require(type(self.status) is LinkStatus, "expected LinkStatus")
        _text(self.method)
        _require(self.method in _ACCEPTED_METHODS or self.method == "similarity", "unknown link method")
        _text(self.reason)
        _named_pairs(self.evidence)
        if self.status is LinkStatus.ACCEPTED:
            _require(self.method in _ACCEPTED_METHODS, "similarity cannot establish accepted lineage")
            _require(bool(self.evidence), "accepted links require evidence")

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.context_id, self.parent.fields(), self.commit.fields(), self.source,
                self.destination, self.status.value, self.method, self.reason, self.evidence)

    @property
    def id(self) -> str:
        return content_id("lnk1", self.fields())


@dataclass(frozen=True, slots=True)
class ChangeEvent:
    """Independent transition flags with canonical ordering and derived materiality."""

    context_id: str
    eid: str
    parent: GitOid | None
    commit: GitOid
    source: str | None
    destination: str | None
    flags: tuple[str, ...]
    decision_id: str | None

    def __post_init__(self) -> None:
        _identifier(self.context_id, ("ctx1",))
        _identifier(self.eid, ("eid1", "oeid1"))
        _oids(self.commit)
        if self.parent is not None:
            _oids(self.parent, self.commit)
        _require(self.source is not None or self.destination is not None, "events need at least one endpoint")
        for endpoint in (self.source, self.destination):
            if endpoint is not None:
                _identifier(endpoint, ("occ1",))
        if self.decision_id is not None:
            _identifier(self.decision_id, ("lnk1",))
        _tuple(self.flags)
        _require(bool(self.flags), "events need at least one flag")
        for flag in self.flags:
            _text(flag)
            _require(flag in _EVENT_FLAGS, "unknown event flag")
        _require(len(set(self.flags)) == len(self.flags), "event flags must be unique")

    def fields(self) -> tuple[CanonicalValue, ...]:
        return (self.context_id, self.eid, None if self.parent is None else self.parent.fields(),
                self.commit.fields(), self.source, self.destination, tuple(sorted(self.flags)), self.decision_id)

    @property
    def id(self) -> str:
        return content_id("evt1", self.fields())

    @property
    def material(self) -> bool:
        return any(flag in _MATERIAL_FLAGS for flag in self.flags)