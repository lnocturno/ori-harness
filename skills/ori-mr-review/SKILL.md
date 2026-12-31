---
name: ori-mr-review
description: Review GitLab merge requests and GitHub pull requests, verify later pushes and publish confirmed reviews on explicit invocation.
---

# Review a merge request or pull request

Coordinate independent static reviews of a pinned change. Preserve the
user's scope, questions and decisions across rounds, retries and pushes.
Keep code unchanged. Never import or execute the change, build, run tests
or trigger checks locally or elsewhere. Cite existing CI with its matching
SHA, state and URL. Report what the evidence cannot establish.

Keep tokens, tasks and keys private. Only the coordinator contacts the forge.
Explicit invocation on a ready request authorizes findings and maintenance
of one current report. Default generic reviews to drafts. Honor scheduled limits and
drafts-only requests. Replies and resolutions each require authorization
and apply only to agent-owned threads. Never approve, merge or close a request.

## Pin the requested revision

Use the bound repository and decimal IID. Verify `github_repository` for GitHub.

- For `ori mr dispatcher start` or `ori mr monitor next`, use the returned
  claim and `repository` directly. Never start twice. Stop on `claimed=false`.
- For a current request run `ori mr review start IID`. Pin a scan entry
  with `--version VERSION_ID`. Skip stale queue entries. If unclaimed,
  report the reason, completed work or owner and lease deadline.
- Only on an explicit budget reset or retry request, run
  `ori mr review retry IID`. Report whether work was queued and the
  remaining roles or planning step. Leave acquisition to the dispatcher
  unless asked to run the review now.
- For drafts, historical or explicit repeat requests first run
  `ori mr review show IID`. Treat manually requested draft and closed
  requests as drafts only. For a repeat from the last reviewed version use
  `ori mr review repeat IID VERSION_ID`, then refresh the claimed snapshot.
  If replacing your own claim, stop superseded reviewers and pass its token.
  For an explicit full repeat or a changed branch or repository use
  `ori mr review start IID --version VERSION_ID --again`.

Read `guide` and any private `coordinator_guide`. Apply repository instructions
and project attribution rules. Use `review_language` for comments and drafts,
`report_language` for chat. Verify both repositories and branches, `version.base`
and `version.head`. Keep `version.id` for commands and `diff.id` for placement.
Fetch missing objects with `git fetch --no-write-fetch-head` without switching
the shared checkout. Stop if either original endpoint cannot be established.
Refresh with `ori mr review show IID --token TOKEN`. Omit the token for fresh CI.

**Drafts only.** Skip claims, journal assignments, writes and completion.
Refresh discussions with unclaimed `show` before dispatch. Follow the
[full review](references/full-review.md) and [draft format](references/publication.md).
Return signed drafts individually in copyable blocks with intended locations.

## Choose the assignment from the claim

Use the [same independent reviewers](references/full-review.md) for the initial
revision and each [new push](references/incremental-review.md).
For `follow_up`, dispatch only the Threads task if requested. It saves
verdicts in its assignment journal. Reassess `recheck_threads` and finish authorized replies or resolutions.
Leave missing threads unverified and closed discussions alone.

