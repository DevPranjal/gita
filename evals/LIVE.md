# Evaluation investigation: live log

## Contract

Started 2026-09-18 (UTC), branch `eval/honest-paired-20260919`.
Product baseline: `8b812d4` (`origin/main` at investigation start).
Goal: measure token reduction **without sacrificing task success**, not optimize
for a favorable headline. Requested inference model: `gpt-5.6-sol`.

Raw runs will live under ignored `evals/runs/`; protocols, reproducible code,
tests, aggregate results and decisions will be versioned here. No credentials
or third-party source checkouts will be committed.

## Decisions and observations

### 2026-09-18T20:21Z - Setup

- Local `main` was seven commits behind upstream. Created the evaluation branch
  directly from upstream rather than evaluate an obsolete product surface.
- Preserved unrelated untracked presentation/browser directories.
- Found `origin/prachi/evals`, local `eval/aacr-main-audit`, and public
  `DevPranjal/gita` evaluations. No branch literally named `min` exists;
  inspect the existing local audit and main evaluations as the likely reference,
  and keep that interpretation explicit.
- The supplied slide gives credit rates, not measured token results. Any derived
  credit estimates will separate input, cached input and output, and will not be
  described as actual billing.
- Scale gate: validate telemetry, arm isolation, benchmark integrity and grading
  on a pilot. A weak product result is not a harness failure and will not be
  excluded or silently tuned away.

### 2026-09-18T20:28Z - First pilot stopped: benchmark scope defect

- Requested GPT-5.6 Sol works; usage export reconciles exactly, including cache
  writes. An empty CLI tool allowlist does NOT remove built-ins; the harness
  instead uses a nonempty explicit allowlist and audits exposed schemas.
- 22 harness tests pass. Four common evidence tools are isolated correctly:
  no shell, web, user MCPs, labels or other arms are accessible.
- **Stopped the first pilot before completion.** Its first raw diff showed
  workflow reversions unrelated to the intended PR. The dataset's nominal
  `source_commit` is a later base-branch tip, not necessarily an ancestor of its
  `target_commit`. Blindly following the official converter's base/head mapping
  produced 285 files / 19,718 changed lines for a nominal 109-line case.
- Concrete evidence: `lvgl/lvgl` PR 7602; supplied source `5f41926f...` is
  2025-01-30, supplied target `a0067e39...` is 2025-01-14. GitHub's comparison
  resolves merge-base `3f13398673c810ce5b3f7b21a7b89753f5e9ba97`, just two files
  for that pinned target. The final live PR head is different again; do NOT
  silently replace the benchmark target with the current PR head.
- Fix before further inference: derive and persist each pinned pair's merge
  base, fetch that exact commit, and review merge-base -> supplied target.
  Audit reference paths/line ranges and report inconsistencies. Preserve the
  aborted `pilot-v1-one` attempt; do not score it as product success/failure.

### 2026-09-18T20:36Z - Second instrumentation defect found, not hidden

- First scope-correct pair completed. Baseline/gita returned the same substantive
  finding, but neither matched the benchmark's two annotations. Lower tokens
  here are NOT yet a task-success claim. The blinded grader correctly assigned
  both zero reference recall rather than rewarding shared keywords.
- C# pilot found the same port-sign-extension issue in both arms. The finding
  was anchored to the IPv4 implementation at line 40 and explicitly also named
  IPv6 at line 62; the annotation anchors only line 62. Strict localized recall
  is zero, semantic same-file recall nonzero. Keep both metrics rather than
  changing tolerance to favor either arm.
- ClickHouse pilot's supplied target commit is unavailable (GitHub commit and
  compare endpoints return 404); today's PR has a different head. Record as
  preparation failure, not an easy replacement task.
- A Go pilot final answer and usage were valid but its tool-log JSONL was
  corrupted by concurrent writes from MCP worker threads. Stopped the remaining
  v2 batch. Preserve all attempts; do not treat a parsing error as zero tokens
  or count an unverified trace as valid.
- Add a process-wide append lock and a 100-event concurrent-large-write
  regression test. Accept native Windows relative paths in evidence reads
  (after normalization and traversal validation) in BOTH arms; v2's strict
  slash-only API created needless tool failures.
- Restart the SAME frozen pilot sample as v3. No product feature/prompt changes,
  no outcome-based task replacement, no pooling v2 and v3 for a headline.

## Current phase

**Completed.** All 196 scheduled PRs are accounted for; evaluation and artifact
validation are finished. Start with [RESULTS.md](RESULTS.md). The final
[holdout tables](HOLDOUT-LIVE.md) retain the live-report filename for provenance.

### 2026-09-18T20:40Z - Guard against a vacuous quality claim

- Early v3 results are **not favorable**: gita can use more total input on
  small PRs. Keep these results; do not replace tasks or report v2's more
  flattering realization.
- Added a report guard: equal zero annotation matches must not be described as
  demonstrated quality non-inferiority, even when a degenerate bootstrap
  interval says [0, 0]. A zero-match floor warning is mandatory.
