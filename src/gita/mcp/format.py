"""Compact, line-numbered plain-text formatters for MCP tool outputs.

Keeps ``gita.api`` returning full structured dicts for CLI ``--json``, Web UI,
and audit provenance while giving LLM agents dense, scannable text with 1-based
head-file line numbers and zero JSON boilerplate.
"""

from __future__ import annotations

import re
from typing import Any

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def annotate_patch_lines(text: str) -> str:
    """Annotate unified diff hunks with explicit 1-based head-file line numbers.

    Leaves non-hunk prose (headlines, file lists, entity summary rows, file
    headers ``---``/``+++``) untouched. Inside each ``@@ -o,ol +n,nl @@`` hunk,
    context and added lines are prefixed with ``{new_ln}:`` and removed lines
    stay unnumbered (``-``).
    """
    if not text or "@@ -" not in text:
        return text

    out: list[str] = []
    in_hunk = False
    old_rem = 0
    new_rem = 0
    new_ln = 0

    for line in text.splitlines():
        match = _HUNK_RE.match(line)
        if match is not None:
            old_rem = int(match.group(2)) if match.group(2) is not None else 1
            new_ln = int(match.group(3))
            new_rem = int(match.group(4)) if match.group(4) is not None else 1
            in_hunk = True
            out.append(line)
            continue

        if in_hunk:
            if line.startswith("+") and not line.startswith("+++ "):
                out.append(f"{new_ln}:{line}")
                new_ln += 1
                new_rem -= 1
                if old_rem <= 0 and new_rem <= 0:
                    in_hunk = False
                continue
            if line.startswith("-") and not line.startswith("--- "):
                out.append(line)
                old_rem -= 1
                if old_rem <= 0 and new_rem <= 0:
                    in_hunk = False
                continue
            if line.startswith(" "):
                out.append(f"{new_ln}:{line}")
                new_ln += 1
                old_rem -= 1
                new_rem -= 1
                if old_rem <= 0 and new_rem <= 0:
                    in_hunk = False
                continue
            if line.startswith("\\"):
                out.append(line)
                continue
            in_hunk = False

        out.append(line)

    return "\n".join(out)


def number_source(text: str, start_line: int = 1) -> str:
    """Prefix source lines with compact 1-based file line numbers."""
    lines = text.splitlines()
    if not lines:
        return ""
    return "\n".join(f"{start_line + i}: {line}" for i, line in enumerate(lines))


def _span_str(span: dict[str, Any] | None) -> str:
    if not isinstance(span, dict):
        return ""
    start = span.get("start_line")
    end = span.get("end_line")
    if start is None:
        return ""
    if end is not None and end != start:
        return f"L{start}-{end}"
    return f"L{start}"


def _locator_from_item(item: dict[str, Any]) -> str:
    loc = item.get("locator")
    if loc:
        return str(loc)
    occ = item.get("occurrence") or item.get("last_known_occurrence") or item
    path = occ.get("path") or item.get("path") or ""
    names = occ.get("names") or item.get("names") or []
    if path and names:
        return f"{path}::{'::'.join(names)}"
    return path or "::".join(names) or str(item.get("eid", ""))[:16]


def format_error(res: dict[str, Any]) -> str:
    """Format an error dict concisely for an agent."""
    err = res.get("error")
    if isinstance(err, dict):
        code = err.get("code") or res.get("status") or "error"
        msg = err.get("message") or str(err)
        lines = [f"error ({code}): {msg}"]
    else:
        lines = [f"error: {err}"]

    matches = res.get("matches")
    if matches:
        lines.append("matches:")
        for m in matches[:10]:
            lines.append(f"  {m}")
    suggestions = res.get("suggestions")
    if suggestions:
        lines.append("suggestions: " + ", ".join(str(s) for s in suggestions[:8]))
    changed_files = res.get("changed_files") or res.get("available_files")
    if changed_files:
        lines.append("files: " + ", ".join(str(f) for f in changed_files[:12]))
    return "\n".join(lines)


