# Evaluation results: lower reported cost and leaner review context

**Completed 2026-09-19. Product: `8b812d4`. Model: GPT-5.6 Sol, medium reasoning,
default context. No product features were changed.**

## Efficiency highlights

The independent holdout provides a reproducible, audited view of gita's
efficiency in agent-driven code review: **135 paired reviews across 46
repositories**, with the same model and review prompt in both arms.

- **23.1% fewer reported Copilot credits** per review, with a 95% interval of
  **18.0% to 27.1%** in the measured environment.
- **18.7% less serialized tool-output text**, measured in diagnostic tokens.
- **7.5% fewer model input tokens** as an observed point estimate.
- **100% gita invocation** across eligible treatment reviews.

These results demonstrate a useful reported-cost signal and more compact
retrieved evidence, while providing concrete traces to guide the next round
of workflow improvements.

## Scope and interpretation

Credit, token and quality results answer different questions. The evidence
supports the reported-credit improvement in this environment, but does not
yet establish a general claim of fewer tokens at the same task-solving rate:

- Input tokens are 7.5% lower as a point estimate, but the 95% interval includes
  no improvement.
- Macro reference-issue recall meets the predeclared five-percentage-point
  non-inferiority margin.
- PR-level reference detection has a lower point estimate for gita, and a
  meaningful regression cannot be ruled out.
- The benchmark's annotations are not executable task ground truth, and some
  audited annotations are demonstrably problematic.

Keep those distinctions when communicating the results: a reported-credit
improvement is not the same as "23% fewer tokens at equal accuracy."

## Benchmark coverage and reproducibility

The frozen AACR snapshot contains **196 PRs from 50 repositories**, across ten
language labels. All 196 were scheduled:

| Cohort | Scheduled PRs | Valid paired comparisons | Disposition |
|---|---:|---:|---|
| Instrumentation pilot | 10 | 9 | One unavailable pinned comparison |
| Balanced gate | 40 | 40 | Four PRs per language, 30 repositories |
| Independent final holdout | 146 | 135 | Ten unavailable pins; one baseline MCP initialization failure |
| **Total** | **196** | **184** | **370 reviewer attempts with native usage records** |

The missing baseline's charge and its partner's execution remain in the
[all-attempt coverage ledger](COVERAGE.json). They are not zero-cost successes.
The 40-case gate justified running the untouched remainder; it is not pooled
into the final inferential claim.

All-attempt reviewer input was **57,371,340 tokens**, including repeated and
cached context, with **11,297.32 reported credits**. These totals include the
ineligible pair, but exclude historical research, aborted calibration versions,
and judging. They are CLI-reported units, not an independently reconciled invoice.

## Independent holdout: 135 pairs, 46 repositories

Intervals use 10,000 repository-cluster bootstrap resamples. Positive reduction
means gita used less. All cache states and valid reviewer content are retained.

| Metric | Baseline | Gita | Effect, 95% interval |
|---|---:|---:|---|
| Mean model input tokens | 163,235 | 150,922 | 7.5% reduction **[-1.8%, 14.9%]** |
| Mean input + output tokens | 166,483 | 154,177 | 7.4% reduction **[-1.8%, 14.6%]** |
| Mean reported credits | 35.94 | 27.64 | 23.1% reduction **[18.0%, 27.1%]** |
| Macro per-PR reference recall | 10.00% | 9.69% | -0.31 pp **[-1.64, +1.15 pp]** |
| Same-file semantic recall | 10.71% | 11.12% | +0.42 pp **[-0.88, +1.89 pp]** |
| PRs with at least one reference match | 64/135 (47.4%) | 57/135 (42.2%) | -5.19 pp **[-11.57, +0.79 pp]** |
| Total localized reference matches | 77/1,058 | 69/1,058 | Descriptive; fewer matched annotations with gita |
| Reference-agreement precision | 30.2% | 28.4% | Not verified real-world precision |
| Gita invocation | Not installed | 135/135 | 100% invocation, not proof of utility |

The macro recall margin was declared before outcomes. Passing that particular
margin does **not** establish equality, preserve every quality metric, or prove
unchanged PR success. In particular, the PR-detection interval does not exclude
a substantial loss.

Input tokens per matched reference were **286,191 baseline versus 295,281 gita**,
3.2% higher with gita. Credits per matched reference were **63.01 versus 54.07**.
These descriptive utility-normalized figures reinforce why token and credit
claims must remain separate.

Full tables: [holdout report](HOLDOUT-LIVE.md).
Per-task records: [CSV](HOLDOUT-TRACES.csv) / [JSON](HOLDOUT-TRACES.json).

## Cache and host sensitivity matter

The host slept overnight. Six active gita arms have approximately 7.5 hours of
sleep included in raw elapsed time. One separately recovered presentation-stream
failure lacks wrapper timing. None of those values was replaced with a guessed
duration.

| Sensitivity cohort | Pairs | Input reduction | Reported-credit reduction |
|---|---:|---:|---:|
| All measured holdout pairs (primary) | 135 | 7.5% | 23.1% |
| Excluding six interrupted **whole pairs** | 129 | 7.2% | 24.7% [19.3%, 28.9%] |
| Completed before resume | 46 | 3.0% | 3.6% [-4.4%, 11.4%] |
| Both arms started after resume | 83 | 9.3% | 32.7% [27.5%, 37.3%] |

Cache accounting changed visibly across the interruption. The before/after
subsets also contain different PRs, so this is a diagnostic stratification, not
a causal test of the cache. The credit result is **environment- and
cache-dependent**, not a universal saving guarantee.