- Running an availability/merge-base audit of ALL 196 frozen PRs before scaling.
- Confirmation will initially use the first 40 hash-stratified non-pilot tasks,
  covering all ten language labels. Instrumentation reliability, not positive
  savings, is the scale gate. No confirmation outcomes have been observed.

### 2026-09-18T20:47Z - Bounded confirmation gate passed

- Availability audit: **185/196** pinned comparisons resolve; **150** require
  a merge-base correction. Eleven unavailable comparisons remain documented.
- Pilot v3: at least six complete measured/graded pairs, no malformed telemetry,
  explicit exposure audits and nonzero reconciled usage in both arms. Ordinary
  model mistakes (invalid offsets, empty searches) are visible, not retried away.
- Reordered blinded judge check: **71/71** pairwise decisions agree across six
  PRs; five of those six actually changed candidate order. No score changes.
  This is consistency evidence, not evidence that every annotation is true.
- Current pilot effect is unfavorable on cost (about 45% more model input for
  gita on the first six completed pairs), with somewhat higher annotation recall.
  A full promotional claim is not supported. Run the PREDECLARED 40-case
  confirmation to resolve whether that observation generalizes; do not run
  all 186 merely hoping the sign will flip.
- Confirmation uses four independent task workers, justified by successful
  two-worker pilot operation and ample available local resources. Each pair
  still executes arms serially in seeded order. No dataset, prompt, model,
  evidence budget or product changes based on pilot outcomes.

### 2026-09-18T20:53Z - Separate model formatting from measurement failure

- First confirmation schema failure: a baseline reviewer returned three
  well-formed, located issues but omitted `category` on all three. Its full
  usage and tool traces remain valid. Dropping this pair would bias both cost
  and quality; treating its issues as nonexistent would artificially favor gita.
- Add explicit offline reconciliation, WITHOUT another reviewer call and
  WITHOUT overwriting the original result: independently validate telemetry and
  tool exposure, record strict `format_valid`, and separately validate the
  fields actually needed for issue matching (path, side, lines, title, body).
- Category prediction was never a scored endpoint; missing categories remain
  missing, visibly count as format failures, and are not guessed. Usable issue
  content is still graded. Unusable content counts as zero recall; measurable
  cost is retained. Corrupt/missing telemetry remains a measurement failure.
- Confirmation reviewer protocol is unchanged. Final reporting will show raw
  formatting failures and reconciled content-quality/cost coverage explicitly.

### 2026-09-18T21:22Z - Forty-case gate complete; independent full holdout

- **40/40 paired cases, 80/80 measured reviews, 40/40 graded pairs**, covering
  30 repositories and four PRs per language. Three missing-category format
  failures are retained (baseline 2, gita 1); all review content is usable.
- Input: **21.0% less**, 95% repository-cluster interval **[-1.1%, 38.8%]**.
  This is promising but does NOT yet resolve the input-token effect.
- Reported credits: **13.6% less**, interval **[1.3%, 24.5%]**.
  Macro reference recall: **14.14% vs 14.34%**, delta +0.21 points,
  interval **[-3.8, +4.3] points**. Gita adoption: **100%**.
- Micro recall is lower for gita (29 vs 25 matched annotations); do not conceal
  that behind the macro score. Latency is inconclusive. This is not a claim of
  equal executable task success.
- All **353 reference coordinates** across the nine available pilot PRs and
  forty gate PRs resolve in bounds at the correct revisions. That does not
  validate annotation semantics; see the documented .NET counterexample.
- Data-backed scale decision: evaluate the **remaining 146 previously frozen
  tasks** as a disjoint, fixed-size final holdout. This addresses uncertainty
  rather than re-running favorable cases. Ten are known unavailable from the
  full-dataset preflight and remain in coverage. Do not stop on a favorable
  interim result. Keep this holdout's inference separate from the gate cohort.
- Increase task concurrency from four to six only for the new cohort: prior
  runs were reliable and the host has about 40 GB free memory. Record the
  changed concurrency; do not pool latency across phases.
- Live final-holdout report will be `HOLDOUT-LIVE.md`; all reviewers still use
  GPT-5.6 Sol / medium / default and the identical frozen task prompt.

### 2026-09-18T21:27Z - Holdout monitoring notes

- Checked all frozen instances for repeated PR URLs or duplicate effective
  `(repo, merge-base, head)` changes: **zero duplicate groups**. Cohorts do not
  accidentally re-use a prior PR under a different task ID.
- A repository-wide non-slow test run was briefly started, then stopped after
  about two minutes to avoid adding unnecessary CPU load during timed trials.
  Do not claim the full suite passed. Focused evaluation/legacy/MCP tests have
  passed; the brief overlapping load is another reason not to overstate latency.
- Final holdout live reporting now reconciles schema compliance separately
  from valid measurement automatically; it does not hide failed-format costs.

### 2026-09-18T21:36Z - Judge repeat and holdout trace audit

- Gate judge repeat on the first ten fixed cases: **207/208 decisions agree**
  (99.52%). One baseline candidate/reference comparison changed from same to
  different; it affects same-file semantic recall but not strict localized
  matches. Preserve the original grade and publish the disagreement rather
  than choosing the favorable judgment.
