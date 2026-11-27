# Web Explorer

`gita` includes a read-only local web viewer for browsing entities, inspecting lineage timelines, and viewing structural diffs in your browser.

## Launch it

Run the server from any Git repository:

```bash
python -m gita.web
```

Then open `http://127.0.0.1:7357`.

### Common options

```bash
# Point at another repository and custom port
python -m gita.web --repo /path/to/repo --port 8080

# Open a specific named index scope
python -m gita.web --scope main

# Build the index automatically if it does not exist yet
python -m gita.web --build-index

# Spin up a self-contained demo repository to try the UI immediately
python -m gita.web --create-demo
```

## What you can inspect

- **Repository catalog:** Browse tracked files and jump directly to functions, classes, and methods backed by indexed SQL queries (no full-repo scan on page load).
- **Entity lineage timeline:** Click any entity to walk through every commit that created, modified, renamed, or moved it, with inline unified diffs.
- **Structural diff view:** Compare any two revisions or inspect working-tree edits with noise filtered out.
- **Co-change and hotspots panels:** See coupled peers and high-churn symbols alongside each entity.
- **Coverage disclosure:** Inspect which files are indexed, which lockfiles or data files were skipped by policy, and whether any files had parse errors.

The server binds to `127.0.0.1` by default and never writes to Git history or working-tree files.