def format_candidates(res: dict[str, Any]) -> str:
    """Format ambiguous or not_found resolution results without JSON bloat."""
    status = res.get("status", "not_found")
    results = res.get("results") or []
    if status == "not_found" or not results:
        diag = res.get("file_diagnostic")
        if isinstance(diag, dict) and diag.get("path"):
            reason = diag.get("status") or "unparsed"
            return (
                f"not_found: {diag['path']} is unparsed in index ({reason}); "
                "inspect this file directly instead of retrying index lookups"
            )
        return "not_found: no matching indexed entity"

    page = res.get("page") or {}
    total = page.get("total") or len(results)
    locs = [_locator_from_item(item) for item in results]
    dup_locs = {loc for loc in locs if locs.count(loc) > 1}
    hint = "pass a path::name locator or eid prefix" if dup_locs else "pass a path::name locator"
    lines = [f"ambiguous ({total} matches, showing {len(results)}): {hint}"]
    for item, loc in zip(results, locs):
        occ = item.get("occurrence") or item.get("last_known_occurrence") or item
        kind = item.get("kind") or occ.get("kind") or ""
        span = _span_str(occ.get("span") or item.get("span"))
        lifecycle = item.get("lifecycle") or item.get("state") or ""
        eid = item.get("eid") or ""
        eid_part = f"eid={eid[:18]}" if (eid and loc in dup_locs) else ""
        meta = ", ".join(p for p in (kind, span, eid_part) if p)
        tag = f" [{lifecycle}]" if lifecycle and lifecycle != "present" else ""
        lines.append(f"  {loc}" + (f" ({meta})" if meta else "") + tag)
    return "\n".join(lines)


def format_diff(res: dict[str, Any]) -> str:
    """Format diff_tool output as compact line-numbered text."""
    if res.get("error"):
        return format_error(res)
    if "patch" in res and "answer" not in res:
        patch = annotate_patch_lines(res.get("patch") or "")
        if res.get("truncated") and res.get("omitted"):
            omitted = res["omitted"]
            patch += f"\nomitted ({len(omitted)}): {', '.join(omitted[:8])}"
        return patch

    text = annotate_patch_lines(res.get("answer") or "")
    lines = [text] if text else ["no material changes"]

    if res.get("truncated"):
        omitted = res.get("omitted") or []
        if omitted:
            preview = ", ".join(omitted[:8])
            more = f" (+{len(omitted) - 8} more)" if len(omitted) > 8 else ""
            lines.append(f"omitted ({len(omitted)}): {preview}{more}")
            if "gita show" not in text and "gita_show" not in text:
                lines.append('drill: gita_show("<entity>") or gita_diff(filter="<term>")')
    elif res.get("suggestions"):
        lines.append("suggestions: " + ", ".join(str(s) for s in res["suggestions"][:8]))
    elif res.get("available_files") and not res.get("changes"):
        lines.append("available_files: " + ", ".join(str(f) for f in res["available_files"][:12]))

    return "\n".join(lines)


def format_show(res: dict[str, Any]) -> str:
    """Format show_tool output as compact line-numbered text."""
    if res.get("error"):
        return format_error(res)
    entity = res.get("entity", "")
    patch = annotate_patch_lines(res.get("patch") or "")
    return f"entity: {entity}\n{patch}" if entity else patch


def _compact_inline_patch(patch: str, max_lines: int = 12) -> list[str]:
    """Strip verbose --- / +++ headers and cap patch lines cleanly."""
    body: list[str] = []
    for line in patch.splitlines():
        if line.startswith("--- ") or line.startswith("+++ "):
            continue
        body.append(line)
        if len(body) >= max_lines:
            break
    return body


