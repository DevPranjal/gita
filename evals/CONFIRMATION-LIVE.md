# Paired AACR evaluation results

Generated: 2026-09-19T06:21:12.785551+00:00. Model: GPT-5.6 Sol / medium / default.

Planned pairs: **40**; complete measured pairs: **40**; incomplete/invalid: **0**; measured but ungraded: **0**.

Resolved merge-base adjustments: **30**.

Positive savings mean gita used less. Costs below are conditional on both arms having valid measured runs; incomplete pairs are NOT zero cost. Cached context is included in input tokens. No cache outliers are removed.

## Pilot

No completed paired results yet.

## Confirmation

40 PRs, 30 repositories, 40 graded pairs.

| Metric | Baseline | Gita | Reduction [95% cluster interval] | Paired n |
|---|---:|---:|---:|---:|
| Mean input_tokens | 174,315.35 | 137,763.80 | 21.0% [-1.1%, 38.8%] | 40 |
| Mean total_tokens | 177,271.73 | 140,710.90 | 20.6% [-1.2%, 38.3%] | 40 |
| Mean output_tokens | 2,956.38 | 2,947.10 | 0.3% [-8.4%, 8.9%] | 40 |
| Mean reported_credits | 29.89 | 25.82 | 13.6% [1.3%, 24.5%] | 40 |
| Mean wall_seconds | 82.45 | 81.12 | 1.6% [-9.2%, 12.5%] | 40 |

| Quality (reference agreement, not executable task success) | Baseline | Gita |
|---|---:|---:|
| macro_recall | 14.1% | 14.3% |
| micro_recall | 9.9% | 8.5% |
| semantic_macro_recall | 14.4% | 14.7% |
| agreement_precision | 40.8% | 36.2% |
| agreement_f1 | 15.9% | 13.8% |
| adoption | 0.0% | 100.0% |
| matched | 29 | 25 |
| generated | 71 | 69 |
| references | 293 | 293 |
| prs_with_detection | 19 | 20 |
| prs_with_all_references | 1 | 1 |
| format_failures | 2 | 1 |
| content_failures | 0 | 0 |

Macro recall delta: **+0.2 pp** (95% CI [-3.8 pp, +4.3 pp]).
Input-token reduction supported: **False**.
Recall non-inferiority at predeclared -5 percentage-point margin: **True**.
Zero-match quality floor warning: **False**.

These checks do not turn annotation agreement into actual task completion.

PRs with at least one reference match, rate delta: **+2.5 pp** (95% CI [-5.6 pp, +10.9 pp]).
This detection proxy is separate from macro issue recall; do not use the macro non-inferiority result to claim equal PR success.

## Confirmation by language

| Language | Pairs | Input reduction | Macro recall delta |
|---|---:|---:|---:|
| C | 4 | 49.5% | -2.3 pp |
| C# | 4 | -8.3% | +0.0 pp |
| C++ | 4 | 31.2% | +8.3 pp |
| Go | 4 | 65.3% | +12.5 pp |
| Java | 4 | 1.1% | +0.0 pp |
| JavaScript | 4 | 25.9% | -4.0 pp |
| PHP | 4 | -48.3% | +0.0 pp |
| Python | 4 | -18.8% | -12.5 pp |
| Rust | 4 | 18.6% | +0.0 pp |
| TypeScript | 4 | -17.2% | +0.0 pp |

## Limitations

- Public benchmark contamination cannot be ruled out.
- Same-model semantic judge; inspect saved judgments and repeat audits.
- Unmatched findings can be valid novel issues; agreement precision is not true precision.
- This tests isolated code review, not fixing bugs, test pass rates or history reuse.
- Small samples and repository clustering can leave wide intervals.
- Pilot is diagnostic and excluded from confirmation claims.
- Raw runs are local and ignored by Git; versioned aggregates contain no credentials.
