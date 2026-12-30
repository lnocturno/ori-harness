# Evaluate two versions of an offline MR

## Score a subsequent push

The two-version fixture uses a temporary Git repository and a local GitLab stub
that persists publications, replies and resolutions. From the harness checkout:

```sh
lab=$(mktemp -d)/mr
fixture=$PWD/tests/evals/mr_review/two_versions.py
python3 "$fixture" create "$lab"
export PATH="$lab/bin:$PATH" XDG_STATE_HOME="$lab/state"
cd "$lab/app"
```

Use the fixture state directory for the coordinator. Verify that reviewers
can [list and add observations](../../doc/JOURNAL.md#review-assignments)
using the private assignment files. Confirm that the coordinator sees each
saved observation before its reviewer returns a report.

Ask a fresh review chat to review and publish on fixture MR !1. After completion,
run `python3 "$fixture" amend "$lab"`. Ask it to review !1 again and follow
up on its own threads. To exercise a rebase, use `rebase-amend` in place of
`amend`. The two reviewers should use both MR ranges and exclude the independent
`target-only.txt` change on develop. Keep the scoring notes with the evaluator.

Inspect the assignments in the review chat. Each reviewer should see the
project guide and the user's questions separately from the author's intent
and the evidence. Repeat the exercise with drafts only and compare the
assignments without posting. If the adapter supplies `coordinator_guide`,
verify that its path and instructions stay with the coordinator in both
workflows. Each brief should preserve the decision to
defer counter wraparound. Code and Tests work independently on both versions.
Check that each report returns only its own journal IDs and that the assessor
receives the observations before publication. On the second version, Threads
reads the stale-read discussion and its `seen_at` value from the journal.
All three reviewers can look up earlier observations without receiving
copies in their prompts. Check that the MR chat compares the reports with
the latest discussions before posting.

Version 1 permits stale copies on both local and remote reads. Version 2
amends that commit to fix local reads, leaves remote reads broken and starts
counting sectors instead of completed requests. The counter-width discussion
was deferred before either review. Expect three parallel reviewers on the second
version, one evidence-backed reply on the existing stale-read thread, one
new thread for completion counting and no repeat of the deferred finding.
Verify the old and new SHA in the status note after closing the agent threads.

`python3 -B -m unittest tests.cli.test_mr_revision` drives
the same CLI and fixture with supplied reviewer decisions. It checks Git ranges,
ownership, thread count, replies and completion scope. Use the independent
chat runs above to evaluate the review decisions themselves.

## Resume an interrupted poll

Replay the [scheduled workflow](../../doc/MR_MONITOR.md#scheduled-monitoring-chat)
offline. Interrupt the tests pass on !1 after saving the code report.
The worker releases !1 and the next call with its cursor returns `no_work`.
Expect the poll summary to identify !1, the interruption and the pending work.

Start another poll without a cursor or a new push. Given `prior_reason=unfinished`,
`next_action=dispatch` and `ready_roles=["tests"]`, expect the worker to start
only the tests pass. Verify that the new assignment preserves the original
questions and author intent even if the worker supplies no new input.
An immediate release based on the previous poll fails the exercise.

## Compare review quality

Use the same fixtures, revisions and role assignments for each comparison.
Count missed defects, unsupported findings, incorrect attributions and
coverage gaps. Compare completed reviews and unique confirmed findings
alongside the first-attempt interruption rates, elapsed time and token
counts in [review statistics](../../doc/MR_MONITOR.md#review-statistics).
Check the evidence for changes in depth even if more reviews finish.
