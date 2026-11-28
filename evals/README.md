# gita evaluation harness

**Reproducible evidence for more efficient agent-driven code review.**

The completed GPT-5.6 Sol study pairs the same review task with and without gita,
combining native usage accounting, isolated tool access, blinded grading and
portable evidence verification.

## Measured efficiency highlights

The independent holdout contains **135 paired reviews across 46 repositories**.

| Metric | Git baseline | Git + gita | Observed change |
| --- | ---: | ---: | --- |
| Reported AI credits per review | 35.94 | **27.64** | **23.1% lower** |
| Serialized tool-output tokens per review | 43,144 | **35,063** | **18.7% lower** |
| Model input tokens per review | 163,235 | **150,922** | **7.5% lower point estimate** |
| Tool calls per review | 34.7 | **33.3** | **4.0% fewer** |
| Gita tool invocation | Not available | **135/135 reviews** | **100% invocation** |

Reported-credit savings have a 95% interval of **18.0% to 27.1%** in the measured
environment and are cache-dependent. Tool-output tokens are diagnostic, not
billed model tokens. Input-token savings are promising but not yet statistically
resolved. See the [complete results and quality analysis](RESULTS.md) for
uncertainty, scope and interpretation.

**All 196 benchmark PRs are accounted for.** The study produced 184 valid paired
comparisons and 370 reviewer attempts with native usage records. The harness
and related components passed **144 targeted tests**; portable verification
reproduced the paired grades and usage totals without new model calls.

Use this harness for new experiments. The older `gita.eval.runner` remains
available for compatibility, but its keyword scores and regex-log accounting
are not used for these results.

## Start here

- [Final results, efficiency highlights and methodology](RESULTS.md)
- [Frozen protocol](PROTOCOL.md)
- [Live investigation and decisions](LIVE.md)
- [Prior evaluation audit](PRIOR-AUDIT.md)
- [Live pilot results](PILOT-LIVE.md)
- [Final independent holdout tables](HOLDOUT-LIVE.md)
- [Frozen 196-PR manifest](aacr-manifest.json)
- [Complete revision availability audit](PREFLIGHT.json)

The experiment uses the public Apache-2.0
[AACR-Bench](https://github.com/alibaba/aacr-bench/tree/68a569759289a83654a59d06db2a72910edf0a4a).
The pinned snapshot defines the 196 cases and ten languages. Quality is measured
through reference-issue agreement during review, separately from token and
credit consumption; executable bug-fixing success is outside this study.

## Prerequisites

Python 3.11+, Git, authenticated `gh`, authenticated Copilot CLI supporting
`gpt-5.6-sol`, `--output-format json`, `--usage-output-file` and tool allowlists.
Use the repository's existing development environment (`gita[dev]` includes
the MCP and test dependencies). Model inference consumes Copilot credits.
No API keys are written into artifacts.

The tested CLI is `1.0.86-2`. Version, model, Python, dependencies, product SHA,
prompt digest and harness digest are recorded in new experiment metadata.
The CLI obtains authentication through its supported environment/OS credential
store. The harness does not copy the user's settings or MCP configuration.

## Reproduction (PowerShell)

From the repository root, using the configured interpreter:

```powershell
$python = ".\.venv\Scripts\python.exe"
& $python -m pytest tests\test_paired_eval.py tests\test_eval.py tests\test_mcp.py -q

& $python -m harness.dataset `
  --download --source evals\runs\sources\positive_samples.json `
  --manifest evals\aacr-manifest.json

& $python -m harness.preflight `
  --manifest evals\aacr-manifest.json --repos evals\runs\repos `
  --output evals\PREFLIGHT.json

& $python -m harness.runner `
  --manifest evals\aacr-manifest.json --repos evals\runs\repos `
  --runs evals\runs\my-pilot --split pilot --workers 2

& $python -m harness.reconcile --runs evals\runs\my-pilot

& $python -m harness.judge `
  --manifest evals\aacr-manifest.json `
  --source evals\runs\sources\positive_samples.json `
  --runs evals\runs\my-pilot --output evals\runs\my-pilot-grades --reconciled

& $python -m harness.report `
  --manifest evals\aacr-manifest.json --runs evals\runs\my-pilot `
  --grades evals\runs\my-pilot-grades --output evals\MY-PILOT.md --reconciled