- The final holdout is still running to its fixed endpoint. At 23 completed
  pairs there are no invalid measurements or grades. Do not interpret interim
  confidence flags as a stopping rule.
- Logs expose ordinary tool failures: guessed `::<module>` IDs not found,
  attempts to expand non-container paths, invalid pagination offsets and
  exhaustion of the 40-evidence-call budget. They consume time/tokens and
  remain in results. No product or prompt edits are being made mid-holdout.

### 2026-09-19T05:25Z - Host slept overnight; recover without hiding it

- Windows power events confirm sleep from **2026-09-18 21:46:53 UTC** to
  **2026-09-19 05:20:15 UTC**. This explains the apparent seven-and-a-half-hour
  log gap; the experiment was not actively progressing during that interval.
- Six active gita arms resumed and completed with roughly 27,200-second raw
  wall times. Their token usage, content and tool audits are valid, but their
  latency is NOT normal inference time. Exact task IDs are in
  [ENVIRONMENT.json](ENVIRONMENT.json).
- The monitor's elapsed deadline expired on wake. Restarted it on the same
  artifacts; the reviewer runner continued. **No reviewer reruns, no dropped
  failed cases, no guessed subtraction from elapsed time.**
- Keep all runs in primary token/credit/quality results. Publish a separate
  interrupted-pair sensitivity analysis and withhold an unqualified latency
  claim. Some resumed requests use HTTP fallback and post-wake cache accounting
  differs; cache detail reporting remains present, so retain actual counters.
- Checked the three failed `::<module>` lookups: those exact IDs were NOT
  advertised in preceding gita change records. They were model-generated
  guesses, not evidence that the harness or product returned invalid IDs.

### 2026-09-19T05:37Z - Historical audit integrated

- Read-only audit of Prachi's branch, public DevPranjal history and the prior
  local audit is complete: [PRIOR-AUDIT.md](PRIOR-AUDIT.md).
- Besides the issues independently found here, it confirmed treatment-only
  prompt instructions, scoring-time location repair using references, a judge
  parser that could accept explicit negatives, and a Git shim that changed
  requested source reads into whole diffs. These explain why prior attractive
  numbers were not trustworthy validation.
- No historical outcome numbers or permissive judge caches are imported into
  this experiment. The local prior audit had zero eligible comparative pairs.

### 2026-09-19 - Full holdout finished; final artifact reconciliation

- The runner has reached the fixed end of all 146 scheduled holdout cases.
  Ten pinned comparisons were unavailable, as anticipated by preflight.
- One baseline MCP server failed its protocol initialization handshake. It
  supplied no repository evidence. Keep the failed attempt and its measured
  charge, but do not call this a valid baseline-vs-gita comparison or retry
  until a desired answer appears.
- One gita run has a malformed line in the CLI's presentation JSONL around
  redacted/escaped response text. The CLI's own durable session journal is
  valid, contains the complete five-finding answer, and agrees with all 25
  server-side tool calls and native usage. Recover only from that verified
  session journal, with an explicit source/error record; do not repair prose,
  infer locations, or rerun the reviewer.
- That run's wrapper elapsed time was never saved after the presentation parse
  error. Keep valid token/credit/quality data, mark wrapper time unavailable,
  and expose per-metric paired denominators. The CLI session duration has a
  different boundary and is not substituted as wrapper time.

### 2026-09-19T06:15Z - Final conclusions frozen

- All 196 scheduled PRs are accounted for: **184 valid pairs**, 11 inaccessible
  pinned comparisons, and one infrastructure-invalid pair. **370 reviewer
  attempts** have native usage records. No low-scoring reviewer was rerun.
- Final independent holdout: **135 fully graded pairs / 46 repositories**.
  Input reduction **7.5% [-1.8%, 14.9%]** is not conclusive. Reported-credit
  reduction **23.1% [18.0%, 27.1%]** is observed but cache/environment dependent.
- Macro annotation recall delta **-0.31 pp [-1.64, +1.15]** meets the declared
  margin. PR-level reference detection falls from **64/135 to 57/135**;
  delta **-5.19 pp [-11.57, +0.79]** does not establish equal PR success.
  These distinctions are prominent in [RESULTS.md](RESULTS.md).
- Final judge repeat: **95/95** pairwise decisions agree on the first ten
  held-out cases. The recovered reviewer and judge presentation failures used
  their existing native journals, with **zero additional model calls**.
- Portable evidence bundles retain findings, native usage, judgments and
  tool/source hashes. Raw diagnostic logs and Git objects remain local.
- Model evaluation is finished. Final work is repository validation, artifact
  consistency checks and committing only the evaluation branch changes.

### 2026-09-19 - Verification complete

- **144 targeted tests passed.** No claim is made that the interrupted broad
  non-slow suite completed.
- The portable verifier reproduced **184 paired grades, 368 arm usage totals
  and 12,256 tool-call records** from published bundles plus the pinned dataset,
  with zero model requests.
- Negative integrity probes correctly reject changed token totals, changed
  match counts and a gita tool inserted into a baseline trace.
- The full decision trail, negative pilot, gate, independent holdout, failures,
  host interruption, sensitivity analyses and sanitized evidence are retained.
