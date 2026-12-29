# Coordinate SCST pull request reviews

Review `SCST-project/scst` on GitHub even if the bound checkout's origin is
a personal fork. Check the requested URL against `web_url`. Fetch missing
objects in the bound checkout from the target PR ref
`refs/pull/NUMBER/head` or the named fork without checking out the branch.
Verify the fetched commit against `version.head`.

Inspect open, resolved and outdated threads, earlier reviews, issue comments
and linked issues. Summarize known findings in the shared brief. Recheck
outdated findings against the current code before acting. Avoid repeating a
resolved or accepted cause unless the series reintroduces it or worsens its impact.

Read check runs, commit statuses and Actions evidence in `ci`. Report missing
coverage explicitly. Attribute `synthetic_ci` separately to its commit and
verified target and head parents.

Prioritize a specific trigger, consequence and actionable correction.
Keep unrelated and pre-existing concerns private.