def format_context(res: dict[str, Any]) -> str:
    """Format context_tool output into a tight, line-numbered pre-edit briefing."""
    if res.get("status") in ("ambiguous", "not_found"):
        return format_candidates(res)
    if res.get("error"):
        return format_error(res)
    results = res.get("results") or []
    if not results:
        return "not_found: no matching indexed entity"

    pack = results[0]
    ident = pack.get("identity") or {}
    locator = ident.get("locator") or _locator_from_item(ident)
    kind = ident.get("kind") or ""
    span = ident.get("span") or {}
    start_line = int(span.get("start_line") or 1)
    span_label = _span_str(span)
    lifecycle = ident.get("lifecycle") or "present"

    meta = ", ".join(p for p in (kind, span_label) if p)
    lines = [f"entity: {locator}" + (f" ({meta})" if meta else "") + f" [{lifecycle}]"]

    churn = pack.get("churn") or {}
    risk_level = churn.get("risk_level") or "low"
    total_commits = churn.get("total_commits") or 0
    pct = churn.get("hotspot_percentile") or 0.0
    risk_parts = [f"risk={risk_level}", f"commits={total_commits}"]
    if total_commits > 0 and churn.get("total_touched_entities"):
        risk_parts.append(f"p{pct:.0f}")
    if churn.get("commits_30d"):
        risk_parts.append(f"30d={churn['commits_30d']}")
    if churn.get("signature_changes"):
        risk_parts.append(f"sig={churn['signature_changes']}")
    if churn.get("oscillations"):
        risk_parts.append(f"osc={churn['oscillations']}")
    if churn.get("revert_commits"):
        risk_parts.append(f"reverts={churn['revert_commits']}")
    lines.append("churn: " + " | ".join(risk_parts))

    wt = pack.get("worktree") or {}
    wt_status = wt.get("status")
    if wt_status and wt_status not in ("clean", "out_of_scope"):
        lines.append(f"--- worktree ({wt_status}) ---")
        if wt.get("patch"):
            lines.append(annotate_patch_lines(wt["patch"]))

    src = pack.get("source")
    if isinstance(src, dict) and isinstance(src.get("content"), str):
        trunc = ", truncated" if src.get("truncated") else ""
        lines.append(f"--- source ({span_label or f'L{start_line}'}{trunc}) ---")
        lines.append(number_source(src["content"], start_line=start_line))
    elif isinstance(src, dict) and src.get("omitted_budget"):
        lines.append("--- source (omitted for budget) ---")

    hist = pack.get("recent_history") or {}
    events = hist.get("events") or []
    if events:
        total_mat = hist.get("total_material_events", len(events))
        lines.append(f"--- recent commits ({len(events)}/{total_mat}) ---")
        for ev in events:
            sha = ev.get("short_commit") or str(ev.get("commit", ""))[:8]
            date = ev.get("date") or ""
            ck = ev.get("change_kind") or ""
            subj = ev.get("subject") or ""
            header = " ".join(p for p in (sha, date, f"[{ck}]" if ck else "", subj) if p)
            lines.append(header)
            if ev.get("affected_entities"):
                lines.append("  entities: " + ", ".join(ev["affected_entities"][:3]))
            if ev.get("candidates"):
                for cand in ev["candidates"][:2]:
                    sim = cand.get("similarity")
                    sim_s = f" sim={sim:.2f}" if isinstance(sim, (int, float)) else ""
                    lines.append(f"  lead: {cand.get('locator', '')} ({cand.get('method', '')}{sim_s})")
            patch = ev.get("patch")
            if isinstance(patch, str) and patch.strip():
                for pl in _compact_inline_patch(patch, max_lines=10):
                    lines.append(f"  {pl}")

    coupled = pack.get("coupled") or []
    if coupled:
        ordered = sorted(coupled, key=lambda c: (0 if c.get("category") == "test" else 1))
        n_tests = sum(1 for c in ordered if c.get("category") == "test")
        lines.append(f"--- coupled siblings & tests ({len(ordered)}, {n_tests} tests) ---")
        for c in ordered:
            cat = c.get("category") or "code"
            loc = c.get("locator") or ""
            co = c.get("co_change_count", 0)
            sup = c.get("support_a", 0)
            conf = float(c.get("confidence", 0.0)) * 100.0
            lines.append(f"[{cat}] {loc}  co={co}/{sup} ({conf:.0f}%)")

    budget_info = pack.get("budget") or {}
    trimmed = budget_info.get("trimmed") or []
    if trimmed:
        lines.append("trimmed: " + ", ".join(trimmed))

    return "\n".join(lines)


