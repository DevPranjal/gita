# Table 4: Temporal-Leakage Structural Audit & Negative Controls

## 1. Structural Cutoff Verification (Pre-Indexed AACR Benchmark)

- **PRs audited:** 151 (142 indexed, 108 exact `base_sha` sequence match)
- **PRs where `head_sha` sits strictly after `base_sha` in SQLite:** 133 / 142
- **Median / Total post-cutoff commits present in SQLite:** 2.0 / 487
- **Total post-cutoff material entity events present in SQLite:** 7,377
- **Observed `gita_strict` temporal boundary violations (`seq > base_seq`):** **0 / 453 queries (0.00%)**

## 2. Three-Arm Negative Controls (Strict vs. Leaky vs. Permuted)

### Task: `lofo_impact` (n=471 queries across 116 PRs)

| Arm | MRR (95% CI) | Recall@5 (95% CI) | Recall@4k (95% CI) | Density@4k |
|---|---:|---:|---:|---:|
| `gita_permuted` | 0.0059 [0.0020, 0.0115] | 0.0064 [0.0000, 0.0149] | 0.0361 [0.0191, 0.0531] | 0.0017 |
| `gita_strict` | 0.0748 [0.0549, 0.0956] | 0.1062 [0.0786, 0.1338] | 0.1338 [0.1040, 0.1635] | 0.0287 |
| `gita_leaky` | 0.4303 [0.3890, 0.4755] | 0.4756 [0.4331, 0.5223] | 0.4883 [0.4459, 0.5350] | 0.2248 |

**Paired Bootstrap Contrasts (2,000 resamples):**
- **Leakage Inflation (`gita_leaky - gita_strict`)**: MRR `+0.3555` (95% CI `[+0.3161, +0.3986]`, p=`0`), Recall@5 `+0.3694` (p=`0`), Recall@4k `+0.3546` (p=`0`)
- **True Evolutionary Signal (`gita_strict - gita_permuted`)**: MRR `+0.0689` (95% CI `[+0.0485, +0.0897]`, p=`0`), Recall@5 `+0.0998` (p=`0`), Recall@4k `+0.0977` (p=`0`)

### Task: `supporting_context` (n=49 queries across 49 PRs)

| Arm | MRR (95% CI) | Recall@5 (95% CI) | Recall@4k (95% CI) | Density@4k |
|---|---:|---:|---:|---:|
| `gita_permuted` | 0.0000 [0.0000, 0.0000] | 0.0000 [0.0000, 0.0000] | 0.0000 [0.0000, 0.0000] | 0.0000 |
| `gita_strict` | 0.0047 [0.0000, 0.0128] | 0.0000 [0.0000, 0.0000] | 0.0306 [0.0000, 0.0816] | 0.0035 |
| `gita_leaky` | 0.0115 [0.0000, 0.0285] | 0.0204 [0.0000, 0.0612] | 0.0510 [0.0000, 0.1122] | 0.0041 |

**Paired Bootstrap Contrasts (2,000 resamples):**
- **Leakage Inflation (`gita_leaky - gita_strict`)**: MRR `+0.0068` (95% CI `[+0.0000, +0.0204]`, p=`0.759`), Recall@5 `+0.0204` (p=`0.759`), Recall@4k `+0.0204` (p=`0.759`)
- **True Evolutionary Signal (`gita_strict - gita_permuted`)**: MRR `+0.0047` (95% CI `[+0.0000, +0.0128]`, p=`0.255`), Recall@5 `+0.0000` (p=`1`), Recall@4k `+0.0306` (p=`0.255`)
