# MR dispatcher

Use one recurring Codex Desktop chat in a local project. Disable competing
schedules for the same work.

Check [reviewer journal permissions](JOURNAL.md#review-assignments).
Configure the [local registry](CONFIGURATION.md#local-project-registry) and
[establish a baseline](MR_MONITOR.md#queue-selection) for monitored clones.
Preview with `ori mr dispatcher plan --json`. It refreshes the inventory but
reserves no work. Review and Autofix share ten worker slots across all
projects. Each assignment uses one slot, including any child reviewers.
To change the default, set the single limit in `ori-harness/config.toml`

```toml
[dispatcher]
max_workers = 10
```

Remove separate role limits when updating. Refresh the inventory with
the first dispatcher round before relying on cached status.

## Desktop setup

Save the Desktop project ID, dispatcher thread ID and the user's explicit
instructions in `$XDG_CONFIG_HOME/ori-harness/dispatcher.toml` (default
`~/.config/ori-harness/dispatcher.toml`). Keep these local. For example,

```toml
dispatcher_thread = "<thread UUID>"
project_id = "<Desktop project ID>"
review = "Return review drafts only."
autofix = "Prepare local changes only. Do not publish, reply or resolve."
```

Use the actual permissions for the workflows enabled on this workstation.
The dispatcher forwards only the matching instruction verbatim. Registering
a repository alone grants no write access.

Set the recurring prompt to invoke
[`$ori-mr-dispatcher`](../skills/ori-mr-dispatcher/SKILL.md) for one round.
Name the local project and explicitly request creating assigned chats,
forwarding the configured role instructions and archiving finished workers.

Each scheduled tick refreshes the inventory once, releases completed
assignments and fills free slots. The dispatcher launches and binds new
workers before archiving finished chats, then checks both operations in
the final report and exits.
Workers can span several rounds. On a 15-minute schedule, if four of ten
workers finish between ticks, the next tick can start up to four new
assignments while the other six continue.

Use `ori mr review status` for monitored reviews and `ori mr status` for
your requests and autofixes. After the round,
`ori mr dispatcher report ROUND` reads its saved report. Add `--json` for
the underlying assignments and acknowledgements.

## Worker turn

Run `ori mr dispatcher start ID --json` in the scheduling directory once.
Stop on error or `claimed=false`. For a claimed review use the returned
snapshot in [ori-mr-review](../skills/ori-mr-review/SKILL.md). For an author
stack follow [Executor](../skills/ori-mr-autofix/SKILL.md#executor) in
parent-first order. Use the returned repository for all project commands.

The dispatcher discovers stacks once per round. An autofix worker reads
only its assigned requests, including dependencies it cannot edit. It
rechecks the account, branch relationships, revisions, target tips, failed
checks and eligible findings. A changed assignment returns to the queue
before any edits. The next round discovers new requests and dependencies.

After an interruption the next assigned coordinator checks `publication_due`
and current permissions before dispatching reviewers. It can deliver an
unchanged confirmed decision or repair the receipt and status note. The
scheduler records terminal events for issued reviewers without a saved
report when recovering the original claim. Never send drafts from
the queue or read worker transcripts to recreate observations.

The final `ori mr review complete` transaction records a receipt for
the worker and revision. Releasing a claim leaves a review unfinished.
Scheduled author work pins all original ranges, the target and the
discussion snapshot before editing. The publisher records each confirmed
SHA. Use [`ori mr dispatcher result`](../skills/ori-mr-autofix/SKILL.md)
for each other eligible member. Only confirmed publication and verified
no-change results complete a stack. Keep prepared work for the next turn.

## Interruption codes

Only for an interrupted assignment, run
`ori mr dispatcher finish ID --reason CODE [--detail TEXT] --json` in the
scheduling directory. Skip this step if `start` failed or returned `claimed=false`.

Use `cyber_policy` for a confirmed policy stop. Other worker codes are
`turn_aborted`, `system_error`, `forge_error`, `revision_changed`,
`claim_lost` and `interrupted`. Keep secrets and forge text
out of the optional detail. A worker cannot declare success or free a slot.

## Queue and recovery

The dispatcher stores tasks, attempts and rounds in
`$XDG_STATE_HOME/ori/dispatcher.sqlite3`. A task belongs to one local project,
forge account, repository, role and request or stack root.

The reviewer saves its completion receipt and removes its claim in one
[project journal](MR_MONITOR.md#project-journal) transaction. The dispatcher
checks the project, account, request, revision and worker label when recording
the outcome in the queue. If a scheduling turn rolls back, the next turn can
read the same receipt. Releasing a claim alone cannot complete a review.

Drain active workers and reconcile publications before switching versions.
Archive the queue together with the project journals.

- `PENDING` waits for a slot. Every round refreshes current inputs, including
  at capacity. An incomplete scan keeps unseen work without dispatching it.
- `RUNNING` reserves one attempt and its exact inputs. The dispatcher waits
  for terminal events from the worker and all descendants before releasing
  a matching claim. Unbound launches expire after ten minutes.
- `DONE` requires successful receipts. The monitor can request another
  follow-up even with the same task key if the completion note is missing.
  A completed autofix still suppresses unchanged work. Previous attempts
  retain their revision, number, thread, timestamps and interruption reason.

Each round records when a task first waits on a dependency, including
a worker reserved in that round. The clock follows the task inputs,
stack member and dependency until the wait ends. Reading status and
previewing a round leave the clocks and queue priorities unchanged.

An interrupted review returns to the tail of the queue in the round that
detects the interruption. After releasing stopped workers' claims, the
dispatcher checks which requests still need review. An eligible review can
start again in that round if a slot is free, even on the same revision.
The report lists the interrupted attempt and the new launch separately.
Unfinished autofixes wait until the next round.

The interruption reason does not affect scheduling. The
[review plan](MR_MONITOR.md#retry-and-completion-rules) determines which
roles remain pending. A partial completion stops retries on the same
revision. Recheck the live revision before starting.
Archive confirmation is independent of task completion. Missing
acknowledgements appear in the report.

If a review records missing discussions, keep the task pending with
their IDs. The regular inventory refresh retries the read without a
worker while only those discussions are missing. A change to a tracked
thread or a new revision can launch work immediately.

The dispatcher polls projects with review enabled or an active Autofix
selection. Set `review` to `"others"` or `"all"` for review jobs. For author
jobs, set `autofix = true` and select at least one request. The worker checks its
grant again at startup. Author work follows the
[stack rules](AGENT_WORKFLOW.md#fix-stacks-autonomously). Reserve the whole
stack for one author on selection. A pending feedback fix blocked by
another member leaves other requests available for review. Live review
and publication guards still apply.

When updating, existing requests begin unselected, including previously
automated stacks. Replace per-request prompt exceptions with explicit
[selection](AGENT_WORKFLOW.md#fix-stacks-autonomously). Only selected
members can trigger work. Startup rechecks the selection and author writes
require it again under the request lock.

After a confirmed push, the dispatcher compares open findings on that
head with the conversations handled by the author. A moved line anchor
or an interrupted review alone does not trigger another fix. New or
edited feedback and a fresh `partial` or `unchanged` thread verdict can
reopen work. A verified `no_changes` also acknowledges the current
verdict. The author still pins the full discussion snapshot for writes.

Schedule rebases and confirmed CI failures first. While such a stack waits
for an autofix slot or its next retry, defer new reviews of editable
members. Reviews of read-only dependencies remain eligible. Active reviews
keep their claims. Independent reviews can use free
slots. Once the autofix completes, identical inputs allow review to proceed
even if the worker verified that no changes were needed.
