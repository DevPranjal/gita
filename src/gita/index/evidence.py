"""Byte-accurate, synchronous evidence for one file, independent of legacy records.

Limits bound input, definitions, and retained token bytes, not native parse time.
Whitespace/comment normalization is not proof of behavioral equivalence (notably
for indentation). SQL has no byte adapter here; no grammar downloads are allowed.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from hashlib import blake2b, new as new_hash
from importlib.metadata import distribution

from tree_sitter import Node
import tree_sitter_language_pack as language_pack

from gita.entities import extractor, languages
from gita.entities.extractor import get_parser
from gita.entities.languages import LanguageSpec

from . import model
from .model import (
    EntityDefinition, EntityVersion, GitOid, IndexContractError, ParseResult,
    ParseStatus, SourceSpan, canonical_encode, content_id,
)


ADAPTER_VERSION = 1
PARSE_CONTRACT_VERSION = 1
EXTRACTOR_RULES_VERSION = 3
_STRING_NODES = frozenset({
    "string", "string_literal", "raw_string_literal", "char_literal", "character_literal",
    "interpreted_string_literal", "raw_string", "template_string",
    "verbatim_string_literal", "interpolated_string_expression",
    "encapsed_string", "heredoc", "nowdoc",
})
_INTERPOLATION_NODES = frozenset({"interpolation", "template_substitution"})


@dataclass(frozen=True, slots=True)
class EvidenceLimits:
    """Per-file policy limits, including the synthetic root and unique versions."""

    max_blob_bytes: int = 5 * 1024 * 1024
    max_definitions: int = 50000
    max_representation_bytes: int = 32 * 1024 * 1024

    def __post_init__(self) -> None:
        for value in (self.max_blob_bytes, self.max_definitions,
                      self.max_representation_bytes):
            if type(value) is not int or not 0 <= value < 1 << 64:
                raise IndexContractError("invalid_limits", "limits must be uint64, excluding bool")


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    """A parse result and its first-seen, unique, location-free versions."""

    result: ParseResult
    versions: tuple[EntityVersion, ...]


def _validate_limits(limits: EvidenceLimits) -> None:
    if type(limits) is not EvidenceLimits:
        raise IndexContractError("invalid_limits", "expected EvidenceLimits")


@lru_cache(maxsize=8)
def _parser_versions_cached(dist_fn: object) -> tuple[tuple[str, str], ...]:
    try:
        return tuple(
            (package_name, dist_fn(package_name).version)
            for package_name in ("tree-sitter", "tree-sitter-language-pack", "tree-sitter-c-sharp")
        )
    except Exception as error:
        raise IndexContractError("parser_unavailable", "parser policy metadata unavailable") from error


def _parser_versions() -> tuple[tuple[str, str], ...]:
    """Return semantic package versions for installed parser bindings."""
    return _parser_versions_cached(distribution)


def clear_policy_cache() -> None:
    """Clear in-process parser-version and parse-fingerprint caches."""
    _parser_versions_cached.cache_clear()
    _parse_fingerprint_cached.cache_clear()


def supported_grammars() -> tuple[str, ...]:
    """Ordered language grammar names required by the registered byte adapters."""
    return tuple(spec.name for spec in languages.SPECS)


def ensure_grammars(names: Sequence[str] | None = None) -> tuple[str, ...]:
    """Ensure required tree-sitter grammars are cached locally before spawning workers.

    No-op when every requested grammar is already present locally. Uses
    ``prefetch()`` (with ``get_parser()`` fallback) so ``downloaded_languages()``
    reflects the cached shared libraries on tree-sitter-language-pack 1.14+.
    """
    requested = tuple(dict.fromkeys(names if names is not None else supported_grammars()))
    downloaded = getattr(language_pack, "downloaded_languages", None)
    if downloaded is None:
        return ()
    present = set(downloaded())
    missing = [name for name in requested if name not in present]
    if not missing:
        return ()
    prefetch = getattr(language_pack, "prefetch", None)
    if prefetch is not None:
        prefetch(missing)
    else:
        for name in missing:
            get_parser(name)
    after = set(downloaded())
    return tuple(name for name in missing if name in after)


@lru_cache(maxsize=32)
def _parse_fingerprint_cached(
    adapter_version: int,
    parse_contract_version: int,
    extractor_rules_version: int,
    limits_tuple: tuple[int, int, int],
    parser_versions: tuple[tuple[str, str], ...],
    by_extension_entries: tuple[tuple[str, int], ...],
    transparent: tuple[str, ...],
    name_fields: tuple[str, ...],
    identifier_nodes: tuple[str, ...],
    excluded_filenames: tuple[str, ...],
    excluded_suffixes: tuple[str, ...],
    depth_pair: tuple[int, int],
) -> bytes:
    del by_extension_entries
    registry = tuple(
        (extension, spec.name, spec.extensions,
         tuple(sorted((node_type, kind.value) for node_type, kind in spec.kinds.items())),
         tuple(sorted(spec.comment_nodes)), tuple(sorted(spec.anonymous_nodes)),
         spec.body_fields, spec.name_children, tuple(sorted(spec.entity_nodes)))
        for extension, spec in sorted(languages.BY_EXTENSION.items())
    )
    fields = (
        adapter_version,
        parse_contract_version,
        extractor_rules_version,
        limits_tuple,
        registry,
        transparent,
        name_fields,
        identifier_nodes,
        excluded_filenames,
        excluded_suffixes,
        depth_pair,
        parser_versions,
    )
    return blake2b(canonical_encode("parse-policy", fields), digest_size=32).digest()


def parse_fingerprint(limits: EvidenceLimits = EvidenceLimits()) -> bytes:
    """Fingerprint semantic parse versions, extraction rules, parser packages, and limits."""
    _validate_limits(limits)
    return _parse_fingerprint_cached(
        ADAPTER_VERSION,
        PARSE_CONTRACT_VERSION,
        EXTRACTOR_RULES_VERSION,
        (limits.max_blob_bytes, limits.max_definitions, limits.max_representation_bytes),
        _parser_versions(),
        tuple((ext, id(spec)) for ext, spec in sorted(languages.BY_EXTENSION.items())),
        tuple(sorted(extractor._TRANSPARENT)),
        tuple(extractor._NAME_FIELDS),
        tuple(sorted(extractor._IDENTIFIER_NODES)),
        tuple(sorted(languages.EXCLUDED_FILENAMES)),
        tuple(languages.EXCLUDED_SUFFIXES),
        (extractor._JSON_MAX_PAIR_DEPTH, extractor._YAML_MAX_PAIR_DEPTH),
    )


def _is_excluded_path(path: bytes) -> bool:
    filename = path.rsplit(b"/", 1)[-1]
    try:
        decoded = filename.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return languages.is_excluded_path(decoded)


def _spec_for_path(path: bytes) -> LanguageSpec | None:
    if _is_excluded_path(path):
        return None
    filename = path.rsplit(b"/", 1)[-1]
    if b"." not in filename:
        return None
    try:
        extension = (b"." + filename.rsplit(b".", 1)[-1]).decode("ascii").lower()
    except UnicodeDecodeError:
        return None
    spec = languages.BY_EXTENSION.get(extension)
    return spec if spec is not None and spec.name != "sql" else None


def _text(node: Node | None, source: bytes) -> str:
    return "" if node is None else source[node.start_byte:node.end_byte].decode("utf-8").strip()


def _label(text: str) -> str:
    if len(text) >= 2 and text[0] in ("\"", "'") and text[-1] == text[0]:
        text = text[1:-1]
    return text or "<anonymous>"


def _binding_name(node: Node, source: bytes) -> str:
    parent = node.parent
    for _ in range(6):
        if parent is None:
            break
        kind = parent.type
        if kind in ("variable_declarator", "public_field_definition", "field_definition",
                    "property_signature", "var_spec", "const_spec"):
            return _label(_text(parent.child_by_field_name("name"), source))
        if kind in ("short_var_declaration", "assignment_expression"):
            return _label(_text(parent.child_by_field_name("left"), source))
        if kind == "pair":
            return _label(_text(parent.child_by_field_name("key"), source))
        if kind == "call_expression":
            callee = extractor._format_callee(
                parent.child_by_field_name("function"),
                lambda child: _text(child, source),
            )
            arguments = parent.child_by_field_name("arguments")
            if arguments is not None:
                for argument in arguments.children:
                    if argument.type in ("string", "template_string"):
                        arg = extractor._sanitize_name(_text(argument, source))
                        if arg:
                            return extractor._sanitize_name(f"{callee}({arg})")
            return extractor._sanitize_name(f"{callee}(fn)")
        if kind not in extractor._TRANSPARENT:
            break
        parent = parent.parent
    return "<anonymous>"


def _name(node: Node, spec: LanguageSpec, source: bytes) -> str:
    native = extractor._native_name(node, spec, lambda child: _text(child, source))
    if native is not None:
        return native or "<anonymous>"
    if node.type in spec.anonymous_nodes:
        return _text(node.child_by_field_name("name"), source) or _binding_name(node, source)
    if node.type == "impl_item":
        implemented = _text(node.child_by_field_name("type"), source)
        trait = _text(node.child_by_field_name("trait"), source)
        return f"{trait} for {implemented}" if trait and implemented else implemented or "<anonymous>"
    for field_name in extractor._NAME_FIELDS:
        text = _text(node.child_by_field_name(field_name), source)
        if text:
            return _label(text)
    for child in node.children:
        if child.type in spec.name_children:
            text = _text(child, source)
            if child.type in ("atx_heading", "setext_heading"):
                text = text.lstrip("#").strip()
            return _label(text)
    for child in node.children:
        if child.type in extractor._IDENTIFIER_NODES:
            return _text(child, source) or "<anonymous>"
    return "<anonymous>"


class _LimitReached(Exception):
    def __init__(self, status: ParseStatus) -> None:
        self.status = status
        super().__init__(status.value)


def _locate(root: Node, spec: LanguageSpec, maximum: int) -> list:
    """Project AST order onto entity-child positions, retaining canonical parents."""
    if maximum == 0:
        raise _LimitReached(ParseStatus.DEFINITION_LIMIT)
    located = [(root, None, ())]
    child_counts = [0]
    parent = 0
    if extractor._file_namespace(root, spec) is not None:
        if maximum < 2:
            raise _LimitReached(ParseStatus.DEFINITION_LIMIT)
        located.append((root, 0, (0,)))
        child_counts = [1, 0]
        parent = 1
    stack = [(iter(root.children), parent)]
    while stack:
        children, parent = stack[-1]
        node = next(children, None)
        if node is None:
            stack.pop()
            continue
        if node.type in spec.comment_nodes:
            continue
        if extractor._entity_kind(node, spec) is not None:
            if len(located) >= maximum:
                raise _LimitReached(ParseStatus.DEFINITION_LIMIT)
            discriminator = located[parent][2] + (child_counts[parent],)
            child_counts[parent] += 1
            located.append((node, parent, discriminator))
            parent = len(located) - 1
            child_counts.append(0)
        stack.append((iter(node.children), parent))
    return located


def _tokens(node: Node, spec: LanguageSpec, source: bytes, *,
            own: bool = False, body_ids: frozenset[int] = frozenset()) -> Iterator[tuple[str, bool]]:
    """Walk leaves and uncovered byte gaps without descending into excluded nodes."""
    stack = [(node, False, False)]
    while stack:
        current, in_body, in_literal = stack.pop()
        if isinstance(current, tuple):
            start, end = current
            text = source[start:end].decode("utf-8")
            if not in_literal:
                text = text.strip()
            if text:
                yield text, in_body
            continue
        if current.type in spec.comment_nodes:
            continue
        if own and current.id != node.id and extractor._entity_kind(current, spec) is not None:
            continue
        in_body = in_body or current.id in body_ids
        if current.type in _INTERPOLATION_NODES:
            in_literal = False
        elif current.type in _STRING_NODES:
            in_literal = True
            if not any(child.type in _INTERPOLATION_NODES for child in current.children):
                yield source[current.start_byte:current.end_byte].decode("utf-8"), in_body
                continue
        if current.child_count == 0:
            text = source[current.start_byte:current.end_byte].decode("utf-8")
            if not in_literal:
                text = text.strip()
            if text:
                yield text, in_body
            continue
        items = []
        cursor = current.start_byte
        for child in current.children:
            if cursor < child.start_byte:
                items.append(((cursor, child.start_byte), in_body, in_literal))
            items.append((child, in_body, in_literal))
            cursor = child.end_byte
        if cursor < current.end_byte:
            items.append(((cursor, current.end_byte), in_body, in_literal))
        stack.extend(reversed(items))


def _representations(node: Node, spec: LanguageSpec, source: bytes,
                     root: bool, available: int) -> tuple:
    own: list[str] = []
    signature: list[str] = []
    body: list[str] = []
    subtree: list[str] = []
    body_ids = frozenset() if root else extractor._body_nodes(node, spec)
    if not root and not body_ids and spec.name == "toml" and node.type == "pair":
        separator = next((child for child in node.children if child.type == "="), None)
        if separator is not None:
            body_ids = frozenset(child.id for child in node.named_children
                             if child.start_byte >= separator.end_byte)
    used = 0
    own_tokens = (() if root and extractor._file_namespace(node, spec) is not None else
                  _tokens(node, spec, source, own=True, body_ids=body_ids))
    for token, in_body in own_tokens:
        to_body = in_body or not body_ids
        to_signature = not root and not in_body
        used += len(token.encode("utf-8")) * (1 + int(to_body) + int(to_signature))
        if used > available:
            raise _LimitReached(ParseStatus.REPRESENTATION_LIMIT)
        own.append(token)
        if to_body:
            body.append(token)
        if to_signature:
            signature.append(token)
    for token, _ in _tokens(node, spec, source):
        used += len(token.encode("utf-8"))
        if used > available:
            raise _LimitReached(ParseStatus.REPRESENTATION_LIMIT)
        subtree.append(token)
    return tuple(own), None if root else tuple(signature), tuple(body), tuple(subtree), used


def _build(root: Node, spec: LanguageSpec, source: bytes, parse_id: str,
           fingerprint: bytes, limits: EvidenceLimits) -> tuple:
    located = _locate(root, spec, limits.max_definitions)
    definitions: list[EntityDefinition] = []
    versions: dict[str, EntityVersion] = {}
    duplicate_allowance: dict[tuple[str, bytes], int] = {}
    remaining = limits.max_representation_bytes
    for node, parent_index, discriminator in located:
        synthetic = parent_index is None
        parent = None if synthetic else definitions[parent_index]
        kind = "module" if synthetic else extractor._entity_kind(node, spec).value
        if synthetic:
            span = SourceSpan(0, len(source), 1, 1 + source[:-1].count(b"\n") if source else 1)
            names = ("<module>",)
        else:
            start_line = node.start_point[0] + 1
            end_line = node.end_point[0] + 1
            if node.end_byte > node.start_byte and node.end_point[1] == 0:
                end_line -= 1
            span = SourceSpan(node.start_byte, node.end_byte, start_line, max(start_line, end_line))
            names = (() if parent.synthetic_root else parent.names) + (_name(node, spec, source),)
        source_digest = blake2b(source[span.start_byte:span.end_byte], digest_size=32).digest()
        duplicate_key = (kind, source_digest)
        available = remaining + duplicate_allowance.get(duplicate_key, 0)
        own, signature, body, subtree, used = _representations(node, spec, source, synthetic, available)
        version = EntityVersion(fingerprint, spec.name, kind, source_digest,
                                own, signature, body, subtree)
        version_id = version.id
        existing = versions.get(version_id)
        if existing is None:
            if used > remaining:
                raise _LimitReached(ParseStatus.REPRESENTATION_LIMIT)
            remaining -= used
            versions[version_id] = version
            duplicate_allowance[duplicate_key] = max(used, duplicate_allowance.get(duplicate_key, 0))
        elif existing != version:
            raise IndexContractError("digest_collision", "different versions share an identifier")
        definitions.append(EntityDefinition(
            parse_id, version_id, span, kind, names,
            None if parent is None else parent.id, discriminator, synthetic,
        ))
    return tuple(definitions), tuple(versions.values())


def parse_evidence(source: bytes, path: bytes, object_format: str = "sha1",
                   limits: EvidenceLimits = EvidenceLimits()) -> EvidenceBundle:
    """Parse original UTF-8 bytes, publishing all definitions or an explicit unknown."""
    return _parse_evidence(source, path, object_format, limits)


def _parse_evidence(source: bytes, path: bytes, object_format: str,
                    limits: EvidenceLimits, fingerprint: bytes | None = None) -> EvidenceBundle:
    if type(source) is not bytes:
        raise IndexContractError("invalid_source", "source must be bytes")
    model._path(path)
    if type(object_format) is not str or object_format not in ("sha1", "sha256"):
        raise IndexContractError("invalid_object_format", "expected sha1 or sha256")
    _validate_limits(limits)
    if fingerprint is None:
        fingerprint = parse_fingerprint(limits)
    digest = new_hash(object_format)
    digest.update(b"blob " + str(len(source)).encode("ascii") + b"\0")
    digest.update(source)
    blob = GitOid(object_format, digest.digest())
    spec = _spec_for_path(path)
    language = None if spec is None else spec.name

    def unknown(status: ParseStatus, reason: str) -> EvidenceBundle:
        return EvidenceBundle(ParseResult(
            fingerprint, blob, path, language, status, len(source), (), (reason,),
        ), ())

    if len(source) > limits.max_blob_bytes:
        return unknown(ParseStatus.OVERSIZED, "source exceeds max_blob_bytes")
    if spec is None:
        reason = (
            "excluded by code-first policy (lockfile or generated artifact)"
            if _is_excluded_path(path)
            else "no registered byte adapter for extension"
        )
        return unknown(ParseStatus.UNSUPPORTED_LANGUAGE, reason)
    try:
        source.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return unknown(ParseStatus.UNSUPPORTED_ENCODING, "source is not strict UTF-8")
    if b"\0" in source:
        return unknown(ParseStatus.UNSUPPORTED_ENCODING, "source contains NUL")
    try:
        downloaded = getattr(language_pack, "downloaded_languages", None)
        if spec.name != "csharp" and downloaded is not None and spec.name not in downloaded():
            raise IndexContractError("parser_unavailable", "grammar is not installed locally")
        tree = get_parser(spec.name).parse(source)
    except IndexContractError:
        raise
    except Exception as error:
        raise IndexContractError("parser_unavailable", "local parser could not produce a tree") from error
    root = tree.root_node
    if root.has_error:
        return unknown(ParseStatus.PARSE_ERROR, "syntax tree contains errors")
    parse_id = content_id("par1", (fingerprint, blob.fields(), path))
    try:
        definitions, versions = _build(root, spec, source, parse_id, fingerprint, limits)
    except _LimitReached as error:
        return unknown(error.status, f"source exceeds max_{error.status.value.removesuffix('_limit')}s"
                       if error.status is ParseStatus.DEFINITION_LIMIT
                       else "source exceeds max_representation_bytes")
    return EvidenceBundle(ParseResult(
        fingerprint, blob, path, language, ParseStatus.COMPLETE, len(source), definitions,
    ), versions)