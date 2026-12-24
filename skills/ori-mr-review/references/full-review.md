# Review the full series

Use the pinned version's merge base and head for every assignment. An empty
diff needs no code passes. For drafts only, return the result for that range.
For a claimed review, proceed to existing threads and completion.

Use the changed paths from `plan-passes`. For drafts, get the same inventory
from `ori mr monitor file-coverage BASE HEAD`. Give each reviewer the paths
in its scope and ask it to return the paths it actually examined. A report
looks like `{"reviewed":["src/example.c"],"skipped":{"doc/example.md":"reason"}}`.
Mention a skipped path only if it was in that reviewer's scope. Include
deletions, tests and documentation. Use the new path for renames.
For claimed passes include this object under `coverage` in the pass report.

1. For a new nonempty review, including drafts, dispatch `code` and `tests`
   in parallel. For a diff consisting only of Markdown changes, including
   renames between Markdown paths, dispatch just `tests`; the independent
   `series` pass still reviews the entire diff. Include one `kernel` reviewer
   for the `kernel` scope. For drafts, apply the same
   [scope rule](../SKILL.md#choose-the-assignment-from-the-claim) without
   creating a plan. Resume saved plans with their original role and candidate IDs.
   Reuse completed passes.
   - **Production code (`code` and `kernel`).** Give both reviewers the same base,
     head and production scope. Ask each to independently review the changes
     against the pinned implementation and contracts. Only `kernel` uses the
     vendored kernel review guides, choosing techniques relevant to the change.
   - **Tests and support (`tests`).** Review the test and support changes
     in the assigned scope. Attribute defects exposed by
     tests to the code that causes them.
2. Refresh the discussions and dispatch one fresh `series` reviewer. Its job
   is to find additional defects across the **entire pinned diff**, including
   tests and cross-component interactions. Give it the shared MR brief, the
   unchecked paths and reasons from `first_round_coverage.unreviewed` in the
   pass result or claimed `show`. Also inspect `first_round_covered_skips`: these
   retain the role and reason when another first-round reviewer read the path but
   an independent assigned reviewer explicitly skipped it. Give the series reviewer
   the compact candidate index below. Use
   the index only to suppress duplicate causes. Keep first-round reports,
   reviewer transcripts, verdicts and supporting evidence with the coordinator.
   The reviewer works without the kernel guides. It reports new causes or,
   if it finds none, the additional paths it examined. Run it even when the
   index is empty. For the series receipt, list every changed path as personally
   reviewed or skipped with a reason. First-round coverage stays separate. If its own review exposes a specific contradiction, it
   identifies the candidate ID and conflicting code. Only then supply that
   candidate's evidence, if needed to resolve the contradiction.
3. For each confirmed cause, retain its contributing reviewer turns and evidence
   at base and head. Include pre-existing defects encountered while tracing
   the series only when the caller's scope allows them. For a regressions-only
   request, show what the series introduced or worsened relative to the base.
   Finish after round two. A missing required result leaves the review pending.

### Prepare the candidate index

Use `series_brief` returned with `ready_roles: ["series"]` from the last
`pass-result` or the refreshed claimed snapshot. For drafts, run the
`ori mr monitor series-brief` offline command with `{"required":["code","tests","series"],"results":{...}}`,
including `kernel` when assigned. For a Markdown-only plan, `required` is
`["tests","series"]`. Put each first-round report under its role.
The output includes each candidate's location, cause, trigger and effect.
An ID such as `tests-2` refers to the second finding in that role's saved
report. Identical summaries share a row and retain every source ID. Provide
`findings: []` when the reviewer found no defects.

Report any remaining paths and reasons with the result. For drafts, combine
the reviewers' `coverage` objects in an array and pipe it to
`ori mr monitor file-coverage BASE HEAD --reports-stdin` before round two
and again before returning the drafts.
