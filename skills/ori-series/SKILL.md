---
name: ori-series
description: Prepare a committed branch in a clone bound to ori-harness. Design reviewable patches from the combined diff while preserving the base and final Git tree.
---

# Prepare a patch series

## Select the history

Run `ori-workflow project --require series` in the requested checkout.
On failure report the diagnostic and stop. Read the returned `guide` and
applicable `AGENTS.md` files. Run Git commands from the returned `repository`.
Identify the local branch (`target_ref=refs/heads/BRANCH`) and the last commit to keep
(`base`). Use the supplied series base when given. For a branch alone, use
its unique merge base with the intended target branch. Default to the local
branch named by `base_branch`. Record the base and branch tip (`original_tip`)
as full SHAs. If the caller supplies a passing tip, stop unless it matches
`original_tip` before preparation. If `base` equals `original_tip`, report
an empty range and stop. Verify that the base is an ancestor of the tip.
Clarify an ambiguous branch or base before rewriting history.

A branch name alone requests the full preparation below. Honor a narrower request such as folding
one fix into its owner. For a review-only request, return findings.

## Form reviewable commits

Design the series from the full diff before looking at the existing patch boundaries.

```sh
git diff --no-relative --ignore-submodules=none "$base" "$original_tip"
```

Sketch a subject for each proposed patch and
identify the change a reviewer can verify at that step. Then consult the
original commits for rationale, attribution and boundaries worth keeping.
Order the patches as follows, skipping empty groups.

1. Put independent fixes for bugs already present at the base first. Each
   should make sense if picked without the rest of the series.
2. Follow with general refactors that preserve behavior and stand on their
   own or prepare several later patches.
3. Order the main fixes and features by dependency. Place a refactor needed
   for just one change immediately before that change. Group a handler, its
   caller and its error handling when they implement one behavior.
4. Apply the project's grouping and ordering rules from the guide to tests
   and documentation. These rules take precedence for test-only fixes.

Before accepting the existing boundaries, read the changed lines in commit
order with `git log --reverse -p --no-relative --ignore-submodules=none "$base..$original_tip"`.
For a large range,
read the patches in batches. Subjects, diffstats and hunk headers alone cannot
show which patch introduced a line that another patch replaces.

When a later patch moves, removes, wraps or changes the interface of code
added earlier in the series, separate that edit from the new behavior. If
the first patch can already use the final structure and do its job, put the
structural edit there. Keep each distinct behavior in its own patch. Leave
a generalization with a later caller when that caller first makes it useful.

Fold review fixes and lint corrections into the patch they complete. Keep a test
edit in an implementation commit only when that commit's interface or behavior
change would otherwise prevent an existing test from building or passing.
Keep that adaptation minimal. New coverage belongs in the test commits above.
Split mixed commits and drop superseded implementations. Write subjects in the
project's commit style and explain the reason in the body where needed.

If the boundaries, order and subjects already match the plan, verify that
`git show-ref --verify --hash "$target_ref"` still returns `original_tip`.
If the branch moved, stop when the caller supplied a passing tip. Otherwise
reassess the new range. Stop if the branch disappeared or the user pinned
a different tip. Keep all commit IDs for an unchanged series. Report the
base, unchanged tip, count, subjects and tree ID
from `git rev-parse "${original_tip}^{tree}"`. Continue with any requested
next task without creating a candidate worktree or running `ori-workflow deliver-rewrite`.

Otherwise rewrite only `base..original_tip` in a temporary detached worktree at the original tip.
Adjust individual commits or repartition the range to fit the plan.
Preserve authorship, attribution, and other worktrees and their local edits.

## Verify and deliver

Review the intermediate commits and compare the two sequences with
`git range-diff --no-relative --ignore-submodules=none "$base" "$original_tip" "$candidate_tip"`,
where `candidate_tip`
is the new committed HEAD. From the original checkout, run
`ori-workflow deliver-rewrite` with the local branch name and the detached candidate.

```sh
ori-workflow deliver-rewrite --worktree "$candidate_worktree" --branch "${target_ref#refs/heads/}" \
    --base "$base" --original "$original_tip" --head "$candidate_tip"
```

On success report the returned counts, subjects, base, tips and matching tree
ID. On failure report the diagnostic and the location of the retained worktree.
Standalone preparation ends here. Never start a check or repair loop.

## Verify a passing report

When a caller supplies a PASS, verify the original report locally against
the final branch before returning, even if the series was already in order.

```sh
ori-workflow report DIR --require SCOPE --branch BRANCH --base BASE --head FINAL_SHA
```

Keep the caller's profile, targets and any `--only` analyzer selection.
Return the checked SHA (`checked_head`) and final SHA (`head`). Keep the
original report intact. A verified rewrite preserves the base and tree.
If verification fails, return the reason to the caller. The caller must
recheck the final tip if the evidence is unusable. Stop on branch movement
or a different range.
