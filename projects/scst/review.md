# Review SCST pull requests

Never operate a live storage target during a review.

## Reviewers

Read the pinned tree's `AGENTS.md`, `CONTRIBUTING.md` and relevant subsystem
guides. Follow relevant interactions between SCST core, handlers, transports
and user-space tools within your assignment. Distinguish confirmed behavior
from questions that require hardware, session traffic or a live stack.

For the `kernel` pass, check ownership on error and teardown paths, lock
context, command completion and supported kernel APIs where applicable.

## Review coordinator

Use the shared `$ori-mr-review` assignments and journal. The review target is
`SCST-project/scst` on GitHub even if the checkout's origin is a personal fork.
Check the requested URL against `web_url` before claiming a number. Use the
bound checkout for object reads. Fetch missing objects from the target PR ref
`refs/pull/NUMBER/head` or the named fork without checking out the branch.
Verify the fetched commit against `version.head`. Compare `version.base`
with that head. `target_tip` is the base branch tip at observation time.

Inspect open, resolved and outdated threads, earlier reviews, issue comments
and linked issues. Summarize known findings in the shared brief. Recheck
outdated findings against the current code before acting. Avoid repeating a
resolved or accepted cause unless the series reintroduces it or worsens its impact.

Read check runs, commit statuses and Actions evidence in `ci`. Report missing
coverage explicitly. Attribute `synthetic_ci` separately to its commit and
verified target and head parents.

Prioritize a specific trigger, consequence and actionable correction.
Keep unrelated and pre-existing concerns private. Follow the publication
procedure in `$ori-mr-review` for individual finding threads. Replies and
resolutions each require their own authorization. Leave approval and merging
to people.
