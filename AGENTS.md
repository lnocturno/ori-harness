# Developing ori-harness

Before editing, follow the [development guide](projects/ori-harness/dev.md)
for worktree isolation, regression coverage and checks.
Write project text and commit messages in English. Append commits to the
task branch. Squash, amend delivered work or publish only on explicit request.

## Design principles

Apply the [shared development principles](doc/HARNESS.md). Use the
[source map](doc/AGENT_HARNESS.md) to find where a rule belongs.

- Give each workflow one clear responsibility. Keep the common path short.
  Before adding a command or option, check what the agent, existing
  skills and Git already provide.
- Explain the goal and constraints in the skill. Put deterministic checks
  in scripts and leave room for the agent to investigate.
- Preserve the user's intent through delegation and retries. Pass the
  original request and applicable decisions intact. Keep instructions
  added by the harness distinguishable from the user's words.
- Justify each extra model call, context transfer and repeated check by
  what it adds. Delegation should save the coordinator from doing the same
  investigation again.
- Weigh the cost of exceptional paths against the work they protect.
  When a clear stop leaves the user's work intact and a simple way to
  continue, prefer it to elaborate recovery for a speculative case.
- Make outcomes verifiable. Identify what ran, on which revision, what
  changed and what remains uncertain. Distinguish a prepared result from
  one that was checked, published or integrated.
