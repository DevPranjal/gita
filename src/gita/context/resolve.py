"""Turn what an agent types into an entity id.

Storage needs exact identifiers; input does not. An agent asked to trace
`SaveUploadedFile` types exactly that, and requiring `context.go::SaveUploadedFile`
cost a wasted turn and a fallback to `git log -L`.

Ambiguity is reported rather than guessed: silently picking one of two matching
entities would be the same confident-wrong failure that got `ask()` withdrawn.
"""

from __future__ import annotations

import difflib
import re
from typing import Iterable

_LEADING_KIND = re.compile(
    r"^(?:---\s+)?(?:[MADRC]|(?i:added|removed|modified|body_changed|signature_changed|"
    r"renamed|moved|comments|unchanged))\s+",
)
_TRAILING_SPAN = re.compile(r"(?:\s+L\d+(?:-\d+)?|:\d+(?:-\d+)?)$")
_TOKEN = re.compile(r"[a-z0-9_]+")


class Ambiguous(LookupError):
    def __init__(self, query: str, matches: list[str]):
        self.query = query
        self.matches = matches
        listed = "\n  ".join(matches[:10])
        super().__init__(
            f"'{query}' matches {len(matches)} entities:\n  {listed}\n"
            "Pass one of these ids exactly.")


def normalize_entity_query(query: str) -> str:
    """Strip common copy-paste decoration from an agent's entity identifier.

    Agents routinely copy status prefixes (`body_changed path/File.java::fn`),
    synthetic module suffixes (`path/file.c::<module>`), line spans (`L10-20`),
    or surrounding quotes/backticks from rendered diff output.
    """
    text = query.strip().strip("`'\"")
    if not text:
        return ""
    text = _LEADING_KIND.sub("", text).strip().strip("`'\"")
    text = _TRAILING_SPAN.sub("", text).strip().strip("`'\"")
    text = text.replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    if text.startswith("::"):
        text = text[2:]
    if text.endswith("::<module>"):
        text = text[: -len("::<module>")]
    elif text == "<module>":
        return ""
    return text.strip()


def _dot_variant(query: str) -> str:
    """Convert dot-qualified symbol paths (`Store.get`) into `::` form."""
    if "." not in query:
        return ""
    if "::" in query:
        path, symbol = query.split("::", 1)
        if "." not in symbol:
            return ""
        return f"{path}::{symbol.replace('.', '::')}"
    if "/" in query:
        return ""
    return query.replace(".", "::")


def _match_tiers(ids: list[str], query: str) -> list[str]:
    if not query:
        return []
    if query in ids:
        return [query]

    lowered = query.lower()

    def leaf(entity_id: str) -> str:
        return entity_id.rsplit("::", 1)[-1]

    tiers = (
        [i for i in ids if leaf(i) == query],
        [i for i in ids if i.endswith(f"::{query}")],
        [i for i in ids if leaf(i).lower() == lowered],
        [i for i in ids if i.lower().endswith(f"::{lowered}")],
        [i for i in ids if lowered in i.lower()],
    )
    for tier in tiers:
        if tier:
            return tier
    return []


def candidates(ids: Iterable[str], query: str) -> list[str]:
    """Matches for ``query``, best tier first, without choosing between them."""
    id_list = list(ids)
    found = _match_tiers(id_list, query)
    if found:
        return found

    normalized = normalize_entity_query(query)
    if normalized and normalized != query:
        found = _match_tiers(id_list, normalized)
        if found:
            return found

    probe = normalized or query
    dotted = _dot_variant(probe)
    if dotted and dotted != probe:
        found = _match_tiers(id_list, dotted)
        if found:
            return found

    return []


def suggest_entities(ids: Iterable[str], query: str, limit: int = 5) -> list[str]:
    """Closest entity ids to ``query``, for actionable recovery on lookup miss."""
    id_list = sorted(set(ids))
    if not id_list or limit <= 0:
        return []
    probe = normalize_entity_query(query) or query.strip()
    if not probe:
        return id_list[:limit]

    lowered = probe.lower()
    probe_leaf = lowered.rsplit("::", 1)[-1].rsplit("/", 1)[-1]
    probe_tokens = set(_TOKEN.findall(lowered))

    def score(entity_id: str) -> tuple[float, str]:
        e_low = entity_id.lower()
        e_leaf = e_low.rsplit("::", 1)[-1]
        e_path = e_low.split("::", 1)[0]
        e_tokens = set(_TOKEN.findall(e_low))
        overlap = (len(probe_tokens & e_tokens) / max(len(probe_tokens), 1)
                   if probe_tokens else 0.0)
        leaf_ratio = difflib.SequenceMatcher(None, probe_leaf, e_leaf).ratio()
        full_ratio = difflib.SequenceMatcher(None, lowered, e_low).ratio()
        path_ratio = difflib.SequenceMatcher(None, lowered, e_path).ratio()
        return (-(overlap * 1.5 + max(leaf_ratio, full_ratio, path_ratio)), entity_id)

    ranked = sorted(id_list, key=score)
    return ranked[:limit]


def resolve_entity(ids: Iterable[str], query: str) -> str | None:
    """One entity id, or None. Raises ``Ambiguous`` when the query is unclear."""
    found = candidates(ids, query)
    if not found:
        return None
    if len(found) > 1:
        raise Ambiguous(query, sorted(found))
    return found[0]
