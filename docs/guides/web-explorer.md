# Local web explorer

`gita` includes a read-only local web viewer for browsing an indexed repository, inspecting entity lineages, comparing revisions, exploring co-change neighborhoods, and checking hotspots visually.

## Starting the web server

Run the module against any repository that has a built entity index:

```bash
python -m gita.web --repo . --scope default --port 7357
```

Pass `--build-index` on startup if you want the server to build or refresh the named scope before listening.

If you want to explore the interface without indexing your own repository first, scaffold the built-in sample repository (a small retail backend with 18 commits, three release tags, and 64 named entities at `HEAD`):

```bash
python -m gita.web --create-demo
```

Open `http://127.0.0.1:7357` in your browser. By default, the server binds strictly to loopback (`127.0.0.1`), does not expose your repository to the local network, and never mutates Git objects.

## What you can inspect

### Repository catalog

Lists all live files and indexed entities at the published generation tip using direct SQL views over the Schema v4 frontier. Catalog loads complete in under 30 ms even on multi-hundred-file repositories.

### Entity inspector

Select any function, class, method, or config section to inspect its persistent `eid`, verified committed source code, rename-aware event timeline, and per-commit unified patches.

### Co-change and hotspots

Inspect historically coupled siblings and tests alongside churn and oscillation metrics for any selected entity, or browse the repository-wide hotspot leaderboard.

### Structural diff view

Select any two commits or release tags to compare entities side by side with cosmetic noise removed.

## Architecture note on concurrency

Inside `src/gita/web/__main__.py`, each pinned generation is served through a dedicated read-only `_PinnedReader` thread owning one SQLite `IndexSession` and one `CommittedRepo`. HTTP requests run on `ThreadingHTTPServer`, while SQLite reads serialize cleanly on the pinned reader thread with zero write locks.