def format_impact(res: dict[str, Any]) -> str:
    """Format impact_tool output into a compact blast-radius report."""
    if res.get("error"):
        return format_error(res)

    raw_changed = res.get("changed_entities")
    if isinstance(raw_changed, dict):
        changed_list = raw_changed.get("entities") or []
        changed_total = int(raw_changed.get("total", len(changed_list)))
    elif isinstance(raw_changed, list):
        changed_list = raw_changed
        changed_total = len(changed_list)
    else:
        changed_list = []
        changed_total = 0

    changed_history = res.get("changed_history") or []

    def _append_changed_history(target_lines: list[str]) -> None:
        if not changed_history:
            return
        target_lines.append("--- prior history of changed entities (pre-PR) ---")
        for h in changed_history:
            loc = h.get("locator") or ""
            n_prior = int(h.get("prior_commits") or 0)
            n_fixes = int(h.get("recent_fixes") or 0)
            fix_tag = f", {n_fixes} fix" if n_fixes else ""
            commits = h.get("commits") or []
            c_summary = "; ".join(
                f"{c.get('sha', '')} {c.get('subject', '')}".strip()
                for c in commits
            )
            target_lines.append(f"  {loc} ({n_prior} prior{fix_tag}): {c_summary}")

    items = res.get("results") or []
    if not items:
        lines = [f"impact: {changed_total} changed entities -> 0 unmodified coupled targets"]
        if changed_list:
            names = [c.get("locator") or _locator_from_item(c) for c in changed_list[:8]]
            extra = max(0, changed_total - len(names))
            more = f" (+{extra} more)" if extra > 0 else ""
            lines.append("changed: " + ", ".join(names) + more)
        _append_changed_history(lines)
        return "\n".join(lines)

    tests = [x for x in items if x.get("category") == "test"]
    non_tests = [x for x in items if x.get("category") != "test"]
    analysis = res.get("analysis") or {}
    notes: list[str] = []
    if analysis.get("relaxed_min_co_changes"):
        notes.append("relaxed min_co_changes=1")
    if analysis.get("fallback_level") == "file_co_change":
        notes.append("file-level co-change")
    note_suffix = f" ({', '.join(notes)})" if notes else ""
    lines = [
        f"impact: {changed_total} changed entities -> {len(items)} unmodified coupled targets "
        f"({len(non_tests)} code, {len(tests)} tests){note_suffix}"
    ]

    def _emit_group(title: str, group: list[dict[str, Any]], start_idx: int) -> int:
        if not group:
            return start_idx
        lines.append(f"--- {title} ---")
        idx = start_idx
        for item in group:
            loc = item.get("locator") or _locator_from_item(item)
            sp = _span_str(item.get("span"))
            sp_s = f" ({sp})" if sp else ""
            co = item.get("co_change_count", 0)
            sup = item.get("support", 0)
            conf = float(item.get("confidence", 0.0)) * 100.0
            triggers = item.get("triggers") or []
            trig_str = ""
            if triggers:
                best = triggers[0].get("locator") or ""
                extra = f" +{len(triggers) - 1}" if len(triggers) > 1 else ""
                trig_str = f"  <- {best}{extra}"
            lines.append(f"{idx}. {loc}{sp_s}  co={co}/{sup} ({conf:.0f}%){trig_str}")
            idx += 1
        return idx

    next_idx = _emit_group("unmodified coupled tests", tests, 1)
    _emit_group("unmodified coupled code", non_tests, next_idx)

    omitted = (res.get("omitted") or {}).get("count") or 0
    if omitted > 0:
        lines.append(f"... ({omitted} more coupled targets omitted)")
    _append_changed_history(lines)
    return "\n".join(lines)