```

Only after checking the pilot, choose `--split confirmation`. An initial bounded
sample uses `--limit 40`; the full confirmation split has 186 cases. Missing
commit objects stay missing cases, never replacement PRs.

Run `harness.monitor` in a second terminal while the runner operates:

```powershell
& $python -m harness.monitor `
  --manifest evals\aacr-manifest.json `
  --source evals\runs\sources\positive_samples.json `
  --runs evals\runs\my-confirmation --grades evals\runs\my-confirmation-grades `
  --report evals\MY-CONFIRMATION-LIVE.md --workers 2 --reconciled
```

The monitor grades completed pairs, checks tool failures/adoption/budget
exhaustion, and refreshes Markdown plus JSON every 30 seconds. Its default
deadline is 180 minutes; adjust explicitly for larger sweeps. It exits when
all scheduled pairs reach terminal states.

With `--reconciled`, the live view separates measurement, usable content and
strict response-format validity. Missing unscored categories remain explicit
format failures without erasing useful findings or measured cost. Original
result files are not overwritten. Missing/unsafe telemetry is never repaired
by guessing.

For a judge repeat, use a fresh output directory and `--repeat 1`. Candidate
order is changed deterministically while arm labels and metrics remain hidden.
Keep repeat results separate; do not select the most flattering judgment.

## Artifacts and replay

Each arm stores an invocation, PID/start time, raw CLI JSONL events, authoritative
usage JSON, final findings, tool-call arguments/results, stderr and summary.
Each pair has a supplied/effective revision scope; each judgment stores its
blinded input, private arm mapping, decisions, model usage and counted matches.
`experiment.json` lists every planned case.

Raw artifacts and third-party Git objects live under ignored `evals/runs/`.
Versioned reports are reproducible from those artifacts but are not a substitute
for them. Keep the run directory when sharing results internally; inspect/redact
CLI diagnostics before sharing outside the authorized environment.

The committed `EVIDENCE-PILOT.json`, `EVIDENCE-GATE.json` and `EVIDENCE-HOLDOUT.json` add portable
findings, native usage projections, judgments, tool arguments and artifact
hashes without raw debug logs, API IDs or source-code tool bodies. Generate an
equivalent bundle with `harness.export`; it rejects recognized
credential patterns rather than silently redacting evidence.

Completed runs are not repeated on resume. A partial run requires a new explicit
attempt directory; the harness refuses to overwrite it. Reports reject duplicate
task/arm attempts so best-of-N cannot accidentally enter the headline.
Reports also verify every grade against the actual reviewer answers and
recompute its counts from the saved one-to-one judgments; stale grades from
another attempt cannot silently enter a report.

If presentation JSONL is malformed but a uniquely identified native session
journal and successful terminal record exist, the journal can be used with an
explicit recovery record. `harness.grade_recovery` recovers an existing
judge call into a **different** directory, without another model request.
Wrapper timing is left unavailable when it was never captured; CLI session
duration is not silently substituted.

Verify a portable bundle without making any model calls:

```powershell
& $python -m harness.verify `
  --bundle evals\EVIDENCE-HOLDOUT.json --report evals\HOLDOUT-LIVE.json `
  --manifest evals\aacr-manifest.json `
  --dataset evals\runs\sources\positive_samples.json
```

This checks dataset/report hashes, native usage arithmetic, tool membership,
reviewer/judge mappings, one-to-one scores and aggregate totals. It is an
integrity/reproducibility check, not third-party attestation of billing.

## Interpreting results

- Total input includes cached and repeated context; retrieval-output tokens do not.
- Report uncertainty, quality, incomplete coverage, adoption and cache effects
  alongside savings.
- Same zero quality is not demonstrated non-inferiority.
- Positive annotations include subjective or questionable recommendations.
  Correct novel findings can be unmatched.
- Strict five-line localized matches and same-file semantic matches are separate.
  One-to-one maximum matching prevents repeated findings inflating recall.
- The first scope smoke and v2 logging-race attempts are retained as diagnostics,
  not mixed into the repaired pilot or confirmation results.
- [The annotation audit](ANNOTATION-AUDIT.md) documents concrete source/API
  counterexamples without changing either arm's reference denominator.

There are no changes to product features in this evaluation harness.
