# Review the full series

Use the pinned version's merge base and head for every assignment. An empty
diff needs no code passes. For drafts only, return the result for that range.
For a claimed review, proceed to existing threads and completion.

Use the changed paths from `plan-passes`.
For drafts, get the same inventory
from `ori mr review file-coverage BASE HEAD`. Give each reviewer the paths
in its scope and ask it to return the paths it actually examined. A report
looks like `{"reviewed":["src/example.c"],"skipped":{"doc/example.md":"reason"}}`.
Mention a skipped path only if it was in that reviewer's scope. Include
deletions, tests and documentation. Use the new path for renames.
For claimed passes return `coverage` alongside this attempt’s journal `ids`.

## Independent reviewers

Run independent passes in parallel. Give each the [shared brief](../SKILL.md#shared-reviewer-brief)
without its peers' reports. For drafts, apply the same
[scope rule](../SKILL.md#choose-the-assignment-from-the-claim) without creating
a plan. For Markdown-only changes, including renames between Markdown paths,
run only `tests` for file coverage. On resume keep the original role and candidate
IDs and reuse completed passes. Dispatch [Threads](incremental-review.md)
in parallel when assigned. Let `next_action` decide retries.

- `code` reviews production behavior across the series, including interactions
  between commits and components and assumptions shared with tests.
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

## Reconcile results

Group findings by cause and check contradictions against the pinned evidence.
Keep the attribution of each issue to its original change. For regressions-only
requests report what the series introduced or worsened. Follow the claim's
independent triage and publication rules.

For drafts, combine the reviewers' coverage objects in an array and pipe it
to `ori mr review file-coverage BASE HEAD --reports-stdin` before returning
the drafts. Include remaining gaps and reasons.
