# Review the full series

Use the pinned version's merge base and head for every assignment. An empty
diff needs no code passes. For drafts only, return the result for that range.
For a claimed review, proceed to existing threads and completion.

Use the changed paths from `plan-passes`. For drafts, get the same inventory
from `ori mr review file-coverage BASE HEAD`. Give each reviewer the paths
in its scope and ask it to return the paths it actually examined. A report
looks like `{"reviewed":["src/example.c"],"skipped":{"doc/example.md":"reason"}}`.
Mention a skipped path only if it was in that reviewer's scope. Include
deletions, tests and documentation. Use the new path for renames.
For claimed passes include this object under `coverage` in the pass report.

## First round

Run independent passes in parallel. Give each the [shared brief](../SKILL.md#shared-reviewer-brief)
without its peers' reports. For drafts, apply the same
[scope rule](../SKILL.md#choose-the-assignment-from-the-claim) without creating
a plan. For Markdown-only changes, including renames between Markdown paths,
run only `tests` in this round. On resume keep the original role and candidate
IDs and reuse completed passes.

- `code` reviews the production changes.
- `tests` reviews tests and supporting changes. It may read production code
  to understand the behavior under test. Attribute any defect to its cause.
- For kernel scope, `kernel` independently reviews the same production changes
  as `code`. Give only this reviewer the kernel instructions below.

### Kernel instructions

Use the vendored Linux kernel review guides. From the resolved directory of
`$HOME/.agents/skills/ori-mr-review`, open `../../vendor/review-prompts/kernel/review-core.md`
and follow the relevant technical references relative to its directory.
When a conclusion depends on a kernel guarantee, read the relevant section
in full and verify it against the code and target kernel version. Cite the
section and code for findings that rely on it.
Report unavailable guidance as a coverage limit. Return the review directly
to the caller even if an upstream guide requests a file or submission.

## Second round

Refresh discussions and give a fresh `series` reviewer the updated brief,
the [candidate index](#prepare-the-candidate-index) and the gaps and reasons
from `first_round_coverage.unreviewed` and `first_round_covered_skips`.
Ask it to review the entire pinned diff independently, including tests,
and report additional findings. The index helps avoid duplicate causes.
Run this pass even when the index or gap list is empty.

Keep first-round evidence with the coordinator. If `series` identifies a
specific contradiction by ID and code location, supply the relevant evidence.
Account independently for every path reviewed or skipped with a reason.

Group findings by cause and retain all contributing turns and evidence at
base and head. Include pre-existing defects only within the caller's scope.
For regressions-only requests show what the series introduced or worsened.
A missing required result leaves the review pending.

### Prepare the candidate index

Use `series_brief` returned with `ready_roles: ["series"]` from the last
`record-pass` or the refreshed claimed snapshot. For drafts, run the
`ori mr review series-brief` offline command with `{"required":["code","tests","series"],"results":{...}}`,
including `kernel` when assigned. For a Markdown-only plan, `required` is
`["tests","series"]`. Put each first-round report under its role.
The output includes each candidate's location, cause, trigger and effect.
An ID such as `tests-2` refers to the second finding in that role's saved
report. Identical summaries share a row and retain every source ID. Provide
`findings: []` when the reviewer found no defects.

Report any remaining paths and reasons with the result. For drafts, combine
the reviewers' `coverage` objects in an array and pipe it to
`ori mr review file-coverage BASE HEAD --reports-stdin` before round two
and again before returning the drafts.
