# Short Demo

Requires Git, Python 3.11+, and access to the private repository.

```powershell
git clone https://github.com/prgulati_microsoft/gita.git
cd gita
python -m venv .venv
.venv/Scripts/python.exe -m pip install -c constraints.txt -e .
.venv/Scripts/python.exe -c "from tree_sitter_language_pack import download; download(['python','javascript','typescript','tsx','csharp','cpp','go','rust','json','yaml','toml','markdown'])"
```

Grammar provisioning uses the network once. Indexed operations then use local
Git objects. On Linux/macOS, use `.venv/bin/python` instead.

For an existing installation, provision the new grammars explicitly:

```powershell
.venv/Scripts/python.exe -c "from tree_sitter_language_pack import download; download(['csharp','cpp'])"
```

C# extensions are `.cs` and `.csx`. C++ extensions are `.cpp`, `.cc`, `.cxx`,
`.c++`, `.h`, `.hpp`, `.hh`, `.hxx`, `.h++`, `.ipp`, `.tpp` and `.inl`.
Indexing never downloads a missing grammar. Adding languages changes parser
policy fingerprints, so existing indexed scopes require an explicit
`gita index --scope <name> --rebuild`, preserving any previously selected boundary
with `--since <original-anchor>` when applicable. Retained generations are not
deleted automatically.

Use an existing repository and replace `YourFunction` with a real function name:

```powershell
$repo = 'C:/path/to/repository'
.venv/Scripts/python.exe -m gita -C $repo index --scope demo --ref HEAD
.venv/Scripts/python.exe -m gita -C $repo id YourFunction --scope demo
.venv/Scripts/python.exe -m gita -C $repo history YourFunction --indexed --scope demo --order oldest
```

Repeat the index command after new commits to resume incrementally, or opt in
to automatic background updates after commits, merges, and branch checkouts:

```powershell
.venv/Scripts/python.exe -m gita -C $repo index --install-hook --scope demo
.venv/Scripts/python.exe -m gita -C $repo index --uninstall-hook
```

Managed hook blocks respect `core.hooksPath` and linked worktrees, preserve
existing user hooks, and spawn detached updates so Git commands never block or
fail. When `HEAD` moves ahead of a published generation, read queries report
exact read-only lag (for example `freshness behind by 2 commits`) without
mutating the index. Use a full returned EID when a name is ambiguous. Add
`--json` for machine-readable output; large answers include a continuation
cursor. First builds inspect committed history, so start with a small repository
for a short demonstration.

For a large repository, an explicit current-tree scope avoids replaying its full
first-parent history:

```powershell
.venv/Scripts/python.exe -m gita -C $repo index --scope current --since HEAD --workers 4 --parse-timeout 30
.venv/Scripts/python.exe -m gita -C $repo index --scope current --workers 4 --parse-timeout 30
```

The first command indexes only the pinned tip. The second resumes from that tip;
do not repeat `--since HEAD` after new commits, because that changes the boundary.
Earlier history is outside this scope. Without `--since`, an initial build still
walks all available first-parent history.

Parsing defaults to up to four reusable isolated workers. `--workers 1` selects
serial execution; the supported range is 1-32. `--parse-timeout` is a finite,
positive per-file deadline (default five seconds), not a whole-build limit. It
includes worker startup and transport, but not time waiting in the work queue.
By default, a file timeout is isolated as an explicit `parse_timeout` coverage
gap (`status='unknown'`, never cached as an empty parse) so the rest of the
build completes cleanly; pass `--strict-parse` to fail closed and roll back on
timeout. `--checkpoint N` (default `100`, `0` disables) publishes periodic
resumable generations on large builds so interrupted builds resume from the last
published checkpoint without re-parsing earlier commits. Increasing
`--parse-timeout` does not make parsing faster.

For structural review in a repository with at least two commits:

```powershell
.venv/Scripts/python.exe -m gita -C $repo diff HEAD~1 HEAD --brief
```

Omit `--brief` for entity-owned hunks: parent sections exclude child edits,
shared-line changes remain visible, and parser-confirmed layout-only hunks are
suppressed. Use `--filter YourFunction` to narrow the result, `gita show` for
one entity including children, or `--patch` for the same targeted hunks in
diff form. Requested and raw-diff token caps still apply.

Standalone comments render as complete blocks. File filters retain independent
comment context; function filters do not acquire neighboring documentation.

