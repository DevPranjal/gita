# Prior evaluation audit

Read-only audit of `origin/prachi/evals` at `0112e3a`, public
`DevPranjal/gita` at `1d8558d`, and the existing local
`eval/aacr-main-audit` worktree at `f751eea` plus its uncommitted audit fixes.
No prior worktree was modified and no historical model runs were launched.

## Conclusion

Reuse the artifact/provenance ideas, **not the historical outcome numbers**.
Several earlier measurements cannot establish reduced cost at unchanged quality.
The available local audit has three recorded comparisons and zero eligible pairs.
The new paired experiment is not a continuation of those result aggregates.

## Findings and remedies

| Historical issue | Evidence | New experiment |
|---|---|---|
| Source/head compared directly even when source is a later divergent base tip | Prachi `src/gita/eval/aacr.py`, `load_instance`, `_task`, `change_representation` | Persist `merge-base(source,target) -> target`; never replace target with today's PR head |
| "Same prompt" claim despite a treatment-only format note | Prachi `aacr.py:533-552,577-590`; local Cline prompts are 1,446 versus 1,853 characters with different hashes | Same reviewer prompt digest in both arms |
| Treatment-only `AGENTS.md` and ambient CLI configuration | Prachi `runner.py:128-160,215-247` | Fresh CLI homes, no custom instructions/built-in MCPs, explicit tool allowlist and schema audit |
| Reference paths and arm representation used to repair missing finding locations | Prachi `aacr.py:95-102,190-214,618-620` | Use reviewer-provided paths/lines only; normalize platform separators without consulting labels |
| Judge could score "No, these are not similar or equivalent" as a match | Prachi `_parse_yes_no`, `aacr.py:366-413` | Exact structured verdict enums, complete pair validation, no substring/fuzzy fallback |
| Pre-AACR "quality" was entity-name mention coverage | Public `src/gita/eval/score.py:17-23` | Blinded issue-level agreement with separate localization and one-to-one matching |
| Missing usage silently became zero; regex could count duplicate log objects | Public `logs.py:21-53`; Prachi `logs.py:34-77` | One native usage export, reconciled token decomposition, explicit missing-data failures |
| Reported and estimated credits mixed silently | Prachi `score.py:26-50` | Keep reported CLI credits and rate-based estimates separately named |
| Individual cache-miss rows removed after observing results | Public `score.py:182-200`; `evals/RESULTS.md:500-524` | Include all cache states; no cache-clean primary cohort |
| Git shim rewrote source reads into whole-range diffs and lost option values | Local audit `src/gita/telemetry/shim.py:99-141`, `evals/AUDIT.md:35-54` | No Git interception; direct read-only evidence operations at fixed revisions |
| Zero-exit rewritten commands could pass a validity gate despite wrong evidence | Local audit `aacr.py:546-568` | Validate actual exposed tools and reconcile CLI calls with server-side result logs |
| Published results were success-conditioned; cited raw files unavailable | Prachi `evals/RESULTS.md:258-280`: five completed pairs of twelve attempts; cited run directories not tracked | Freeze all task IDs; expose unavailable, incomplete, format and measurement statuses |
| Dataset "blob SHA" was actually unchecked `rev-parse` text | Prachi `benchmark_manifest`, `aacr.py:503-529`; local manifest contains `HEAD:evaluation/data/aacr_bench.jsonl` | Pin upstream dataset commit and actual downloaded-byte SHA-256 |

Source anchors:

- [Prachi AACR harness](https://github.com/prgulati_microsoft/gita/blob/0112e3a/src/gita/eval/aacr.py)
- [Prachi runner](https://github.com/prgulati_microsoft/gita/blob/0112e3a/src/gita/eval/runner.py)
- [Prachi results](https://github.com/prgulati_microsoft/gita/blob/0112e3a/evals/RESULTS.md)
- [Public historical scoring](https://github.com/DevPranjal/gita/blob/1d8558d/src/gita/eval/score.py)
- [Public historical usage parser](https://github.com/DevPranjal/gita/blob/1d8558d/src/gita/eval/logs.py)
- [Public historical results](https://github.com/DevPranjal/gita/blob/1d8558d/evals/RESULTS.md)

## Useful prior work retained conceptually

- Exact invocation, model/config provenance, usage, answer and per-call artifacts.
- Dataset byte hashes and embedded task metadata.
- Strict structured review output and explicit measurement eligibility.
- Offline tool-call inspection to detect wrong evidence, not merely failed exits.
- Existing invalid examples as regression ideas, including Windows caret
  mangling that once turned a change comparison into a commit compared to itself.

The earlier successful-pair savings may be real, but the audit cannot validate
them from the available material. They are not quoted as supporting evidence.

## Attribution boundary

No evaluation branch or author literally named "Min" was identifiable. The
closest branch name is `demo/minimal-web`, which is not evidence of that
attribution. Current main, Prachi's branch, the local audit worktree and the
public historical repository were covered; no guessed identity was substituted.

Historical model choices included Claude Opus 5, Claude Sonnet 5 and GPT-5.4.
The new reviewer and judge runs use the requested GPT-5.6 Sol.
