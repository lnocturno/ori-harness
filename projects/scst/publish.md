# Describe an SCST pull request

Use local `master` for a mainline draft and the intended release branch
for a release series. Read `CONTRIBUTING.md` at the selected head. Write
one English PR title for the series, using nearby subjects to choose the
registered prefix and vocabulary. Include a task number only when known.

Write the PR description in English for SCST developers who have yet to
read the patches. Start with the problem and its effect on developers or
on SCST. Explain the decision that changes the behavior. For an internal
refactor, explain what moved or became simpler and what stayed the same.

Publish from a topic branch of `SCST-project/scst`. Use a passing
`ori-check` report for the exact merge base and source SHA.