## Entity or Range History

```powershell
gita history YourFunction
gita history HEAD~3 HEAD
gita history YourFunction --indexed --scope demo
gita history HEAD~3 HEAD --indexed --scope demo --json
```

One positional token always selects an entity, even if a Git ref has that name.
With two positional tokens, a first token that resolves as a Git revision
selects range history. Existing `history YourFunction <since>` and
`history YourFunction <since> <until>` forms still work; use
`history YourFunction --since <since> --until <until>` to disambiguate names
that also resolve as refs.

Without `--indexed`, entity history includes patches and range history lists
per-commit entity changes. Indexed entity history follows persistent identity;
indexed range history returns all recorded transitions in `(base, head]`,
oldest first. Both endpoints must belong to the selected first-parent index.
Equal endpoints return an empty result. This is event history, not a net diff:
an edit and its later reversal remain two transitions.

Indexed range history accepts `--limit`, `--budget`, `--scope`, `--generation`
and `--cursor`. Add `--brief` to either indexed history form for metadata only,
without reading historical source bytes. Resume using the returned pinned `range.base.hex` and
`range.head.hex`; changing endpoints invalidates the cursor. Indexed entity
history uses `--at` and supports either `--order oldest` or `--order newest`.
Use `diff A B --indexed` for a net endpoint comparison backed by persistent
indexed identities, and `history A B --indexed` when you want all intermediate
transitions.

Indexed history includes inline patches by default, generated from the exact
stored source/destination references without reparsing or reading the worktree.
Event metadata and pagination take priority; only complete patches that fit the
remaining serialized-output budget are included. Each event has `patch_status`:

- `included`: the `patch` field contains unified hunks with absolute file lines.
- `unchanged`: identical source bytes, for example a pure move.
- `not_applicable`: no proven before/after transition, for example an observed anchor.
- `omitted_budget`: increase the budget or retrieve the retained source/destination
	occurrences through `gita_source`. Page omission counts count events, not patches.
- `unavailable:source_unavailable` or `unavailable:non_utf8_source`: the event
	remains available, but a lossless text patch cannot be supplied.

Patches describe extracted entity byte spans. Newline markers describe those
spans, which can end before a file's line terminator; these are review hunks,
not a promise of an independently applicable whole-file patch. `--brief` omits
both patch fields and source reads. MCP `gita_history` has the same defaults and
supports `brief=true`.

## MCP Tools

Install the optional MCP dependency, then start `gita serve` from this version.
Restart an already-running MCP server after upgrading to discover the new tools.

| Tool | Query |
| --- | --- |
| `gita_diff` | Structural changes; supports filter, interface-only, brief, intent, patch and indexed options. |
| `gita_expand` | Changed children of a container, with optional intent ranking. |
| `gita_show` | Exact changed hunks for an entity. |
| `gita_history` | Supply `entity`, or `base` and `head`; `indexed=true` selects persistent evidence with budgeted patches; `brief=true` returns metadata only. |
| `gita_index` | `action="status"` by default; explicit `build`, `verify` or `gc`. |
| `gita_id` | Resolve a name/locator/EID, including historical names. |
| `gita_entity` | One-shot identity, lifecycle state, location, and exact committed source (accepts names, locators, EIDs, or short `occ1_` prefixes). |
| `gita_state` | State and source occurrence for a full EID at a revision. |
| `gita_source` | Exact committed source from a returned occurrence object or short `occ1_` prefix. |
| `gita_entities` | Paginated occurrences in a repository-relative file at a revision. |

All tools accept a `repo` override. For uncommitted diffs use `base="HEAD"`,
`head=null` (which also works with `indexed=true` via a read-only working-tree
overlay on top of the committed index); indexed history/state/source queries
remain committed-only. An indexed workflow is
`gita_index(action="build")`, then `gita_entity` (or `gita_id`, `gita_history`,
`gita_state`, and `gita_source`). Preserve the returned scope, generation and
occurrence (or short `occ1_` prefix) when following references. Read-only
queries never build missing indexes.

Source content carries `encoding` (`utf-8` or `base64`) and `byte_length`.
Budget overflow returns an error, not partial code. Indexed pages include
coverage, omission counts and continuation cursors. Index build/cleanup writes
local index storage only; `verify` (with optional `source_check=true`) runs
read-only SQLite, canonical payload, relational invariant, and Git checks.
