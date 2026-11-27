# gita

Entity-level Git intelligence for developers and coding agents.

Git tracks files and lines. When you rename a function, move a class to another file, or ask which tests usually change alongside a handler, line diffs lose the thread. `gita` parses commits with Tree-sitter and stores functions, classes, methods, and sections in a local SQLite index inside `.git/gita/index.sqlite`.

It never modifies your Git history, branches, or working tree.

```{mermaid}
flowchart LR
    Git["Git commits & working tree"] --> TS["Tree-sitter parser"]
    TS --> Diff["Structural diffs<br/>gita diff / show / expand"]
    TS --> Index["Local SQLite index<br/>.git/gita/index.sqlite"]
    Index --> Queries["History, co-change, impact,<br/>hotspots & context packs"]
    Diff --> Surfaces["CLI · MCP server · Web Explorer"]
    Queries --> Surfaces
```

## Try it in 30 seconds

```bash
pip install -e .
gita diff                    # structural diff of uncommitted work
gita index                   # build local entity index
gita context my_function     # pre-edit briefing fitted to a token budget
gita impact                  # historical blast radius of current edits
```

## Why teams and agents use gita

| Question | Plain Git | With `gita` |
| --- | --- | --- |
| What changed in this branch? | Line hunks mixed with imports and formatting | Named functions and classes, noise filtered out |
| How did this function evolve? | Breaks when the function moves or gets renamed | Stable entity IDs tracked across renames and file moves |
| What else usually changes with it? | Manual grep or tribal memory | `gita related` and `gita impact` with commit hashes |
| What should an agent read before editing? | 5 to 10 separate file and git calls | One `gita context` call fitted to a token budget |

## Measured review impact

In a controlled GPT-5.6 Sol study covering 135 paired pull-request reviews across 46 repositories (identical prompt with and without `gita`):

| Metric | Git baseline | Git + gita | Change |
| --- | ---: | ---: | --- |
| Reported AI credits per review | 35.94 | 27.64 | 23.1% lower |
| Serialized tool-output tokens per review | 43,144 | 35,063 | 18.7% lower |
| Tool calls per review | 34.7 | 33.3 | 4.0% fewer |
| `gita` invocation rate | Not available | 135/135 reviews | 100% |

Credits depend on prompt caching, and the model input-token interval (-7.5% point estimate) includes zero change. Full methodology is in `evals/RESULTS.md` in the repository.

## Documentation map

```{toctree}
:maxdepth: 2
:caption: Start here

quickstart
mcp
```

```{toctree}
:maxdepth: 2
:caption: Guides

guides/diffs-and-history
guides/impact-and-context
guides/web-explorer
```

```{toctree}
:maxdepth: 2
:caption: How it works

engineering/architecture
engineering/indexing-and-matching
engineering/storage-and-intelligence
```

```{toctree}
:maxdepth: 2
:caption: Reference

reference
```
