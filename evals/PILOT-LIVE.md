# Paired AACR evaluation results

Generated: 2026-09-19T06:21:16.474526+00:00. Model: GPT-5.6 Sol / medium / default.

Planned pairs: **10**; complete measured pairs: **9**; incomplete/invalid: **1**; measured but ungraded: **0**.

Resolved merge-base adjustments: **7**.

Positive savings mean gita used less. Costs below are conditional on both arms having valid measured runs; incomplete pairs are NOT zero cost. Cached context is included in input tokens. No cache outliers are removed.

## Pilot

9 PRs, 9 repositories, 9 graded pairs.

| Metric | Baseline | Gita | Reduction [95% cluster interval] | Paired n |
|---|---:|---:|---:|---:|
| Mean input_tokens | 104,285.67 | 151,936.11 | -45.7% [-86.5%, -21.8%] | 9 |
| Mean total_tokens | 106,800.00 | 154,959.00 | -45.1% [-85.0%, -21.6%] | 9 |
| Mean output_tokens | 2,514.33 | 3,022.89 | -20.2% [-41.7%, -3.8%] | 9 |
| Mean reported_credits | 22.77 | 28.21 | -23.9% [-47.3%, -8.0%] | 9 |
| Mean wall_seconds | 68.77 | 87.19 | -26.8% [-54.6%, -5.9%] | 9 |

| Quality (reference agreement, not executable task success) | Baseline | Gita |
|---|---:|---:|
| macro_recall | 6.5% | 9.6% |
| micro_recall | 5.0% | 5.0% |
| semantic_macro_recall | 13.8% | 14.3% |
| agreement_precision | 21.4% | 15.8% |
| agreement_f1 | 8.1% | 7.6% |
| adoption | 0.0% | 100.0% |
| matched | 3 | 3 |
| generated | 14 | 19 |
| references | 60 | 60 |
| prs_with_detection | 3 | 2 |
| prs_with_all_references | 0 | 0 |
| format_failures | 0 | 0 |
| content_failures | 0 | 0 |

Macro recall delta: **+3.1 pp** (95% CI [-1.9 pp, +11.1 pp]).
Input-token reduction supported: **False**.
Recall non-inferiority at predeclared -5 percentage-point margin: **True**.
Zero-match quality floor warning: **False**.

These checks do not turn annotation agreement into actual task completion.

PRs with at least one reference match, rate delta: **-11.1 pp** (95% CI [-33.3 pp, +0.0 pp]).
This detection proxy is separate from macro issue recall; do not use the macro non-inferiority result to claim equal PR success.

## Confirmation

No completed paired results yet.

## Confirmation by language

| Language | Pairs | Input reduction | Macro recall delta |
|---|---:|---:|---:|

## Limitations

- Public benchmark contamination cannot be ruled out.
- Same-model semantic judge; inspect saved judgments and repeat audits.
- Unmatched findings can be valid novel issues; agreement precision is not true precision.
- This tests isolated code review, not fixing bugs, test pass rates or history reuse.
- Small samples and repository clustering can leave wide intervals.
- Pilot is diagnostic and excluded from confirmation claims.
- Raw runs are local and ignored by Git; versioned aggregates contain no credentials.