On resume, use saved reports even at the same SHA. Check `pending_publications`
and `publication_due` under the current authority, including on a new push.
Before resuming interrupted
coverage, reconcile receipts and [assess outstanding observations](#independent-triage)
from unfinished passes. Use `ori journal show --mr IID --json` for saved history.

Follow the CLI's `next_action` after each operation that returns it.

- `plan_passes` — run `ori mr review plan-passes IID SCOPE --token TOKEN`.
  Use `empty` for a verified empty comparison. Use `kernel` on any revision
  affecting Linux kernel production behavior, including shared
  module code, with `kernel_review=true`. Otherwise use `standard`.
  Apply the same rule to drafts. Add `--extra-reviewer ROLE=MODEL` only
  on explicit request. Each additional reviewer has its own slot.
- `dispatch` — prepare the [reviewer brief](#shared-reviewer-brief).
- `triage` — run [independent triage](#independent-triage).
- `wait` — collect outstanding reports. Never relaunch running roles.
- `reconcile` — [finish](#publish-and-finish), including with `waived_roles`.
- `stop` — follow [interrupted reviews](#interrupted-reviews) for pending work.

## Shared reviewer brief

Check `assigned_paths`, then run `ori mr review tasks IID --token TOKEN --json`.
Use `--input-stdin` for a JSON object with the following inputs as needed.

- Preserve applicable user instructions verbatim in `instructions`. Keep
  harness directions and publication authority with the coordinator.
  Summarize author intent separately in `intent`. Reuse saved inputs on
  resume. Keep the original instructions across pushes and refresh author
  intent for the new revision.
- Override path classification with the complete `tests` list and put mixed
  paths in `shared`. Issued assignments are fixed.

Only on `dispatch`, launch each returned native `dispatch` unchanged in parallel.
Use the task's `attempt` for ATTEMPT. For a requested Kimi reviewer run
`ori mr review tasks IID --run ATTEMPT --token TOKEN` alongside the native
tasks. It submits its own report. Track each slot separately, even within
one role.
If tasks return `note_due`, refresh the existing report with authorized
[`publish-ready`](references/publication.md) after launching the batch.
Reviewers use local Git and [ori journal --assignment FILE](../../doc/JOURNAL.md#review-assignments)
with a private assignment file. If access fails, report the error and keep
the review pending. Never copy peer reports into the assignment.
For drafts use the first unclaimed `show` response's `reviewer` arguments
unchanged for each fresh agent. If it returns `reviewer_error`, report the
configuration problem and stop the draft. Add a task name and message.
Include the guide, role, repository, pinned range, branches, title,
URL, paths, known causes, thread IDs and expected report. Keep user
instructions separate from author intent.

For each native result on a claim pipe the report to
`ori mr review record-pass IID ATTEMPT AGENT_ID --token TOKEN`.
Include `ids` with this attempt's private `C-` receipts ([] if none).
Add `coverage` for file roles only. Threads checkpoints each verdict
before proceeding to the next discussion. The CLI checks
the IDs, paths and [model evidence](references/publication.md#reviewer-models).
Keep findings in the journal. Never invent a report for an unfinished role.

## Independent triage

Run `ori mr review triage IID --token TOKEN --json` for new evidence, including
before partial publication. When triage is first on a repeat, use
`--input-stdin` to supply the same `instructions` and optional `intent` as for
`tasks` before dispatch. Only on `dispatch` launch `task.dispatch` unchanged
as a fresh agent. Keep reviewer identities, models, prior verdicts and your
recommendations private. On `wait` collect the existing assessor. Record success
with `ori mr review record-triage IID ATTEMPT AGENT_ID --token TOKEN`.
If interrupted, stop the assessor and use `interrupt` with its attempt.
Release when blocked. Saved decisions survive and remaining IDs can resume.

Use each confirmed cause and attribution to apply [publication policy](references/publication.md).
Keep insufficient evidence pending. Retry `triage` for pending evidence only
when further investigation is warranted. Skip this stage for thread-only follow-up.

## Interrupted reviews

Respect any restriction on further work. Never retrieve blocked output.
For drafts report the interruption and stop. For a claim collect permitted
outstanding results. Run `ori mr review interrupt IID ATTEMPT --token TOKEN`
once per issued reviewer that ended without a usable report. Exclude
launch failures, pending responses and coordinator failures. Follow `next_action`.
Keep accepted reports. The planner charges confirmed interruptions once per
file round and once per unfinished discussion. Budgets survive pushes and
replies. Each new round revisits open discussions in assigned order.
A resumed batch keeps saved votes. Collect outstanding reports even at the limit.

After an interruption or while other checks run, refresh claimed `show`.
Act on each current `reviewed_threads` decision with the usual reply and
resolution authority. Address partial fixes and new arguments with useful
evidence. Recheck disagreements and avoid repeating an existing explanation.
Do this even when the remaining roles require a later worker.

On `stop` with pending roles, publish only independently assessed, authorized
journal findings. Run `publish-ready` after the batch for a due partial report.
Leave other observations pending. Skip completion. On claim, version or
target change stop writes and outstanding reviewers immediately.
Release with `ori mr monitor release IID TOKEN`. Report the reason, revision,
saved evidence, uncertain writes, remaining work and any release failure.

For dispatcher jobs run `ori mr dispatcher finish ID --reason CODE --json`
in the scheduling directory with the [interruption code](../../doc/MR_DISPATCHER.md#interruption-codes).
For `next`, [continue the poll](../../doc/MR_MONITOR.md#scheduled-monitoring-chat)
without retrying this MR. For manual latest-version work claim the new ready
revision. For a superseded explicit pin return drafts.

## Publish and finish

Follow [publication](references/publication.md) to compare causes with the
latest discussions, settle every candidate and reconcile uncertain writes.
Publish verified findings after a completed batch even if later checks remain.
Leave unauthorized replies and
resolutions pending and report them. Never resolve on a missing verdict.

Refresh the claimed inventory. Handle `recheck_threads` and `pending_resolutions`.
For fixed or withdrawn findings with unanswered questions, explain them in
chat and pass `--keep-open THREAD`. Refresh after writes, then run
`ori mr review complete IID VERSION_ID --token TOKEN --threads-at THREADS_AT`.
When authorized to reply, append `--notify-unverified` on every completion,
including follow-ups. The CLI posts notices only after the file budget and
every open reviewer discussion's budget are exhausted. Keep limits and
manual retry instructions private. Leave unverified discussions open and
report gaps in chat.
On a recheck request update the listed verdicts and retry with fresh evidence.
Completion records the outcome and removes the report for full reviews
with open agent findings. Leave all report changes to the CLI.
On `INCOMPLETE` with `missing_agent_threads`, report the IDs and stop.
The claim is released and coverage saved. Leave retries to the dispatcher.

Return the revision, links in publication order, existing discussions for
duplicates, checks and limitations. Explain gaps for `completeness=partial`.
