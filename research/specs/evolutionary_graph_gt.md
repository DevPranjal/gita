# Mathematical Formulation of the Time-Dependent Evolutionary Graph $G_t$ (`DevPranjal/gita#14`)

> **Status:** Sprint 1 Canonical Mathematical Specification (Paper 1 & Paper 2)
> **Linked Issues:** `DevPranjal/gita#14` (Item #16), `DevPranjal/gita#13` (Item #1), `DevPranjal/gita#6` (Epic 1)
> **Code Alignment:** `src/gita/index/schema.py`, `src/gita/index/matching.py`, `src/gita/index/coupling.py`, `src/gita/index/context_pack.py`, `src/gita/index/query.py`

---

## 1. Unified Notation & Schema v4 Alignment Table

Every mathematical symbol below maps 1-to-1 to a concrete table, column, or function in Gita's Schema v4 SQLite store (`src/gita/index/schema.py`, `SCHEMA_VERSION = 4`).

| Symbol | Mathematical Meaning | Schema v4 Table / View / Code Mapping |
| --- | --- | --- |
| $\mathcal{H} = (\mathcal{C}, \prec)$ | Commit DAG and publication spine $(c_0, \dots, c_T)$ | `commit_object`, `effective_membership(generation_id, sequence, commit_digest, parent_digest)` |
| $t,\ s(t)$ | Cutoff commit $t$ and its generation sequence $s(t) \in [0, T]$ | `IndexSession._at(at) -> (GitOid, int)` in `src/gita/index/query.py` |
| $V_t$ | Persistent code/config entities observed at sequence $\le s(t)$ | `lineage(id)` (`eid1_...`), joined with `effective_file_state` + `binding` |
| $V_t^{\text{live}} \subseteq V_t$ | Entities present in the live frontier at sequence $s(t)$ | `file_state` with `status='present'`, `from_seq <= s(t) < to_seq`, excluding closed `file_state_close` (`coupling._resolve_live_metadata`) |
| $V_t^{\text{dead}} = V_t \setminus V_t^{\text{live}}$ | Departed (removed or unknown) entities at sequence $s(t)$ | `departure(generation_id, sequence, eid, status, reason)` |
| $\text{occ}(u, s)$ | Concrete occurrence of entity $u$ at commit $c_s$ (path, blob, span, definition) | `occurrence` + `definition` + `version` (`source_digest`, `own`, `signature`, `body`, `subtree`) |
| $E_t^{\text{static}}$ | Snapshot structural & reference edges at commit $t$ | `definition.parent_id` (AST containment) + `src/gita/context/references.py` (lexical/structural symbol refs) |
| $E_t^{\text{lineage}}$ | Directed accepted identity-continuity edges across parent $\to$ child commits $\le s(t)$ | `lineage_link(status='accepted', method, reason)` + `event(eid, source, destination, flags_json, material)` |
| $E_t^{\text{cochange}}$ | Weighted historical co-change edges mined from non-bulk commits $0 < s \le s(t)$ | `coupling.related_entities()`, `coupling.impact_analysis()` |
| $E_t^{\text{churn}}$ | Per-entity temporal stability & risk profile (commits, reverts, oscillations, signature changes) | `context_pack._single_entity_churn()`, `context_pack._risk_assessment()` |
| $E_t^{\text{evolution}}$ | Full evolutionary edge set $E_t^{\text{lineage}} \cup E_t^{\text{cochange}} \cup E_t^{\text{churn}}$ | Derived purely from `effective_generation_event` with `sequence <= s(t)` |
| $B,\ \tau(\cdot)$ | Hard context token budget and deterministic token counter | `cl100k_base` via `src/gita/context/tokens.py::count_tokens` |

---

## 2. The Time-Dependent Evolutionary Repository Graph $G_t$

At any indexed cutoff commit $t$ with sequence number $s(t)$, the repository state and its causal history form a typed, time-indexed attributed graph:
$$G_t = \big(V_t,\; E_t^{\text{static}},\; E_t^{\text{evolution}}\big), \qquad E_t^{\text{evolution}} = E_t^{\text{lineage}} \cup E_t^{\text{cochange}} \cup E_t^{\text{churn}}.$$

### 2.1 Persistent Entity Vertices $V_t$

Each vertex $u \in V_t$ is identified by an immutable content-derived lineage identifier `eid1_...` (`lineage.id`). At commit $c_s$ ($s \le s(t)$), if $u$ is live, its state is a tuple:
$$\text{state}(u, s) = \big(p_s(u),\; \text{names}_s(u),\; \text{kind}(u),\; \text{lang}(u),\; \text{span}_s(u),\; \text{ver}_s(u)\big)$$
where $p_s(u)$ is the repository-relative path, $\text{names}_s(u)$ is the qualified AST path (e.g., `("OrderService", "place_order")`), $\text{span}_s(u) = [b_{\text{start}}, b_{\text{end}})$ is its exact byte span in the committed blob, and $\text{ver}_s(u)$ holds location-free normalized AST token projections $(\text{own}, \text{signature}, \text{body}, \text{subtree})$ together with the cryptographic `blake2b-256` digest `source_digest` of its exact committed bytes.

Synthetic file roots (`definition.synthetic_root = 1`) and anonymous/ephemeral closures (`<anonymous>`, `*(fn)`) are retained in the parse tree for structural parentage but explicitly excluded from coupling vertices (`coupling._is_ephemeral_name`).

### 2.2 Guarded Persistent-Identity Lineage Graph $E_t^{\text{lineage}}$

Transition continuity from parent commit $c_{s-1}$ to child commit $c_s$ is governed by Gita's **strict-v1 / rules-v2 deterministic matching policy** (`src/gita/index/matching.py::match_manifest`). Candidate transitions between parent occurrences $\mathcal{O}_{s-1}$ and child occurrences $\mathcal{O}_s$ are evaluated through an ordered 7-tier hierarchy:
1. `unchanged_file` (identical blob digest at same path & mode)
2. `structural_locator` (same qualified locator under an already-accepted parent EID)
3. `exact_blob` (unique full-blob delete/add with matching mode & type for modules)
4. `exact_subtree` (complete normalized AST subtree match, required for containers)
5. `exact_own` (globally unique own-token match for leaf entities)
6. `exact_body` (exact body-token match with `len(body) >= MIN_BODY_TOKENS = 3`)
7. `similarity` (exact 3-shingle set Jaccard with `SHINGLE_WIDTH = 3`, `SIMILARITY_THRESHOLD = (3, 5)` — **record-only**)

**Safety Invariant (No Speculative Identity Acceptance).**
Schema v4 enforces at the database constraint layer (`src/gita/index/schema.py`):
- `CHECK(status != 'accepted' OR method != 'similarity')` — heuristic shingle similarity can emit `candidate` or `ambiguous` diagnostic links but can **never** silently forge an `accepted` lineage edge.
- Unique partial indexes `accepted_source` and `accepted_destination` enforce strict **1-to-1 injectivity** of accepted lineage links per parent-child commit transition, preventing split/merge identity corruption.
- A full-population **copy/swap guard** refuses identity transfer when a distinctive leaf or container duplicates a live entity outside its locator.

Each accepted transition emits an event $\text{ev} \in \mathcal{E}_s$ annotated with deterministic flags from `classify_transition()` (`renamed`, `moved`, `mode_changed`, `signature_changed`, `body_changed`, `own_content_changed`, `descendant_changed`, `cosmetic`, `representation_unknown`) and a boolean `material` indicator (`material = 0` for pure cosmetic/descendant-only transitions).

### 2.3 Static Structural Edges $E_t^{\text{static}}$

At cutoff $t$, $E_t^{\text{static}}$ captures snapshot-local structure without requiring a language compiler or LSP:
- **Containment edges:** $(u_{\text{parent}}, u_{\text{child}}) \in E_t^{\text{contain}}$ from `definition.parent_id` (module $\to$ class/struct $\to$ method/function).
- **Direct reference edges:** $(u, v) \in E_t^{\text{ref}}$ linking entities whose body tokens reference live symbol definitions in $V_t^{\text{live}}$ (`src/gita/context/references.py`).

### 2.4 Evolutionary Co-Change Edges $E_t^{\text{cochange}}$

Let $T(s) \subseteq V_t$ denote the set of non-synthetic, non-ephemeral entities with a substantive event (`material = 1`, or birth/departure at $s > 0$) in commit $c_s$. To suppress mechanical reformatting and repo-wide bulk sweeps, commits touching more than $M_{\max} = 50$ entities (`DEFAULT_MAX_COMMIT_ENTITIES`) are excluded. Define the set of eligible commits touching entity $u$ up to cutoff $t$:
$$S_t(u) = \big\{ s \in \mathbb{N} : 0 < s \le s(t),\; u \in T(s),\; |T(s)| \le M_{\max} \big\}.$$
For any non-nested entity pair $(u, v)$ (excluding direct ancestor/descendant AST pairs in the same file via `coupling._is_nested_pair`), define their co-change commit set:
$$C_t(u, v) = S_t(u) \cap S_t(v).$$

Using exponential commit-sequence recency decay with half-life $H = 50$ commits (`RECENCY_HALF_LIFE_COMMITS = 50.0`):
$$w(s; t) = 2^{-\frac{s(t) - s}{H}},$$
each directed co-change edge $(u \to v) \in E_t^{\text{cochange}}$ carries five exact attributes (`src/gita/index/coupling.py::related_entities`):
1. **Support:** $\text{supp}_t(u) = |S_t(u)|$, $\quad \text{supp}_t(v) = |S_t(v)|$.
2. **Co-change count:** $c_t(u, v) = |C_t(u, v)|$.
3. **Directional confidence:**
   $$\text{conf}_t(u \to v) = \frac{c_t(u, v)}{\text{supp}_t(u)} \in [0, 1].$$
4. **Recency-weighted coupling:**
   $$\rho_t(u \to v) = \frac{\sum_{s \in C_t(u, v)} w(s; t)}{\sum_{s \in S_t(u)} w(s; t)} \in [0, 1].$$
5. **Symmetric Jaccard overlap (hub-suppression tie-breaker):**
   $$J_t(u, v) = \frac{c_t(u, v)}{\text{supp}_t(u) + \text{supp}_t(v) - c_t(u, v)} \in [0, 1].$$

For a multi-entity diff seed set $\Delta \subseteq V_t$ (`gita_impact`), candidate unedited live entities $v \in V_t^{\text{live}} \setminus \Delta$ aggregate co-change evidence across all seeds $u \in \Delta$, subject to minimum support and confidence thresholds (`min_co_changes`, `min_confidence`).

### 2.5 Temporal Churn & Stability Profile $E_t^{\text{churn}}$

For each entity $u \in V_t$, the self-edge attributes in $E_t^{\text{churn}}$ (`src/gita/index/context_pack.py::_single_entity_churn`) summarize temporal volatility strictly within $(0, s(t)]$:
- Total non-bulk material commits $\text{supp}_t(u)$, 30-day and 90-day windowed counts.
- Structural instability counts: `signature_changes`, `renames`, `moves`.
- **Version oscillations:** number of commits where `dst_version_id` revisits a previously seen `version_id` after diverging (detecting flip-flopping fixes).
- **Revert hits:** number of touching commits whose subject matches `_REVERT_RE`.

---

## 3. When $E_t^{\text{evolution}}$ Outperforms $E_t^{\text{static}}$ (and When They Complement)

A core scientific question of `DevPranjal/gita#14` is characterizing the regimes where evolutionary edges beat static edges versus where lexical/static signals remain necessary. Our 142-PR / 662-query 8-arm evaluation (`research/artifacts/sprint1_ir/table1_all8_142_report.md`) directly confirms three regimes:

1. **Regime A — Implicit / Cross-Boundary Coupling ($E_t^{\text{evolution}} \succ E_t^{\text{static}}$):**
   When $u$ and $v$ are coupled through a shared protocol, data schema, configuration key, serialization format, or behavioral invariant (e.g., backend service $\leftrightarrow$ YAML/JSON config $\leftrightarrow$ E2E test), no direct static import or AST reference exists ($(u, v) \notin E_t^{\text{static}}$). As long as $\text{supp}_t(u) \ge 2$ and $c_t(u, v) \ge 1$, $E_t^{\text{cochange}}$ surfaces $v$ with zero language-specific compiler support — reflected in `gita` leading all 8 arms on `supporting_context` Recall@2k (`0.060`) and Recall@4k (`0.081`) and beating `ast_static` on `lofo_impact` Evidence Density@4k (`0.046` vs `0.028`, `p < 0.001`).
2. **Regime B — Multi-File Diff Triage Under Tight Budgets ($E_t^{\text{lineage}} \succ \text{raw diff}$):**
   Because `event.material` and `classify_transition()` separate substantive signature/body edits from cosmetic formatting churn, ranking changed entities by semantic materiality + churn risk concentrates defect-relevant entities into the first `1k`–`2k` tokens — yielding `gita` Recall@2k **`0.809`** (`+7.6 pp` over `git_raw`, `p < 0.001`) and Recall@4k **`0.921`** (`+6.3 pp`, `p < 0.001`) on `defect_triage`.
3. **Regime C — Cold-Start / Zero-History & Lexically Mirror-Named Pairs ($E_t^{\text{static}} / \text{Lexical} \succ E_t^{\text{evolution}}$):**
   When a newly created entity has $\text{supp}_t(u) = 0$ (brand-new file or sparse shallow history) or when a partner shares exact symbol/filename tokens (e.g., `foo.py` $\leftrightarrow$ `test_foo.py` never previously co-modified within the indexed window), pure historical co-change has zero edge weight while lexical (`bm25`, `lofo_impact` R@4k `0.444`) and static hybrid (`hybrid`, R@6k `0.507`) signals fire immediately.
   - **Implication for Sprint 2 (`DevPranjal/gita#8`):** This empirical regime boundary directly motivates an adaptive hybrid scoring operator combining recency/size-weighted evolutionary co-change with lexical and static graph scores, falling back smoothly as $\text{supp}_t(u) \to 0$.

---

## 4. Budgeted Retrieval Operator $R(G_t, q, B)$ & Formal Properties

Given a query $q$ (specified by seed files/entities $\Delta_q$, optional PR subject/intent text, and task type) and token budget $B$, the retrieval operator executes two stages:

1. **Candidate Scoring:** Assigns each candidate $v \in \mathcal{U}(G_t, q)$ a deterministic score $\sigma(v \mid G_t, q)$ derived strictly from $G_t$ (never reading commits $> s(t)$).
2. **Greedy Budgeted Packing with Continuation Contract:** Iterates candidates in descending score order $(v_1, v_2, \dots)$ and includes $v_i$ iff
   $$\sum_{j \in \mathcal{P}} \tau(\text{render}(v_j)) + \tau(\text{render}(v_i)) \le B,$$
   emitting the packed evidence list $\mathcal{P}$ plus exact omission metadata $(|\mathcal{U} \setminus \mathcal{P}|,\ \text{next\_locators})$.

### 4.1 Budget–Recall–Density Trade-off

Let $R^*(q)$ be the set of ground-truth target entities for query $q$. Under packed result $\mathcal{P}(B)$:
- **Recall@Budget:** $\text{Rec}(B) = \frac{|\{r \in R^*(q) : \exists u \in \mathcal{P}(B),\ \text{matches}(u, r)\}|}{|R^*(q)|}$, monotonically non-decreasing in $B$.
- **Evidence Density@Budget:**
  $$\text{Density}(B) = \frac{\sum_{u \in \mathcal{P}(B)} \mathbb{I}[\text{relevant}(u)] \cdot \tau(\text{render}(u))}{\sum_{u \in \mathcal{P}(B)} \tau(\text{render}(u))} \in [0, 1].$$
Entity-level granularity increases $\text{Density}(B)$ relative to file-level or raw-diff retrieval by trimming unrelated functions inside large files, enabling higher $\text{Rec}(B)$ at small $B$ (`1k`–`2k` tokens).

### 4.2 Recommendation Confidence & Support Calibration

Historical co-change is a finite-sample empirical estimate of conditional co-edit probability $p_{u \to v} = \Pr(v \in T(s) \mid u \in T(s))$. With raw sample count $c = c_t(u, v)$ out of $n = \text{supp}_t(u)$ commits, a naive ratio $c/n = 1/1 = 1.0$ overstates confidence on sparse entities. Modeling $p_{u \to v}$ with a Beta-Binomial prior $\text{Beta}(\alpha_0, \beta_0)$ (or Wilson lower bound) combined with recency mass $W_t(u) = \sum_{s \in S_t(u)} w(s; t)$ yields a calibrated effective confidence:
$$\widehat{\text{conf}}_t(u \to v) = \frac{\sum_{s \in C_t(u, v)} w(s; t) + \alpha_0}{\sum_{s \in S_t(u)} w(s; t) + \alpha_0 + \beta_0},$$
which naturally shrinks low-support ($n = 1$) or stale ($w \ll 1$) co-changes while preserving high-support, recent couplings (feeding Sprint 2 calibrated uncertainty in `DevPranjal/gita#22`).

### 4.3 Formal Invariance & Temporal-Safety Properties

| Property | Formal Statement | Verification Mechanism & Sprint 1 Result |
| --- | --- | --- |
| **P1. Temporal Monotonicity / Zero Leakage** | For any commit $c'$ added after $t$ ($s(c') > s(t)$), $R(G_t(\mathcal{H}_{\le t}), q, B) = R(G_t(\mathcal{H}_{\le t} \cup \{c'\}), q, B)$ byte-for-byte. | Enforced by `ge.sequence <= at_seq` & `fs.from_seq <= at_seq`; verified by **9/9** Git topology tests (`tests/test_temporal_leakage.py`) and **0 / 453 (`0.00%`)** strict violations across 133 post-cutoff PRs (`DevPranjal/gita#24`). |
| **P2. Determinism & Reproducibility** | Fixed `(generation_id, at_seq, q, B)` yields identical ranked output and scores across runs, platforms, and SQLite query plans. | Deterministic tie-breakers `(locator, eid)` in `coupling.py`; canonical BLAKE2b content IDs in `model.py`. |
| **P3. Budget Feasibility** | $\sum_{u \in \mathcal{P}(B)} \tau(\text{render}(u)) \le B$ holds unconditionally for every $B > 0$. | Enforced by greedy packing in `context_pack.py` & `evals/paper_ir/metrics.py` across all 662 offline IR queries. |
| **P4. Cryptographic Source Integrity** | Every emitted committed snippet matches `blake2b-256(blob[start:end]) == version.source_digest`. | Verified at read time in `context_pack._read_verified_source()`; mismatch raises `QueryError("source_unavailable")`. |
| **P5. Non-Speculative Lineage Soundness** | No accepted edge in $E_t^{\text{lineage}}$ is produced by heuristic token similarity. | Enforced at SQLite schema layer via `CHECK(status != 'accepted' OR method != 'similarity')`. |

---

## 5. Sprint 1 Empirical Grounding

- **Table 1 & Fig 1 (`DevPranjal/gita#16`, `research/artifacts/sprint1_ir/table1_all8_142_report.md`):**
  8-arm evaluation across 142 AACR PRs / 662 queries confirms Regime B (`defect_triage` R@2k `0.809`, R@4k `0.921`, #1 of 8 arms), Regime A (`supporting_context` R@2k `0.060`, R@4k `0.081`, #1 of 8 arms; `lofo_impact` Density@4k `0.046` vs `0.036` `git_raw` & `0.028` `ast_static`), and Regime C (cold-start `lofo_impact` recall where `bm25` `0.444` and `hybrid` `0.507` motivate Sprint 2 hybrid fusion).
- **Table 4 (`DevPranjal/gita#24`, `research/artifacts/sprint1_leakage/table4_leakage_142_report.md`):**
  Quantifies both real causal evolutionary signal (`gita_strict` MRR `0.0748` = **12.7×** `gita_permuted` `0.0059`, `p < 0.001`) and severe unbounded-history leakage inflation (`gita_leaky` MRR `0.4303` = **+0.3555 / 5.8×** `gita_strict`, `p < 0.001`), with **0 / 453 (`0.00%`)** post-cutoff boundary violations under `gita_strict`.
- **Fig 5 (`DevPranjal/gita#23`, `research/artifacts/sprint1_scaling/fig5_systems_scaling_report.md`):**
  Establishes practical operator efficiency on 142 indexed repositories (`related` `11.5 ms`, `impact` `17.5 ms`, `context` `36.7 ms` warm p50; 27-call session replay `1.36 s` p50; `43.7 ms/commit` incremental indexing; **0** SQLite WAL busy errors up to 16 concurrent threads; `< 0.05 PR` CPU cost payback; median `216.91 MB` index footprint on shallow AACR clones guiding Sprint 2 storage compression).
- **Companion Paradigm Specification:** [evolutionary_retrieval.md](./evolutionary_retrieval.md) (`DevPranjal/gita#13`).
