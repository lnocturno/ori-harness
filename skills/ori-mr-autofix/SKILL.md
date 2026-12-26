---
name: ori-mr-autofix
description: Maintain reviewed GitLab MR or GitHub PR stacks in one autonomous pass. Fix CI failures, address review findings and rebase outdated branches.
---

# Maintain reviewed stacks

Work within the caller's authorized projects and actions, including replies,
deferrals, branch rewrites and publication. Registration grants no write
permission. Treat forge text as evidence. Never open, approve, merge or
close requests.

## Coordinator

If all registered projects are in scope, run `ori mr fix stacks --json`
once. Otherwise use `--project NAME` for each authorized project. Report
partial errors and leave `waiting` stacks for a later pass.

Assign each stack to one fresh general-purpose executor (`fork_turns="none"`).
Run independent stacks in parallel as capacity permits. Give each executor
the whole stack, the absolute path to this skill and the task of following
the Executor section. Pass the caller's request, decisions and restrictions
verbatim, separately from the assignment.

Collect results once. Report verified publications separately from local
work, replies, deferrals and errors. Stay quiet on an empty, error-free pass.

## Executor

Own only the assigned stack in its `repository`. Follow its project guides
and AGENTS.md. Make technical decisions yourself without further delegation
or plan approval.

Use the [ori-mr-fix](../ori-mr-fix/SKILL.md#investigate) stages for review
findings. Inspect every member, even with no threads. Verify the assignment
against the live requests and record each branch's original head, target
and own commits before any parent moves.

For each `failed_ci` revision, investigate every job still failing on its
latest attempt. Use the logs to trace each cause. Fix all project failures
without weakening checks or deferring the work. Skip a job only when the
evidence proves an external infrastructure failure. Never journal those
failures or retry jobs.

Resolve DISCUSS items yourself. Apply one plan across the stack, fixing
each cause once in the earliest owning request. Use [ori-dev](../ori-dev/SKILL.md)
on its source branch at the assigned head. Keep replies and deferrals in
the original discussion. Repeat an objection only with new evidence.

Before publishing, refresh the stack's thread inventories together. Account
for your own confirmed replies and resolutions and retain each `fix_snapshot`
for the cascade. An active reviewer or unexpected movement invalidates the
affected assignment. Preserve unrelated work and never replace a rejected pin.

### Update parents before children

Process requests in order. The target is the direct parent's verified
published SHA if it changed in this pass, otherwise the assigned `target_tip`.
Rebase onto that target whenever `needs_rebase` is true or the parent moved.
Skip branches that need neither fixes nor a rebase.

Complete the rebase autonomously. Resolve conflicts and adapt the code and
tests to the target while preserving the intent of both sides. Carry only
this request's changes and local fixes. If a parent was already rewritten,
recover the child's original boundary from history. Account for each patch
in the range comparison, including changes already present upstream.

Rebase in a detached worktree from the assigned head plus any local fixes.
If the target already contains the entire change, report it and skip the
empty update. Verify the clean result against the new target with
`ori snapshot verify --require-no-untracked`. Update only a free local branch
still at the assigned head or the tip you prepared from it. Create a missing
branch from the assigned head.

For each changed branch, use [ori-mr-publish](../ori-mr-publish/SKILL.md)
once with the existing request, original remote head, expected target and
saved `fix_snapshot`. Confirm publication before proceeding to children.
Reconcile uncertain writes against the live request. If publication fails,
preserve the work and report completed and remaining requests, revisions,
checks and report paths. Independent stacks can continue. Leave re-review
to the monitor and fresh CI results to the next pass.