def format_related(res: dict[str, Any]) -> str:
    """Format related_tool output into a compact co-change list."""
    if res.get("status") in ("ambiguous", "not_found"):
        return format_candidates(res)
    if res.get("error"):
        return format_error(res)

    target = res.get("target") or {}
    target_loc = target.get("locator") or _locator_from_item(target)
    analysis = res.get("analysis") or {}
    eligible = analysis.get("eligible_commits", 0)
    items = res.get("results") or []
    total = (res.get("page") or {}).get("total", len(items))

    lines = [f"related to {target_loc} ({eligible} commits, {total} coupled):"]
    if not items:
        lines.append("  (none)")
        return "\n".join(lines)

    ordered = sorted(items, key=lambda c: (0 if c.get("category") == "test" else 1))
    for item in ordered:
        cat = item.get("category") or "code"
        loc = item.get("locator") or _locator_from_item(item)
        sp = _span_str(item.get("span"))
        sp_s = f" ({sp})" if sp else ""
        co = item.get("co_change_count", 0)
        sup = item.get("support_a", 0)
        conf = float(item.get("confidence", 0.0)) * 100.0
        lines.append(f"[{cat}] {loc}{sp_s}  co={co}/{sup} ({conf:.0f}%)")

    omitted = (res.get("omitted") or {}).get("count") or 0
    if omitted > 0:
        lines.append(f"... ({omitted} more omitted)")
    return "\n".join(lines)


def format_entity(res: dict[str, Any], *, path: str | None = None) -> str:
    """Format entity_tool output (single entity lookup, batch lookup, OR file outline)."""
    if res.get("command") == "entity_batch":
        items = res.get("items") or []
        return "\n\n".join(format_entity(sub, path=None) for sub in items)
    if res.get("status") in ("ambiguous", "not_found"):
        return format_candidates(res)
    if res.get("error"):
        return format_error(res)

    results = res.get("results") or []
    page = res.get("page") or {}

    # File outline mode (from api.entities)
    if path is not None or res.get("command") == "entities":
        file_label = path or (results[0].get("path") if results else "")
        total = page.get("total", len(results))
        if not results and res.get("status") == "unknown":
            return (
                f"file: {file_label} (unparsed in index: parse_error/unsupported; "
                "inspect this file directly instead of retrying index lookups)"
            )
        lines = [f"file: {file_label} ({total} entities, showing {len(results)})"]
        if not results:
            lines.append("  (no indexed entities)")
            return "\n".join(lines)
        for item in results:
            occ = item.get("occurrence") or item
            span = _span_str(occ.get("span") or item.get("span"))
            kind = item.get("kind") or occ.get("kind") or ""
            names = occ.get("names") or item.get("names") or []
            name = "::".join(names) if names else _locator_from_item(item)
            lines.append(f"{span:<10} {kind:<12} {name}")
        if page.get("next_cursor"):
            lines.append(f"... more entities available (cursor={page['next_cursor']})")
        return "\n".join(lines)

    # Single entity lookup mode (from api.entity)
    if not results:
        return "not_found: no matching indexed entity"

    item = results[0]
    occ = item.get("occurrence") or item.get("last_known_occurrence") or {}
    loc = _locator_from_item(item)
    kind = item.get("kind") or occ.get("kind") or ""
    span = occ.get("span") or item.get("span") or {}
    start_line = int(span.get("start_line") or 1)
    span_label = _span_str(span)
    lifecycle = item.get("lifecycle") or item.get("state") or "present"
    meta = ", ".join(p for p in (kind, span_label) if p)

    lines = [f"entity: {loc}" + (f" ({meta})" if meta else "") + f" [{lifecycle}]"]
    source = item.get("source")
    if isinstance(source, dict) and isinstance(source.get("content"), str):
        lines.append(number_source(source["content"], start_line=start_line))
        if source.get("truncated"):
            shown_l = source.get("shown_lines")
            total_l = source.get("total_lines")
            if shown_l is not None and total_l is not None:
                lines.append(f"... (truncated: showing {shown_l}/{total_l} lines)")
    elif isinstance(item.get("content"), str):
        lines.append(number_source(item["content"], start_line=start_line))
    return "\n".join(lines)
