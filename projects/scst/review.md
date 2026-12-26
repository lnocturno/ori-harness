# Review SCST pull requests

Use the shared `$ori-mr-review` assignments and journal. The review target is
`SCST-project/scst` on GitHub even if the checkout's origin is a personal fork.
Check the requested URL against `web_url` before claiming a number. Use the
bound checkout for object reads. Fetch missing objects from the target PR ref
`refs/pull/NUMBER/head` or the named fork without checking out the branch.
Verify the fetched commit against `version.head`. Compare `version.base`
with that head. `target_tip` is the base branch tip at observation time.

Read the pinned tree's `AGENTS.md`, relevant subsystem guides and
`CONTRIBUTING.md`. Trace changes across SCST core, handlers, transports
and user-space tools. For kernel changes check ownership on error and
teardown paths, lock context, command completion and supported kernel APIs.
Distinguish a confirmed failure from a concern that needs hardware, session
traffic or a live stack. Never operate a live storage target during a review.

Inspect open, resolved and outdated threads, earlier reviews, issue comments
and linked issues. An outdated line can still describe a live defect.
Recheck its trigger on the new head. Avoid repeating a resolved or accepted
cause unless the series reintroduces it or makes its impact worse.
Read check runs, commit statuses and Actions evidence in `ci`. Report missing
coverage explicitly. Attribute `synthetic_ci` separately to its commit and
verified target and head parents.

Prioritize a specific trigger, consequence and actionable
correction. Keep unrelated and pre-existing concerns private. Follow the
publication procedure in `$ori-mr-review`
for individual finding threads. Replies and resolutions each require their
own authorization. Leave approval and merging to people.
