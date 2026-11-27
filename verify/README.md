# Verification

Run from the repository root after installing the project and grammars as shown
in [the README](../README.md). These commands use unique retained temporary
fixtures; they do not change the repository being developed.

```powershell
.venv/Scripts/python.exe verify/check.py --stage f1
.venv/Scripts/python.exe verify/check.py --stage f2
.venv/Scripts/python.exe verify/check.py --stage f3
```

| Checkpoint | What it checks |
| --- | --- |
| `f1` | Original committed bytes, generation publication/reopen, rollback and protected GC. |
| `f2` | Five events on one lineage, fresh-process SQLite inspection, retained-copy refusal and observed-boundary provenance. |
| `f3` | Real CLI prefix build/resume/no-op, old pinned cursor, current/historical lookup, five-event history, exact source slices, budget errors, missing-index no-write behavior and read-only `--verify --source-check`. |
| `f1-evidence` | Independent Python AST byte spans, cache round trip, literal/coordinate evidence, parse errors and storage guards. |
| `f1-worker` | Isolated parsing, deadline refusal, transaction rollback and exact retry identity. |
| `f2-events` | Independent transition flags on explicitly supplied accepted endpoints. |

F3 resumes three commits to five by parsing **three changed path/blob pairs**:
the retained source file becomes comment-only, the moved file has a new path,
and its body changes again. The old prefix is not reparsed. An identical-tip
request then reports zero parses and zero cache reads.

The F3 command also verifies the published generation read-only via
`index --verify --source-check` (exit 0, `status: "verified"`).

```powershell
.venv/Scripts/python.exe -m pytest -q
```

Unit/integration tests create local Git repositories and SQLite stores. Optional
corpus checks skip when their third-party checkouts are absent; those checkouts
and benchmark artifacts are intentionally not included in this team export.
Coverage percentages and real-world accuracy/performance guarantees are not claimed.

## Indexing Throughput

`bench_index.py` creates a new retained temporary database for each run and indexes
one committed snapshot, including lineage, bindings, events and publication. It
does not overwrite the repository's index or execute its source code.

```powershell
.venv/Scripts/python.exe verify/bench_index.py C:/path/to/repository --max-seconds 180
.venv/Scripts/python.exe verify/bench_index.py C:/path/to/repository --workers 1 --sql-profile --max-seconds 600
.venv/Scripts/python.exe verify/bench_index.py src/gita/index/evidence.py --repeat 10 --profile
```

Output includes the pinned commit, elapsed time, files, definitions and parse
statuses. A deadline interruption is a failed benchmark, not a successful index.
The timer requests cancellation; an in-flight native call may delay cleanup.
`--profile` adds Python profiler overhead, so use it to locate bottlenecks, not
for latency claims. `--sql-profile` times statement execution but not subsequent
cursor fetching. For a baseline implementation, set `GITA_BENCH_SOURCE` to that
worktree's `src` directory, using the same repository, revision and environment.

The target is a cold PyTorch-scale snapshot in 120-180 seconds. This target has
not been achieved. Full historical replay is a separate workload. The measurements
below predate C++ adapter support and exclude C/C++/CUDA. They must not be used as
timings for the expanded language coverage. Incomplete/unsupported files remain
visible in the reported coverage rather than being counted as parsed entities.

Measured on Windows/Python 3.11 during this change, with fresh databases:

| Snapshot | Result |
| --- | --- |
| gita `45a43d7`, baseline code | 28.0 seconds, 93 files, 2,168 definitions |
| Same gita snapshot, optimized code | 9.9 seconds, identical definition and coverage counts |
| PyTorch `793cc29c4ab4ace9b4a03443354c42390f271771` | 22,245 tracked files; 22,000 processed at 388 seconds, then stopped during post-parse work without publication |

The gita runs both reported 88 complete files and five unsupported files. These
counts are not an independent semantic-equivalence proof. The PyTorch run used
SQL timing, and later overlapped a test run; it is a failed acceptance measurement,
not a completed-index latency or throughput guarantee. Its initial parsing phase
already exceeded 180 seconds before any test overlap. Remaining work includes
reducing evidence payload work and per-entity materialization/publication costs.

The legacy default harness, `--stage ws1`, `--stage year1` and `--demo` clear fixed
temporary directories named `gita-verify-merges` and/or `gita-verify-refactor`.
Do not keep work there. Prefer the explicitly scoped F1/F2/F3 commands above.