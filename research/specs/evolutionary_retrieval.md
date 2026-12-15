# Formal Specification: Evolutionary Retrieval (`DevPranjal/gita#13`)

> **Status:** Sprint 1 Canonical Formalization Specification (Paper 1 · Track A & Track B)
> **Linked Issues:** `DevPranjal/gita#13` (Item #1), `DevPranjal/gita#14` (Item #16), `DevPranjal/gita#6` (Epic 1)
> **Implementation Grounding:** `src/gita/index/{schema.py, matching.py, coupling.py, context_pack.py, query.py}`, `evals/paper_ir/`

---

## 1. Motivation: Why Repository Retrieval Is Not Static Document Search

Modern coding agents perform localized edits, defect reviews, and impact checks inside evolving software repositories. Existing retrieval stacks treat a repository as a **static bag of text chunks** (BM25, dense code embeddings, hybrid search) or a **static snapshot dependency graph** (Tree-sitter symbol outlines, call/import graphs, RepoMap/PageRank). Both abstractions omit the defining structure of software engineering: **entities persist and co-evolve across commits even as their names, file paths, signatures, and bodies change.**

Three recurring retrieval failures expose this gap:

1. **Grep-blind cross-file and cross-language coupling:** An API handler in Python (`src/api/orders.py`) and a schema fixture, migration, or integration test in JSON/YAML/TypeScript may share zero static imports and minimal identifier overlap, yet co-change reliably whenever the domain contract shifts.
2. **Identity collapse across renames and cross-file moves:** Standard Git file/line tracing (`git log -L`) breaks when a function is moved to another file or refactored across containers; lexical indexes treat the old and new paths as unrelated documents.
3. **Uncontrolled temporal leakage in offline evaluation:** Evaluations that index a repository at `HEAD` and query historical pull requests silently leak post-cutoff fix commits, future test additions, and future co-change edges into the retrieval score — inflating apparent retrieval quality without helping a live agent at edit time $t$.

**Evolutionary Retrieval** elevates time-indexed, identity-persistent entity evolution from an ad-hoc post-processing heuristic to a first-class retrieval abstraction.

---

## 2. Formal Definition of Evolutionary Retrieval

Let a version-controlled repository have a partially ordered commit history $\mathcal{H} = (\mathcal{C}, \prec)$ with a designated first-parent publication spine $(c_0, c_1, \dots, c_T)$ where $c_s \in \mathcal{C}$ has monotonic sequence index $s \in \{0, \dots, T\}$.

**Definition 1 (Evolutionary Retrieval Task).**
Given a **cutoff commit** $t \in \mathcal{C}$ with sequence index $s(t)$, an **Evolutionary Repository Graph** $G_t = (V_t, E_t^{\text{static}}, E_t^{\text{evolution}})$ constructed exclusively from committed observations at sequence $\le s(t)$ (formalized in [evolutionary_graph_gt.md](./evolutionary_graph_gt.md)), a **structured query** $q$, and a **hard token budget** $B \in \mathbb{N}^+$ measured under a deterministic tokenizer $\tau(\cdot)$ (`cl100k_base`), an **Evolutionary Retrieval Operator**
$$R : (G_t, q, B) \longmapsto \big( (u_1, \sigma_1, \text{prov}_1), \dots, (u_k, \sigma_k, \text{prov}_k) \big)$$
returns an ordered list of live or historical entity evidence items $u_i \in V_t$ with ranking scores $\sigma_1 \ge \dots \ge \sigma_k$ and verifiable provenance records $\text{prov}_i$, subject to four hard invariants:

1. **Strict Temporal Causality ($\le t$):** $R(G_t, q, B)$ is invariant to any repository mutation, commit, or branch state strictly after $t$:
   $$\forall \Delta > 0,\quad G_t(\mathcal{H}_{\le t}) = G_t(\mathcal{H}_{\le t+\Delta}) \implies R(G_t, q, B) \text{ uses zero post-}t\text{ information.}$$
2. **Exact Token-Budget Feasibility:** The rendered context payload satisfies
   $$\sum_{i=1}^{k} \tau(\text{render}(u_i)) \le B,$$
   with deterministic overflow reporting (`omitted` count and exact continuation locators) whenever candidate evidence exceeds $B$.
3. **Cryptographic Source Verification:** Every committed source excerpt emitted in $\text{render}(u_i)$ is extracted directly from the pinned Git blob at its recorded byte span $[b_{\text{start}}, b_{\text{end}})$ and verified against the stored `blake2b-256` digest `version.source_digest` (`src/gita/index/context_pack.py::_read_verified_source`).
4. **Epistemic Typing:** Every returned edge carries an explicit provenance kind (`historical_co_change`, `structural_containment`, `semantic_diff`, `churn_hotspot`). Historical co-change is explicitly distinguished from static call/type proofs (`src/gita/index/coupling.py`).

---

## 3. Paradigm Distinction Matrix

| Dimension | Static Text Retrieval (BM25 / Dense / Hybrid) | Static Graph Retrieval (AST / Call & Import Graph / RepoMap) | Unstructured PR-History Summarization (LLM Memory / Commit RAG) | **Evolutionary Retrieval (Gita)** |
| --- | --- | --- | --- | --- |
| **Unit of Indexing** | Fixed-size lines or token windows | Snapshot AST nodes & static references at one commit | Free-text commit messages / PR descriptions | Persistent AST entities (`eid1_...`) tracked across commits |
| **Cross-Rename & Move Identity** | Broken (new path/name = new document) | Broken across snapshots (single-commit view) | Heuristic prose mention only | Guarded 7-tier deterministic lineage (`lineage_link`, Schema v4) |
| **Cross-Language / Grep-Blind Coupling** | Fails when identifiers diverge | Fails without cross-language type/import resolver | Noisy, non-verifiable text summaries | Mined directly from bulk-filtered, recency-decayed commit co-change ($E_t^{\text{evolution}}$) |
| **Temporal Cutoff Enforcement** | Snapshot-only (no history) | Snapshot-only (no history) | Rarely bounded; high leakage risk | Enforced structurally by generation sequence $s \le s(t)$ (`effective_membership`) |
| **Hallucination / Drift Protection** | Raw text spans (no semantic structure) | Static spans (no edit/history provenance) | High hallucination & staleness risk | Deterministic SQLite ledger + `blake2b` blob-digest source verification |
| **Exact Token-Budget Packing** | Top-$k$ chunk truncation | Heuristic graph summary | Unbounded prose / lossy summarization | Exact `cl100k_base` budget packing + explicit omission/drill-down contract |
| **External Model / Compiler Cost** | Embedding model GPU/API cost (for dense) | Language-specific compiler/LSP per stack | Expensive LLM summarization per commit | Zero LLM, zero embeddings, zero compiler/LSP; deterministic Tree-sitter + SQLite |

---

## 4. Persistent-EID Query Taxonomy

Assigning every tracked code/config entity an immutable lineage identifier (`eid1_...`, stored in `lineage.id`) unlocks four query classes that are impossible or brittle in static indexes:

| Query Class | Formal Signature on $G_t$ | Concrete Agent Use Case | Gita Implementation Surface |
| --- | --- | --- | --- |
| **Q1. Cross-Rename Entity History** | $\text{Hist}_t(e) = \{ \text{ev} \in \mathcal{E}_{\le t} : \text{ev.eid} = e \}$ | Trace why a refactored function changed across renames and cross-file moves without losing lineage | `gita_context`, `IndexSession.history(eid)` |
| **Q2. Missed-Edit Blast-Radius Impact** | $\text{Imp}_t(\Delta) = \{ v \in V_t^{\text{live}} \setminus \Delta : \exists u \in \Delta,\, (u, v) \in E_t^{\text{cochange}} \}$ | Surface historically co-changed production code, configs, and tests omitted from a PR diff | `gita_impact`, `coupling.impact_analysis()` |
| **Q3. Multi-Commit Net Semantic Delta** | $\Delta_{\text{net}}(c_a, c_b) = \text{collapse}(\{\text{ev} : s(c_a) < s(\text{ev}) \le s(c_b)\})$ | Collapse multi-commit PRs into noise-free entity diffs, cancelling entities born and deleted within the range and stripping cosmetic edits | `gita_diff`, `gita_show`, `coupling._committed_changed_entities()` |
| **Q4. Cross-Format / Cross-Language Co-Change** | $\text{Rel}_t(u) = \{ v \in V_t^{\text{live}} : (u, v) \in E_t^{\text{cochange}},\ \text{lang}(u) \ne \text{lang}(v) \}$ | Link backend handlers (Python/Rust/Go/C#/Java/PHP/C++) to SQL schemas, YAML configs, or TS/JS UI tests with zero compiler or LSP | `gita_related`, `coupling.related_entities()` |

---

## 5. Concrete Retrieval Counterexamples from the Indexed Corpus

To ground why Evolutionary Retrieval is not merely a wrapper around static search or `git`, we highlight three concrete failure modes observed in real repositories:

1. **Cosmetic & Bulk-Churn Noise Masking Defect Entities (Task 1 — Defect Triage):**
   In multi-file PRs with formatting churn, reordered imports, or bulk test edits, raw unified diffs (`git_raw`) exhaust tight token budgets (`1k`–`2k` tokens) on non-defect hunks before reaching the faulty function. Entity-level semantic diffing strips cosmetic-only transitions (`flags = ("cosmetic",)` where `material = 0`) and prioritizes interface/body-changed entities, raising Recall@2k from `0.733` (`git_raw`) to **`0.809`** (`+7.6 pp`, `p < 0.001`) and Recall@4k from `0.858` to **`0.921`** (`+6.3 pp`, `p < 0.001`) across 142 AACR PRs.
2. **Grep-Blind Co-Impact Without Static Imports (Task 2 & Task 3 — Supporting Context & LOFO Co-Impact):**
   When a PR modifies a core implementation file alongside a companion configuration, schema, or behavioral test that does not directly import or mention the edited symbol name, static AST (`ast_static`) and import/call heuristics (`dep_graph`) miss the hidden partner. Historical co-change edges $E_t^{\text{cochange}}$ recover these partners strictly from past committed co-evolution $\le \text{base\_sha}$, outperforming all 7 baselines on `supporting_context` Recall@2k (`0.060`, `p = 0.006` vs `git_raw`) and Recall@4k (`0.081`, `p = 0.018`), and lifting `lofo_impact` Evidence Density@4k (`0.046` vs `0.036` `git_raw`, `p = 0.024`; `+0.018` vs `ast_static`, `p < 0.001`).
3. **Cross-File Move & Rename Continuity Where `git log -L` Fails:**
   `git log -L` tracks line ranges within a single path and loses continuity across cross-file moves or nested class/method refactors. Gita's guarded 7-tier matching policy (`unchanged_file` → `structural_locator` → `exact_blob` → `exact_subtree` → `exact_own` → `exact_body`) transfers the persistent `eid1_...` across file boundaries whenever exact structural evidence holds, while explicitly refusing speculative similarity merges (`CHECK(status != 'accepted' OR method != 'similarity')` in `src/gita/index/schema.py`).

---

## 6. Feature-Level Comparison Against Closest Systems

| System / Baseline Family | Granularity | Static Structure | Evolutionary History | Persistent EID Across Moves | Strict $\le t$ Cutoff | Token Budget Packing | Zero LLM / Zero LSP |
| --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Raw Git Diff (`git_raw`)** | File / line hunk | No | Local diff only | No | Snapshot | No (naive truncation) | Yes |
| **BM25 Lexical Search (`bm25`)** | File / chunk | No | No | No | Snapshot | Top-$k$ chunks | Yes |
| **Dense Embedding Retrieval (`dense`)** | File / chunk | No | No | No | Snapshot | Top-$k$ chunks | No (embedding model) |
| **Static AST Chunking (`ast_static`, e.g., cAST / Tree-sitter RAG)** | AST entity | Local syntax | No | No | Snapshot | Chunk packing | Yes |
| **Static Dependency Graph (`dep_graph`, e.g., RepoMap / GraphCode)** | Symbol / file | Imports & calls | No | No | Snapshot | Graph PageRank | Partial (heuristics/LSP) |
| **File-Level Git History (`history_file`, e.g., Zimmermann et al. / ROSE)** | Whole file | No | File co-change | Partial (`git -M`) | Yes (if bounded) | File-level only | Yes |
| **Static Hybrid (`hybrid` = BM25 + Dense + DepGraph)** | Entity / file | Imports & calls | No | No | Snapshot | RRF packing | No |
| **Gita (Evolutionary Retrieval)** | **Persistent AST entity (`eid1_...`)** | **AST + containment + refs** | **Entity lineage + co-change + churn** | **Yes (guarded 7-tier)** | **Yes (Schema v4 `seq <= s(t)`)** | **Yes (exact `cl100k_base`)** | **Yes** |

---

## 7. Sprint 1 Empirical Evidence Summary

All claims in this specification are backed by reproducible Sprint 1 artifacts committed under `research/artifacts/` across the 142 live pre-indexed AACR-Bench v2 PRs (9 programming languages, 662 total IR queries):

### 7.1 Table 1 — 8-Arm Offline IR Evaluation (`DevPranjal/gita#16`)
- **Artifact:** `research/artifacts/sprint1_ir/table1_all8_142_report.md` & `table1_all8_142_recall_budget.png`
- **`defect_triage` (`n=142` PRs):** `gita` ranks **#1 across every budget** — MRR `0.570`, Recall@1k `0.668`, Recall@2k **`0.809`** (`+6.7` to `+12.8 pp` over all 7 baselines, `p <= 0.001`), Recall@4k **`0.921`** (`+4.2` to `+8.1 pp`, `p <= 0.004`), Recall@6k `0.952`.
- **`supporting_context` (`n=49` PRs):** `gita` leads all 8 arms on Recall@2k (**`0.060`**, `p = 0.006` vs `git_raw`) and Recall@4k (**`0.081`**, `p = 0.018`).
- **`lofo_impact` (`n=471` queries):** `gita` beats `git_raw` on MRR (`0.120` vs `0.091`, `p = 0.006`), Recall@2k (`0.170` vs `0.121`, `p = 0.002`), and Evidence Density@4k (`0.046` vs `0.036`, `p = 0.024`; `+0.018` vs `ast_static`, `p < 0.001`), while `bm25` (R@4k `0.444`) and `hybrid` (R@6k `0.507`) lead cold-start recall when an entity has sparse history — directly motivating Sprint 2 hybrid evolutionary+lexical fusion (`DevPranjal/gita#8`).

### 7.2 Table 4 — Temporal-Leakage Audit & Negative Controls (`DevPranjal/gita#24`)
- **Artifact:** `research/artifacts/sprint1_leakage/table4_leakage_142_report.md` & `tests/test_temporal_leakage.py` (9/9 Git topology tests passing)
- **Structural Boundary Proof:** Across **133 / 142** PRs containing post-cutoff commits (**487** post-cutoff commits, **7,377** post-cutoff material entity events), `gita_strict` records **0 / 453 (`0.00%`)** temporal-boundary violations (`seq > base_seq`).
- **Causal Signal vs. Leakage Inflation (`lofo_impact`, `n=471`):**
  - `gita_permuted` (null control): MRR `0.0059`, Recall@5 `0.0064`, Recall@4k `0.0361`.
  - `gita_strict` ($\le t$): MRR **`0.0748`** (**12.7×** permuted, `p < 0.001`), Recall@5 **`0.1062`** (**16.6×**, `p < 0.001`), Recall@4k **`0.1338`** (`+0.0977`, `p < 0.001`).
  - `gita_leaky` (unbounded `HEAD`): MRR **`0.4303`** (**+0.3555** spurious leakage inflation, **5.8×** strict, `p < 0.001`), Recall@5 `0.4756`, Recall@4k `0.4883` — proving quantitatively why strict $\le t$ enforcement is mandatory in repository-evolution benchmarks.

### 7.3 Figure 5 — Systems Scaling & Economic Amortization (`DevPranjal/gita#23`)
- **Artifact:** `research/artifacts/sprint1_scaling/fig5_systems_scaling_report.md` & `fig5_systems_scaling.png`
- **Local MCP Query Latency (warm p50, `n=12` verified in-scope repos):** `related` `11.5 ms`, `impact` `17.5 ms`, `context` `36.7 ms`, `history` `46.2 ms`, `hotspots` `97.7 ms`, `diff` `565.2 ms`; full **27-call realistic agent session replay** completes in **`1,358.8 ms` p50** (`49.0 ms/call`).
- **Incremental Indexing & WAL Concurrency:** Incremental updates scale to **`43.7 ms/commit`** at 500 commits; concurrent SQLite WAL readers (1–16 threads) record **0 busy/lock errors** across all 128-query stress runs.
- **Footprint & Payback:** Median index footprint is `216.91 MB` across 142 shallow-clone AACR repos (motivating Sprint 2 storage compression); local/CI indexing compute breaks even in **< 0.05 PRs** across fast, frontier, and reasoning LLM pricing tiers.
- **Companion Mathematical Formulation ($G_t$ & $R(G_t, q, B)$):** [evolutionary_graph_gt.md](./evolutionary_graph_gt.md) (`DevPranjal/gita#14`).
