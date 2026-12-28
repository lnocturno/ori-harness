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

Save the Desktop project ID, scheduler thread ID and the user's explicit
instructions in `$XDG_CONFIG_HOME/ori-harness/coordinator.toml` (default
`~/.config/ori-harness/coordinator.toml`). Keep these local. For example,

```toml
scheduler_thread = "<thread UUID>"
project_id = "<Desktop project ID>"
review = "Return review drafts only."
autofix = "Prepare local changes only. Do not publish, reply or resolve."
```

Use the actual permissions for the workflows enabled on this workstation.
The scheduler forwards only the matching instruction verbatim. It cannot
grant authority by registering a repository or selecting a task.

1. Run `ori coordinator tick --json` once from the configured scheduler chat
   and project directory. It collects terminal workers, skips inventory when
   full and reserves available slots. Process valid entries even on
   `INCOMPLETE` and report errors.
2. For each `archive` entry recheck the ID, title, project, pin and terminal
   state in Desktop. Archive only matching idle workers.
3. For each `launch` pass its `create_thread` arguments unchanged to Desktop.
   Bind the returned UUID with `ori coordinator bind ID UUID`. A fast worker
   can register itself first. Never duplicate an uncertain launch.
4. Report this turn's results and errors. Use `ori coordinator status --json`
   for diagnostics. Refill slots on subsequent turns without waiting.

When updating an existing schedule, let active workers finish under their
original instructions. Replace the separate reconciliation and dispatch
commands with `tick` and remove hand-written worker prompts.

## Worker turn

Run `ori coordinator start ID --json` in the scheduling directory once.
Stop on `superseded`. For a claimed review use the returned snapshot in
[ori-mr-review](../skills/ori-mr-review/SKILL.md). For an author stack follow
[Executor](../skills/ori-mr-autofix/SKILL.md#executor) in parent-first order.
Use the returned repository for all project commands. Take no further jobs.

The final `ori mr review complete` transaction records a receipt for
the worker and revision. Releasing a claim leaves a review unfinished.
Scheduled author work pins all original ranges, the target and the
discussion snapshot before editing. The publisher requires that assignment
and records each confirmed SHA. For other outcomes use
[`ori coordinator result`](../skills/ori-mr-autofix/SKILL.md) per eligible
member. A prepared commit is local. A missing result fails the assignment.

Only use `ori coordinator finish ID OUTCOME` on interruption. Use
`superseded` for changed inputs, `failed` for transient failures and
`blocked` for a hard stop. A worker report alone never frees a slot.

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
