# Paired AACR evaluation results

Generated: 2026-09-19T06:07:10.958380+00:00. Model: GPT-5.6 Sol / medium / default.

Planned pairs: **146**; complete measured pairs: **135**; incomplete/invalid: **11**; measured but ungraded: **0**.

Resolved merge-base adjustments: **113**.

Positive savings mean gita used less. Costs below are conditional on both arms having valid measured runs; incomplete pairs are NOT zero cost. Cached context is included in input tokens. No cache outliers are removed.

**Timing warning:** some measured arms exceed the configured deadline. Raw wall time includes an environmental interruption; do not interpret it as clean model/tool latency. Runs and token costs remain included; see the environment audit and sensitivity results.

**Timing coverage:** wrapper elapsed time is unavailable for 1 arm(s). Valid token/quality data remain included; time comparisons use only complete timing pairs.

## Pilot

No completed paired results yet.

## Confirmation

135 PRs, 46 repositories, 135 graded pairs.

| Metric | Baseline | Gita | Reduction [95% cluster interval] | Paired n |
|---|---:|---:|---:|---:|
| Mean input_tokens | 163,235.04 | 150,921.63 | 7.5% [-1.8%, 14.9%] | 135 |
| Mean total_tokens | 166,482.53 | 154,177.27 | 7.4% [-1.8%, 14.6%] | 135 |
| Mean output_tokens | 3,247.50 | 3,255.64 | -0.3% [-3.8%, 3.4%] | 135 |
| Mean reported_credits | 35.94 | 27.64 | 23.1% [18.0%, 27.1%] | 135 |
| Mean wall_seconds | 69.07 | 1,285.68 | -1761.5% [-3078.0%, -618.6%] | 134 |

| Quality (reference agreement, not executable task success) | Baseline | Gita |
|---|---:|---:|
| macro_recall | 10.0% | 9.7% |
| micro_recall | 7.3% | 6.5% |
| semantic_macro_recall | 10.7% | 11.1% |
| agreement_precision | 30.2% | 28.4% |
| agreement_f1 | 11.7% | 10.6% |
| adoption | 0.0% | 100.0% |
| matched | 77 | 69 |
| generated | 255 | 243 |
| references | 1058 | 1058 |
| prs_with_detection | 64 | 57 |
| prs_with_all_references | 2 | 2 |
| format_failures | 3 | 4 |
| content_failures | 0 | 0 |

Macro recall delta: **-0.3 pp** (95% CI [-1.6 pp, +1.2 pp]).
Input-token reduction supported: **False**.
Recall non-inferiority at predeclared -5 percentage-point margin: **True**.
Zero-match quality floor warning: **False**.

These checks do not turn annotation agreement into actual task completion.

PRs with at least one reference match, rate delta: **-5.2 pp** (95% CI [-11.6 pp, +0.8 pp]).
This detection proxy is separate from macro issue recall; do not use the macro non-inferiority result to claim equal PR success.

## Confirmation by language

| Language | Pairs | Input reduction | Macro recall delta |
|---|---:|---:|---:|
| C | 14 | -13.0% | -1.4 pp |
| C# | 5 | 12.2% | +0.0 pp |
| C++ | 27 | 16.1% | -1.2 pp |
| Go | 16 | 26.1% | -1.1 pp |
| Java | 20 | 12.7% | -1.4 pp |
| JavaScript | 5 | -27.6% | +0.7 pp |
| PHP | 6 | 20.1% | +8.3 pp |
| Python | 14 | 0.6% | -2.6 pp |
| Rust | 4 | -0.4% | +11.1 pp |
| TypeScript | 24 | 0.6% | -0.2 pp |

## Limitations

- Public benchmark contamination cannot be ruled out.
- Same-model semantic judge; inspect saved judgments and repeat audits.
- Unmatched findings can be valid novel issues; agreement precision is not true precision.
- This tests isolated code review, not fixing bugs, test pass rates or history reuse.
- Small samples and repository clustering can leave wide intervals.
- Pilot is diagnostic and excluded from confirmation claims.
- Raw runs are local and ignored by Git; versioned aggregates contain no credentials.
