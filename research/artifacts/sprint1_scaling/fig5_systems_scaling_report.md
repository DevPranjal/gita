# Figure 5 & Systems Scaling Report (`DevPranjal/gita#23`)

## 1. Storage Footprint Across Indexed AACR Repositories

- **Repositories audited:** 142
- **Total Gita SQLite footprint:** 65737.62 MB vs. 12867.35 MB `.git` total
- **Median / p95 / Max index size:** 216.91 MB / 1773.31 MB / 2301.53 MB
- **Median index-to-`.git` size ratio:** 1234.38%
- **Total material evolutionary events indexed:** 122,761

## 2. Cold vs. Incremental Indexing Latency

- **Initial cold build** (20 modules / 100 entities): `4198.4 ms`

| Delta Commits | Cumulative Commits | Update Time (ms) | ms / Commit | Index Size (MB) |
|---:|---:|---:|---:|---:|
| 1 | 2 | 2240.6 | 2240.64 | 1.051 |
| 10 | 12 | 2785.6 | 278.56 | 2.160 |
| 50 | 62 | 3864.1 | 77.28 | 5.340 |
| 500 | 562 | 21837.3 | 43.67 | 37.102 |

## 3. Core MCP / API Tool Latency (n=12 Stratified AACR Repos)

| Tool | Cold p50 (ms) | Cold p95 (ms) | Warm p50 (ms) | Warm p95 (ms) | Warm p99 (ms) |
|---|---:|---:|---:|---:|---:|
| `diff` | 996.3 | 2235.2 | 565.2 | 1476.1 | 1498.8 |
| `related` | 18.7 | 66.0 | 11.5 | 90.9 | 118.9 |
| `impact` | 35.5 | 153.4 | 17.5 | 47.5 | 49.8 |
| `context` | 90.8 | 326.6 | 36.7 | 134.6 | 142.6 |
| `hotspots` | 91.8 | 153.1 | 97.7 | 177.6 | 203.6 |
| `history` | 55.3 | 105.5 | 46.2 | 104.4 | 107.1 |

- **27-call realistic MCP agent session replay** (p50 / p95 total wall time): **1358.8 ms / 1566.0 ms** (mean **49.0 ms/call**, well below the 2.0 s target).

## 4. Concurrent SQLite WAL Reader Scaling (`google-gemini__gemini-cli__4163`, 74.164 MB index)

| Threads | Total Queries | Wall (s) | Throughput (QPS) | p50 (ms) | p95 (ms) | Busy/Other Errors |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 8 | 0.500 | 15.99 | 33.8 | 148.4 | 0 |
| 2 | 16 | 0.954 | 16.78 | 48.2 | 271.1 | 0 |
| 4 | 32 | 2.562 | 12.49 | 75.5 | 1354.8 | 0 |
| 8 | 64 | 12.052 | 5.31 | 152.7 | 4495.2 | 0 |
| 16 | 128 | 25.578 | 5.00 | 287.6 | 9277.0 | 0 |

## 5. Economic Cost-Amortization Model

Assumptions: cold build `8.5s`, incremental update `0.04367s`, local/CI CPU `$0.08/hr`, `8,500` prompt tokens saved per PR.

| LLM Pricing Tier | Cold Index Cost | Token Savings / PR | Break-Even PRs | Net Savings / 1,000 PRs |
|---|---:|---:|---:|---:|
| Fast / Mini ($0.50 / 1M tok) | $0.000189 | $0.00425 | 0.044 PRs | $4.25 |
| Standard Frontier ($3.00 / 1M tok) | $0.000189 | $0.02550 | 0.007 PRs | $25.50 |
| Reasoning / Opus ($15.00 / 1M tok) | $0.000189 | $0.12750 | 0.001 PRs | $127.50 |
