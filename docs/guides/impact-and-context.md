# Co-change, impact, and context packs

Once you build an index with `gita index`, `gita` can mine its entity event log to answer three everyday engineering questions: what tends to change together, what your current edit might leave behind, and what you need to read before touching a function.

## Find coupled entities (`gita related`)

Static call graphs only find explicit imports and function calls. They miss pairs linked by convention, shared schemas, configuration files, or tests written in another language. `gita related` mines the historical commit log for entities that repeatedly changed in the same commits as your target:

```bash
gita related rollup_lines
gita related rollup_lines --limit 10 --min-co-changes 2
```

Each result reports:

- `co_changes`: number of commits where both entities changed together.
- `confidence`: conditional probability `P(peer changed | target changed)`.
- `lift`: how much more often they change together than random chance predicts.
- `supporting_commits`: exact commit hashes you can inspect directly.

To reduce false positives, `gita` filters out merge commits and large formatting or migration commits that touch too many entities at once.

## Estimate blast radius (`gita impact`)

Before opening a pull request or committing a refactor, run `gita impact` to check whether historically coupled peers were left untouched:

```bash
# Uncommitted working-tree edits (default)
gita impact

# Compare a feature branch against main
gita impact main HEAD
```

`gita impact` extracts the entities modified in the diff, looks up their strongest historical peers, excludes peers already edited in the same diff, and ranks the remaining untouched peers by combined confidence and supporting commits.

Use this as a checklist, not a proof of safety: co-change reflects repository history, not static call edges.

## Spot unstable code (`gita hotspots`)

`gita hotspots` ranks entities by edit frequency, distinct commit count, and oscillation (repeated back-and-forth churn within short windows):

```bash
gita hotspots --limit 10
gita hotspots --path src/gita/index/ --limit 10
```

Entities flagged as oscillating have repeatedly flipped or been patched in rapid succession, making them good places to inspect carefully before changing behavior.

## One-shot pre-edit briefing (`gita context`)

Coding agents often spend 5 to 10 tool calls reading a file, running `git log`, grepping for callers, and checking `git diff`. `gita context` folds that work into one call fitted to a strict token budget (default 3,000 tokens):

```bash
gita context rollup_lines
gita context rollup_lines --budget 4000
gita context rollup_lines --json
```

A context pack includes:

1. Identity and location (file path, line range, stable entity ID, language).
2. Live working-tree overlay (`clean`, `modified`, `added`, or `deleted` right now).
3. Current source code of the entity.
4. Recent commit history and compact unified diffs.
5. Top coupled peers from `gita related`.
6. Churn and oscillation summary.

If the full payload exceeds `--budget`, `gita` trims lower-priority sections in deterministic stages (diffs first, then peers, then source tail) and reports what was trimmed in the response metadata.
