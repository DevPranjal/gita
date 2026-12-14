# Structural diffs

`gita diff` compares two revisions (or your working tree against `HEAD`) using persistent indexed entity identities instead of raw text lines. Run `gita index` first. Missing or out-of-scope evidence is reported explicitly, without falling back to heuristic identity matching.

## Choosing revisions

`gita diff` mirrors `git diff` defaults so muscle memory transfers directly:

```bash
# Uncommitted changes in your working tree (staged + unstaged + untracked)
gita diff

# Changes introduced by the latest commit
gita diff HEAD~1 HEAD

# Changes on a feature branch since it diverged from main
gita diff main...HEAD

# Changes between two tags
gita diff v0.9.0 v1.0.0
```

When you pass `main...HEAD`, `gita` resolves the merge base of `main` and `HEAD` and diffs from that merge base to `HEAD`, matching Git's triple-dot diff convention.

## Filtering and ranking changes

Large pull requests often mix refactoring, tests, configuration, and one core bug fix. Four flags let you narrow what you read without losing track of what was omitted:

```bash
# Keep only entities whose signature (name, parameters, return type, visibility) changed
gita diff main...HEAD --interface-only

# Keep only entities or file paths containing "auth"
gita diff main...HEAD --filter auth

# Rank entities relevant to an editing goal first, without hiding the rest
gita diff main...HEAD --intent "fix retry timeout in HTTP client"

# Print the summary and entity list without code hunks
gita diff main...HEAD --brief
```

`--filter` excludes everything that does not match the substring. `--intent` keeps the entire change set visible, but boosts matching entities to the front of the token budget so the code that matters is least likely to be cut.

## Plain patches with noise removed

If you want a standard unified diff for a tool or review comment, pass `--patch`:

```bash
gita diff main...HEAD --patch
```

This strips files and entities whose only edits were whitespace or comments, while preserving exact line numbers and standard `@@` hunk headers for every material change.

## Reading rolled-up output and drilling down

By default, `gita diff` caps its output at 2,000 tokens (`--budget 2000`). When the full diff exceeds that cap, `gita` compresses the display in stages:

1. Cosmetic edits (formatting, whitespace, comments) are counted in the headline and excluded from hunks.
2. Bulk edits in test files are collapsed onto a single summary line.
3. Containers with many changed children roll up into lines such as `OrderService (+6 nested)`.
4. If the output still exceeds the budget, lower-ranked hunks are omitted and the footer lists what was left out.

To inspect anything that was rolled up or omitted:

```bash
# List all changed children inside a rolled-up class or file
gita expand OrderService main...HEAD
gita expand tests/test_orders.py main...HEAD

# Print the exact diff hunks for one entity (by bare name or full path::Parent::child ID)
gita show calculate_total main...HEAD
gita show src/billing/totals.py::OrderService::calculate_total main...HEAD
```

## Persistent identities are the default

`gita diff`, `gita show`, `gita expand`, and `gita history` use the published entity index by default. `--indexed` remains a compatibility alias:

```bash
gita index
gita diff main HEAD
```

When `head` is omitted (`gita diff`), `gita` reads the committed baseline from the index and overlays dirty and untracked working-tree files in memory without mutating the database. Parse gaps remain explicit in coverage metadata and warnings.

When `head` is indexed and `base` is an off-first-parent Git ancestor of `head` (such as a pull request branch that merged `main` after branching), `gita` runs a read-only ancestry-scoped committed overlay (`coverage.comparison_mode = "committed_overlay"`) against `head`'s indexed entity identities without mutating the database, and `gita impact` bounds co-change history at the indexed fork point. Unrelated non-ancestor revisions outside the indexed scope still refuse with `outside_scope`.

When a changed file has a parse failure (`parse_error`), `gita` keeps the index record truthful (no invented entity IDs and no bogus child entity churn from partial trees) and emits an honest file-level diff for that file, recording its path in `coverage.unparsed_changed_files` and surfacing an explicit coverage warning. Unchanged files with parse gaps and deliberate language/artifact exclusions do not block unrelated comparisons. AACR preparation performs this same indexed comparison check before any model starts. Reported diff tokens include the coverage warning.

Preexisting shared bodies do not by themselves imply a copy or swap when an unchanged declaration remains at its established locator. New distinctive copy/swap evidence still prevents an unjustified identity join. This matching-rule correction requires rebuilding older generations.

For the source diff, byte-identical declarations at the same locator and of the same kind cancel by multiplicity even when their EIDs cannot be joined. These remain separate identities in indexed state and history; the diff reports their count as `coverage.identity_only_transitions`, rather than calling unchanged source a code addition/removal. Unchanged overloads therefore do not obstruct drilldown into the changed overload. Multiple changed overloads remain ambiguous.

The legacy `--derived` mode is available only as an explicit diagnostic comparison. It does not measure indexed behavior and is not used by the MCP server or AACR benchmark.

## Machine-readable output

Pass `--json` to any diff command for structured output that scripts and agents can parse without regexes:

```bash
gita diff main...HEAD --json --budget 4000
```

The JSON object includes `truncated`, `omitted`, the entity list, exact token count, and per-entity hunks.
