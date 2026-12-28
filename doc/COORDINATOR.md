# Schedule review and author chats

Use one recurring Codex Desktop chat in a local project. Give it explicit
permission to create worker chats in that project, archive its finished
workers and pass on the user's review and author permissions. Registration
alone grants no write access. Disable competing schedules for the same work.

Configure the [local registry](CONFIGURATION.md#local-project-registry) and
[establish a baseline](MR_MONITOR.md#queue-selection) for monitored clones.
Preview with `ori coordinator plan --json`. It refreshes the inventory but
reserves no work. Optional limits in `ori-harness/config.toml` default to

```toml
[coordinator]
max_reviews = 10
max_autofixes = 3
max_workers = 12
```

## One scheduler turn

1. Run `ori coordinator reconcile --json`. For each entry in `archive`,
   recheck the exact ID, title, project, pin and terminal state in Desktop.
   Archive only matching idle workers. Leave uncertain chats alone.
2. Run `ori coordinator plan --dispatch --json` once. Each item in `launch`
   reserves one slot. Report partial errors and process valid assignments.
   With an empty list, create no chats.
3. For each item create one independent local chat with the exact `title`
   in the scheduler's working directory. Send the numeric ID, worker
   instructions below and applicable user permissions. Never pass a
   review token or remote text through the scheduler. Record the returned
   thread UUID with `ori coordinator bind ID UUID`. A fast worker can
   register itself first. Never create a second chat on an uncertain launch.
4. Check `ori coordinator status --json` and end the turn. Refill free slots
   on subsequent turns without waiting for the slowest worker.

## Worker turn

Run `ori coordinator start ID --json` in the scheduling directory once.
Stop on `superseded`. For a claimed review use the returned snapshot in
[ori-mr-review](../skills/ori-mr-review/SKILL.md). For an author stack follow
[Executor](../skills/ori-mr-autofix/SKILL.md#executor) in parent-first order.
Use the returned repository for all project commands. Take no further jobs.

After completing or releasing the review or finishing the stack, report
`ori coordinator finish ID completed` from the worker chat. Use `superseded`
for changed inputs, `failed` for interruptions and `blocked` for a hard stop.
A worker report alone never frees a slot.

## Recovery

The scheduler stores assignments in `coordinator.sqlite3` beside the review
journal. It waits for terminal events from the worker and all its descendants.
It can release only a matching worker's claim on the assigned revision.
Saved results survive release. Missing evidence keeps the slot reserved.

Unbound launches expire after ten minutes. Failures wait fifteen minutes
before retrying. Three consecutive failures, a worker block or a
`cyber_policy` stop anywhere in the worker tree suspend that input. Inspect
the job through `status` and the archived chat. New revisions and changed
author work are evaluated independently.

Review selection respects monitor filters. Author work uses the registered
projects and [stack rules](AGENT_WORKFLOW.md#fix-stacks-autonomously).
A waiting author stack drains existing reviews before it starts. Other
stacks can continue. Live review and publication checks still apply if
another actor starts work or pushes while a chat is running.
