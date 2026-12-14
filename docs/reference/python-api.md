# Python API reference

`gita` exposes two Python interfaces: the high-level SDK in `gita.api` (used directly by the CLI, MCP server, and web explorer) and the low-level parsing and diff primitives re-exported from the top-level `gita` package.

## High-level SDK (`gita.api`)

Every function in `gita.api` takes a `repo_path: str` (path to any directory inside a Git repository) and returns a JSON-serializable dictionary using the standard response envelope documented in [Contracts and errors](contracts-and-errors.md).

### Indexing and verification

```python
from gita import api

# Inspect current index status
status = api.index("/path/to/repo", action="status")

# Build or incrementally update the default scope
built = api.index("/path/to/repo", action="build", workers=4)

# Verify SQLite integrity, canonical digests, and Git source blobs
report = api.index("/path/to/repo", action="verify", source_check=True)
```

### Entity briefings, hotspots, and co-change

```python
from gita import api

# One-shot pre-edit context pack under 3,000 tokens
pack = api.context("/path/to/repo", "rollup_lines", budget=3000)

# Top 10 high-churn and oscillatory code entities in the last 90 days
risky = api.hotspots("/path/to/repo", since="90d", category="code", limit=10)

# Historically co-changed siblings and tests
coupled = api.related("/path/to/repo", "rollup_lines", min_co_changes=2)

# Missed coupled edits in the uncommitted working tree
missed = api.impact("/path/to/repo", base="HEAD", head=None)
```

### Diffs, identity, history, and catalog queries

All public functions in `gita.api`:

| Function | Description |
| --- | --- |
| `api.index(repo_path, action="status", ...)` | Run `status`, `build`, `verify`, or `gc` on a scope. |
| `api.diff(repo_path, base="HEAD^", head="HEAD", ...)` | Indexed endpoint diff; use `base="HEAD", head=None` for a read-only working-tree overlay. |
| `api.show(repo_path, entity, ...)` | Exact hunks using indexed endpoint pairings, including cross-file moves. |
| `api.expand(repo_path, entity, ...)` | Changed children or file contents from indexed transitions. |
| `api.resolve_id(repo_path, entity, ...)` | Resolve persistent entity IDs (`eid1_` / `oeid1_`). |
| `api.entity(repo_path, entity, include_source=True, ...)` | Identity, lifecycle state, location, and verified source. |
| `api.state(repo_path, eid, ...)` | Lifecycle state for one full EID at `--at`. |
| `api.source(repo_path, occurrence, ...)` | Exact committed source bytes for an occurrence or `occ1_` prefix. |
| `api.entities(repo_path, path, ...)` | Paginated list of indexed entities in one file. |
| `api.history(repo_path, entity=None, base=None, head=None, indexed=True, ...)` | Persistent entity lineage or commit-range events. |
| `api.related(repo_path, entity, ...)` | Historically co-changed entities and tests. |
| `api.impact(repo_path, base="HEAD", head=None, ...)` | Coupled live entities not yet edited in working tree or range. |
| `api.hotspots(repo_path, ...)` | Churn, recency, signature instability, and oscillation leaderboard. |
| `api.context(repo_path, entity, budget=3000, ...)` | One-shot pre-edit briefing fitted to a strict token cap. |
| `api.catalog(repo_path, ...)` | Fast SQL snapshot of live files and entity counts at a generation tip. |
| `api.file_entities(repo_path, path, ...)` | Direct indexed entity listing for UI file views. |
| `api.search_entities(repo_path, query_text, ...)` | Fast prefix/substring search over live indexed entities. |
| `api.setup(repo_path, clients=None, scope="project", ...)` | Register, inspect, or remove MCP client configs and auto-index Git hooks. |

All indexed query functions accept `compact: bool = False` (or `provenance: bool = False` via `gita.mcp.tools`) to control whether verbose cryptographic fields are included.

Build with `api.index(..., action="build")` before querying. Missing coverage never silently selects the derived engine. Explicit `indexed=False` on `api.diff` or `api.history` is retained for legacy diagnostics only, not for the indexed benchmark treatment.

## Low-level parsing and diffing (`gita`)

If you want to parse source buffers directly or diff two in-memory strings without Git or SQLite, import the core primitives from `gita`:

```python
import gita

before = """
def add(a: int, b: int) -> int:
    return a + b
"""

after = """
def add(a: int, b: int, scale: int = 1) -> int:
    return (a + b) * scale
"""

changes = gita.diff_files("math_ops.py", before.encode(), after.encode())
for change in changes.material():
    print(change.entity.id, change.kind.value, change.signature_changed)
```

Exported symbols in `gita.__all__`:

- `extract(source, path)` / `extract_path(path)`: extract an `EntityTree` of `Entity` nodes using tree-sitter.
- `for_path(path)` / `is_supported(path)`: look up the `LanguageSpec` or check whether a path is supported.
- `diff_files(path, before_bytes, after_bytes)` / `diff_trees(before_tree, after_tree)`: compute a `ChangeSet` of `EntityChange` records classified by `ChangeKind`.
- `diff_revisions(repo, base, head)`: compute a repository-wide `ChangeSet` between two Git revisions or working tree.
- `similarity(a, b)`: token similarity helper used by the stateless differ.
