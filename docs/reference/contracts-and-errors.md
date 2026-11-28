# Contracts, identifiers, and errors

Every indexed query in `gita.api` and `gita --json` returns a uniform JSON envelope so callers can verify freshness, coverage completeness, pagination state, and error recovery without parsing text output. The MCP server wraps the same underlying results into compact plain text for coding agents (see [MCP tools](mcp-tools.md)).

## Standard response envelope

```json
{
  "schema_version": 1,
  "command": "context",
  "status": "ok",
  "scope": "default",
  "generation": "gen1_...",
  "revision": {
    "requested": null,
    "resolved": "9f2a1b...",
    "pinned": "9f2a1b..."
  },
  "boundary": "root",
  "policy": {},
  "refs": {
    "input": "HEAD",
    "pinned": "9f2a1b...",
    "current": "9f2a1b..."
  },
  "freshness": {
    "status": "current"
  },
  "coverage": {
    "status": "complete",
    "working_tree": "overlaid"
  },
  "results": [],
  "page": {
    "shown": 1,
    "total": 1,
    "next_cursor": null,
    "truncated": false,
    "reason": null
  },
  "omitted": {
    "count": 0,
    "count_known": true
  },
  "error": null
}
```

### Status values

| `status` | Meaning |
| --- | --- |
| `ok` | Query succeeded and returned results (or verified zero matches with valid coverage). |
| `ambiguous` | A bare name or prefix matched multiple entities. `results` holds all candidates; no silent guess was made. |
| `not_found` | No live entity matched the selector (retry with `--historical` if it may have been removed). |
| `not_live` | Entity exists historically but is removed or absent at `--at`. |
| `not_built` | No published index exists for the requested scope. Run `gita index`. |
| `rebuild_required` | Stored index policy, schema, or boundary differs from the current parser/matcher policy. Run `gita index --rebuild`. |
| `budget_too_small` | Requested output cannot fit inside `--budget` without silent truncation. |

### Freshness and coverage

`freshness.status` reports whether the pinned generation tip matches the current Git `HEAD` (`current`), lags behind new commits (`stale`, with the current ref OID in `refs.current`), or was not checked (`unchecked`).

`coverage.status` is `complete` when every supported file in the generation parsed cleanly, or `partial` when one or more files recorded a parse error, parse timeout, size limit, or exclusion gap. `coverage.working_tree` distinguishes `out_of_scope` (pure committed query) from `overlaid` (read-only working-tree delta applied).

## Identifier prefixes

Every persisted identifier in the entity index uses a typed prefix followed by a BLAKE2b digest hex string:

| Prefix | Meaning |
| --- | --- |
| `eid1_` | Persistent entity lineage created on a fully observed transition. |
| `oeid1_` | Persistent entity lineage created at an observed boundary (anchor commit or post-gap observation). |
| `occ1_` | Byte-exact entity occurrence at one `(commit, path, blob, mode, definition)`. |
| `ver1_` | Location-free normalized AST version (`own`, `signature`, `body`, `subtree`, `source_digest`). |
| `par1_` | Cached file parse result keyed by `(parse_fingerprint, blob_oid, path)`. |
| `ev1_` | Recorded entity event linking `source` occurrence, `destination` occurrence, flags, and decision. |
| `gen1_` | Published or staging index generation inside a scope. |

CLI commands and MCP tools (`gita entity`, `gita id`, `gita history`, `gita related`, `gita context`) accept unambiguous short prefixes (such as `eid1_a1b2c3d4` or `occ1_9f8e7d6c`). If a prefix matches more than one record, `gita` returns `ambiguous` with the matching candidates.

## Error codes and recovery

When `error` is non-null, it contains `code`, `message`, `retryable` (boolean), and `recovery` (actionable next step):

| Error code | Retryable | Recovery |
| --- | --- | --- |
| `not_built`, `parse_mismatch`, `match_mismatch`, `schema_mismatch`, `rebuild_required` | No | Run `gita index` (add `--rebuild` if policy or schema changed). |
| `generation_gone` | No | Restart the query against a retained generation (a pinned generation was garbage-collected). |
| `not_found`, `not_live`, `ambiguous`, `identity_outside_scope` | No | Pass an exact full EID, qualified locator, or `--historical`. |
| `budget_too_small` | No | Increase `--budget`. |
| `busy`, `git_timeout` | Yes | Retry once the lock clears or Git finishes. |
| `corrupt`, `digest_collision`, `verification_failed`, `invariant_failure`, `invalid_record`, `invalid_object` | No | Preserve `.git/gita/index.sqlite` for diagnosis; do not overwrite it before inspecting `gita index --verify`. |
