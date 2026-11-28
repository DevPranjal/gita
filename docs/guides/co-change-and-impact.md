# Co-change and impact analysis

Static call graphs stop at language boundaries. A C# backend endpoint, a TypeScript API client, a Terraform or YAML deployment config, and a Markdown contract rarely reference each other in one compiler's symbol table, yet developers update them together commit after commit.

`gita` mines historical co-change directly from the indexed entity event log. Every result reports the exact commit count, conditional probability, lift over baseline churn, and the specific commit hashes that support the link.

## Finding related entities (`gita related`)

Ask which other live entities historically changed in the same commits as a target function or class:

```bash
gita related rollup_lines
```

`gita related` accepts a bare name, a `path::Parent::child` locator, or an `eid1_` / `oeid1_` prefix. It groups coupled results into source entities and test entities, and reports:

- `co_changes`: number of non-bulk commits where both entity A and entity B had material changes.
- `confidence`: `P(B | A) = co_changes / commits(A)`, the fraction of A's commits that also changed B.
- `lift`: how much more often B changes alongside A than B changes across the repository at large.
- `evidence_commits`: the most recent commit hashes where A and B changed together.

Because the coupling graph is mined over persistent `eid` identities instead of file paths, relationships survive renames and file moves, and results display each coupled entity's current path and name at `--at`.

### Tuning co-change thresholds

```bash
# Require at least 3 shared commits and 40% confidence
gita related UpsertUatItemsAsync --min-co-changes 3 --min-confidence 0.4

# Tighten the bulk-commit filter (default skips commits touching > 50 entities)
gita related UpsertUatItemsAsync --max-commit-entities 25

# Include entities that were later removed from HEAD
gita related UpsertUatItemsAsync --include-removed
```

Bulk commits (such as repo-wide formatter runs or license header updates) touch dozens or hundreds of entities at once and would create false coupling if left in. Skipping commits that touch more than `--max-commit-entities` entities (default 50) removes that noise without dropping real feature commits.

## Checking for missed edits (`gita impact`)

`gita impact` flips the question around. Given a set of entities that you just changed, which historically coupled live entities have *not* been edited yet?

Run it with no arguments before committing or opening a pull request:

```bash
gita impact
```

With no revision arguments, `gita impact` parses your dirty and untracked working-tree files in memory, maps edited entities to their persistent index identities, aggregates co-change signals across all of those edited entities, and filters out anything already modified in your working tree.

You can also run `gita impact` on a committed range or pull request branch:

```bash
gita impact main...HEAD
gita impact HEAD~3 HEAD --min-co-changes 2 --min-confidence 0.3
```

### Leakage-free historical evaluation

When you pass a committed range such as `gita impact A B`, `gita` restricts its co-change history strictly to commits at or before `A` (the base revision). Commits inside `A..B` are excluded from the coupling counts. That prevents future commits from leaking into the prediction and makes `gita impact` reliable for both live PR checks and offline replay benchmarks.

## What co-change does and does not claim

Historical co-change complements static analysis, and `gita` states its boundaries clearly in every response:

- It detects cross-file and cross-language coupling (C# with TypeScript, code with YAML/JSON/Markdown, implementation with integration tests) that static AST imports cannot see.
- It cannot predict coupling for brand-new entities with zero commit history, or for code paths whose dependencies changed without ever being committed together.
- Every finding is labeled as historical co-change evidence with supporting commits, never as a static caller graph or a guarantee of runtime breakage.