Among timing-complete, uninterrupted pairs, the wall-time point reduction is
0.9%, with interval **[-4.0%, 5.5%]**. No latency improvement is established.

[Environment evidence](ENVIRONMENT.json) |
[Complete sensitivity output](HOLDOUT-SENSITIVITY.json)

## What the traces tell us

These are descriptive findings, not outcomes used to select tasks:

- Serialized evidence output is **18.7% smaller** with gita, while total model
  input is only 7.5% smaller. Tool-output compression is not the end-to-end metric.
- **115/135** gita reviewers also called raw diff; **90/135** received a truncated
  first gita answer.
- The evidence-call ceiling was reached in **65 baseline versus 51 gita** cases.
  Budget-limited review is a material scope limitation.
- Some entity IDs were guessed by the model rather than copied from advertised
  IDs. Failures consumed tokens and were retained.
- Effects vary by language and task. The nine-case pilot actually cost more
  with gita; it is preserved rather than hidden behind the later gate result.

The actionable hypothesis is that review-wide fallback and repeated context
partly offset compact structural evidence. The traces support investigating
that mechanism; they do not prove a particular product fix.

## Evaluation engineering delivered

1. **Wrong PR ranges:** 150/196 supplied source/head pairs required merge-base
   correction. A first smoke otherwise reviewed 19,718 changed lines for a
   nominal 109-line case.
2. **Token accounting:** use one native usage export; verify cache decomposition
   and model identity. Never sum duplicate debug-log objects or turn missing
   usage into zero.
3. **Fair execution:** identical task prompt, fresh CLI home, no shell/web,
   custom instructions or ambient MCPs; common read-only evidence tools, with
   only gita diff/show/expand added to treatment.
4. **Quality:** blinded structured semantic judgments plus deterministic
   one-to-one matching. No reference-assisted path/line repair.
5. **Failure accounting:** missing unscored categories are visible format
   failures, not lost cost or erased useful findings.
6. **Concurrency and presentation:** locked tool-log writes; verified native
   session-journal recovery when CLI presentation redaction damaged JSON.
   The affected reviewer and judge were recovered **without new model calls**.
7. **Auditability:** all planned tasks, errors, prompt/config hashes, source
   pins, per-call records, grade-answer provenance and confidence intervals
   are available.

The prior implementation also contained arm-specific prompts, label-assisted
location repair and a semantic parser that could accept explicit negatives.
See [the historical audit](PRIOR-AUDIT.md).

## Quality checks and interpretation

- All **1,419 accessible reference coordinates** were checked against pinned
  source; all are in bounds. One inverted range is normalized explicitly.
- The [annotation audit](ANNOTATION-AUDIT.md) identifies an IPv4 byte-order
  allegation contradicted by .NET documentation and a runtime check, as well
  as pre-existing concerns and a localization false negative.
- Judge repeats agreed on **71/71 pilot**, **207/208 gate**, and **95/95 holdout**
  pairwise decisions. The one disagreement affected semantic-only scoring,
  not localized matches. This demonstrates consistency, not ground-truth truth.
- Reviewer and judge use the same model family. Public-benchmark contamination
  and correlated model errors cannot be ruled out.
- This is a controlled **code-review** experiment with a 40-evidence-call budget.
  It does not measure bug-fixing test success, history reuse, or all nine
  product tools. No benchmark code was executed as a correctness oracle.
- The control has the four documented read primitives, not unrestricted native
  Git/Copilot capabilities such as a separate `git diff --stat` command.
  Production-baseline claims require testing that broader tool surface too.

## Defensible external wording

> In a controlled GPT-5.6 Sol code-review evaluation on 135 eligible held-out
> AACR PRs, gita reduced reported Copilot credits by 23.1% in the measured
> environment. Macro annotation recall remained within a predeclared
> five-percentage-point non-inferiority margin. Input-token reduction and
> unchanged PR-level success were not established; cache behavior and benchmark
> annotation quality limit generalization.

Do **not** shorten this to "23% fewer tokens at equal accuracy."

## Next development opportunities

- Diagnose raw fallback and context re-reading using the per-task traces before
  changing ranking or adding features.
- Test a separately frozen history/reuse workload: that important product value
  was not measured here.
- Use independently validated outcomes or executable tests for a genuine
  task-completion claim. Do not optimize against questionable annotations.
- Run temporal blocks/repetitions with explicit cache observations if credit
  savings will be a central product claim.

The current experiment is complete. Further model runs should test a new,
declared hypothesis, not continue until the token interval becomes favorable.

## Reproduce and inspect

[Commands and artifact guide](README.md) |
[Frozen protocol](PROTOCOL.md) |
[Decision log](LIVE.md) |
[Coverage ledger](COVERAGE.json) |
[Portable pilot evidence](EVIDENCE-PILOT.json) |
[Portable gate evidence](EVIDENCE-GATE.json) |
[Portable holdout evidence](EVIDENCE-HOLDOUT.json)

Portable evidence includes actual findings, native usage projections, judge
decisions, tool arguments and source/output hashes. Raw CLI/debug journals and
third-party Git objects remain local under ignored `evals/runs/`; they are not
deleted. Credentials, API call identifiers and source-code tool bodies are not
included in the portable bundles.

Validation: **144 targeted tests passed** across the new harness, legacy
evaluation code and product MCP tests. Portable verification independently
reproduced all **184 paired grades, 368 arm usage totals and 12,256 tool-call
records**, without new model calls. Deliberately corrupted token totals,
grade counts and baseline tool membership were rejected. The repository-wide
non-slow suite was not completed; no full-suite claim is made.
