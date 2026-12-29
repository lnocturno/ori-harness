---
name: ori-mr-review
description: Review GitLab merge requests and GitHub pull requests, verify later pushes and publish confirmed reviews on explicit invocation.
---

# Review a merge request or pull request

Coordinate independent reviews of the pinned change. Preserve the user's
questions, decisions and scope through delegation, new pushes and retries.

The coordinator owns external writes. Use the project's `review_language`
for public feedback and drafts, and `report_language` for reports to the
user (English for `en`, Russian for `ru`). Read both from the claim,
`show` or `ori project config . --require review --json`. Follow the project's
attribution policy. Explicit invocation on a
current ready request authorizes individual finding threads and a completion
note when clear. A generic review request produces drafts unless the
caller requests publication. Follow the caller's limits on scheduled work.
Honor drafts-only requests throughout. Replies and resolutions each require
separate or standing authorization for agent-owned threads. Leave code
unchanged. Only humans approve, merge or close the MR or PR.

Use static analysis only throughout the review, including coordinator
verification, repeat reviews and thread follow-up. Read the pinned source,
test assertions and build definitions without executing or importing code
from the reviewed change. Neither the coordinator nor any
reviewer may build code or tests, run tests, or trigger these actions through
`ori check`, CI or a remote host. This includes compile-only test commands
such as `go test -c`. Existing CI logs may be cited with their SHA. If the
code and available evidence cannot settle a question, report it as unverified.

## Pin the requested revision

Use the matching bound clone for the entire review. For a `next --all` or
`ori mr dispatcher start` claim,
run Git, `ori mr review` and `ori mr monitor` in the returned `repository`. From another
directory, pass `--repository PATH` after the monitor action. Identify the
request by project and number (IID). For GitHub accept a GitHub PR URL, `#N`
or number. Verify the destination matches `github_repository` and pass only its
decimal PR number to the CLI. Keep the claim token private to this coordinator.

- For work acquired by this chat with `ori mr monitor next` or
  `ori mr dispatcher start`, use the returned
  snapshot, token and assignment directly. Never call `start` again. On
  `claimed=false` end the poll without dispatching.
- For drafts-only, historical or explicit repeat requests use
  `ori mr review show IID` first. Never acquire a claim for drafts.
- For a current MR or PR run `ori mr review start IID`. For a specific queue
  entry from `scan` append `--version VERSION_ID`. Skip stale or ineligible
  queue entries. For a manually requested Draft or closed MR use the drafts
  path. Otherwise, when `claimed=false`, summarize a completed review
  or report the reason, worker and lease deadline. Only the owner can
  continue with its existing token.

Read `guide` and any `coordinator_guide` returned by the claim or `show`.
Keep the latter with the coordinator, including for drafts. Assign coverage
using the pinned changes, project guidance and repository instructions.
Read both repositories and branches from `version`. Pin `version.base` and
`version.head`. Pass `version.id` unchanged as `VERSION_ID`. For an open
request, `target_tip` reports the observed target branch commit. Use
`diff.id` for patch placement. For a historical draft, require evidence of
both original endpoints.
Fetch missing objects from the project or fork with `git fetch --no-write-fetch-head`.
Use the pinned SHAs without switching the shared checkout. Stop if the
requested range cannot be pinned.

**Drafts only.** Use this path for historical versions, draft or closed requests,
and any explicit drafts-only request. Give each reviewer the shared brief
below and run the [full review](references/full-review.md) on the pinned pair.
Refresh discussions before each round with `show IID` without a token.
This can update local thread observations and recover publication receipts.
Current metadata may describe a later version. Return signed drafts using
the [shared finding format](references/publication.md) and stop here.
Skip claims, journaled review actions, external
writes and completion.

**Explicit repeats of current, eligible MRs.** If the caller explicitly requests a repeat from the last reviewed version,
use `ori mr review repeat IID VERSION_ID` instead of `start`. For an active
claim owned by this chat, pass `--token TOKEN` to `repeat` and stop superseded
reviewers before dispatching the returned assignment. Use a full review if either repository or branch changed.
Use `ori mr review start IID --version VERSION_ID --again` for an explicitly requested full repeat.
To continue an unfinished review, use ordinary `start` or the next poll's claim.

After `repeat` refresh with `ori mr review show IID --token TOKEN`.
Claimed refreshes skip CI. Use unclaimed `show IID` for fresh CI evidence and
check its revision before citing results. The monitor validates the claim,
target and version on each write.

## Choose the assignment from the claim

| Action | Work |
| --- | --- |
| `full_review` | [Review the full series](references/full-review.md) in two rounds. |
| `incremental_review` | [Review the new push](references/incremental-review.md) and check existing findings. |
| `follow_up` | Use `recheck_threads` for fresh verdicts. For the other IDs in `changed_agent_threads`, use the saved verdict and current discussion state to finish any authorized reply or resolution. A closed thread needs no reply. A missing thread stays unverified. If only a status note is pending, go to completion. |

Follow the current claim's `next_action`. When `prior_reason` is `unfinished`,
resume from the saved results even if the SHA is unchanged. An earlier
interruption alone is no reason to release the claim. If a restriction or
other blocker prevents progress now, follow [Interrupted reviews](#interrupted-reviews).

- `plan_passes` — run `ori mr review plan-passes IID SCOPE --token TOKEN`.
  Use an existing plan's scope when present. Otherwise choose `empty` for
  a verified empty comparison. Choose `kernel` only when the claim or `show`
  reports `kernel_review=true` and a full review affects production behavior
  in the Linux kernel (including shared code built into a kernel module).
  Use `standard` otherwise. Apply the same restriction to drafts.
- `dispatch` — prepare the [shared brief](#shared-reviewer-brief) at a round boundary.
  Run only the returned roles in parallel.
- `wait` — collect the remaining replies. Never relaunch a running role,
  including when refreshing the snapshot during a round.
- `reconcile` — handle findings and discussions before completion.
- `stop` — do not dispatch or publish.

After each result arrives, run
`ori mr review record-pass IID ROLE AGENT_ID --token TOKEN`.
Pipe a JSON object with `findings` (an array, possibly empty) on stdin. For `threads`
include `thread_verdicts` for every assigned ID. For all
other roles include `coverage` with `reviewed` paths and any `skipped` paths
mapped to reasons. Report exactly the assigned paths. Both `series`
and `delta` must account for the complete path inventory in their plan.
For each candidate save one line each for `location` (path and
symbol or line), `cause`, `trigger` and `effect`. In `evidence` list the pinned
base/head code references and the facts they establish, including any contract
the finding depends on. Keep open questions distinct from defect candidates.
The CLI records [verified reviewer models](references/publication.md#reviewer-models)
even on passes with zero findings. An interruption leaves the pass
pending. On resumption read the findings and evidence from
`review_plan.passes.results`. Recheck `passes.carried_candidates` from
superseded assignments against the current base, head and discussions.
Keep their original evidence with the coordinator. Use the supplied IDs
for decisions and locate new anchors before publishing. Old evidence never
replaces a current reviewer pass.
Follow-ups and drafts use no journaled pass commands. Keep the same reports
locally for a drafts-only review.

## Interrupted reviews

For drafts only, report the interruption in chat and stop. If the claim,
version or target changes, stop all writes immediately. Otherwise stop
dispatch and publication and collect reports from reviewers already running.
Save them with `record-pass`. Leave any pass without a valid report pending.

The only dispatch exception is a pending `series` after exactly one of
`code` or `kernel` was interrupted in this claim. Require saved reports
from `tests` and the other production reviewer. Once the first round has ended, run
[tasks](#shared-reviewer-brief) with `--input-stdin` and
`{"interrupted":"kernel"}` or `{"interrupted":"code"}` for the stopped role.
Run the returned `series` task and save its report if complete.
An outstanding reply alone does not establish an interruption.

Stop outstanding reviewers and run `ori mr monitor release IID TOKEN`.
Report the revision, reason, saved results and remaining work, including any
failure to save or release. Leave uncertain writes for reconciliation.

For a dispatcher claim, run `ori mr dispatcher finish ID --reason CODE --json`
in the scheduling directory with the assignment ID and
[interruption code](../../doc/MR_DISPATCHER.md#interruption-codes), then stop.
For a `next` assignment, [continue the poll](../../doc/MR_MONITOR.md#scheduled-monitoring-chat)
even when a command for this request failed. Skip this MR for the rest of the poll.
For a manual latest-version request superseded by a push or retarget, claim
the new ready version and follow its action. Recheck old candidates and
anchors against the new range. For an explicitly pinned version return drafts.

## Shared reviewer brief

For a claimed round run `ori mr review tasks IID --token TOKEN --json` once
before dispatch. This refreshes discussions. Check the proposed `assigned_paths`
from `plan-passes` first. Use `--input-stdin` with a JSON object when needed.

- Pass the applicable original review request, questions, limits, exclusions
  and decisions verbatim in `instructions`. Keep coordinator permissions and
  harness directions out of this field. Separately summarize the author's
  intent and relevant change description in `intent` when known. On resume,
  keep the saved inputs unless the caller or evidence updates them. For a
  new revision, supply the still applicable instructions and current intent.
- Override the suggested test and supporting paths with a complete `tests`
  list. Put mixed paths in `shared` for both scopes. The remaining paths go
  to production reviewers. Assignments are fixed once issued.
- On `next_action=summarize`, inspect only `changed`. Rerun with
  `{"summaries":{"THREAD":{"at":"STAMP","summary":"..."}}}` on stdin.
  Preserve location, cause, trigger, effect and decisions, including standalone
  comments, resolved and outdated threads. Describe unrelated notes briefly.
  Refresh stale summaries. Inputs are retained for the next round.

Launch each returned `dispatch` unchanged with a fresh read-only
`ori_personal_reviewer` and `fork_turns="none"`. Keep the task files private.
Let the reviewer decide what to investigate. Do not copy the claim token,
peer reports or full history into prompts. Provide specific evidence on
request. Credit CI only for a current matching head with URL and state.

For drafts, brief fresh `ori_personal_reviewer` agents directly with the
same roles and depth. Include the project `guide` text, role, repository,
pinned comparison, title, URL, branches, assigned paths, short known causes
with thread IDs and expected report. Quote the applicable user instructions
separately from the author's intent.

Use known causes to avoid repeats. Verify the change behind a recurrence,
new path or worse impact. Before posting, compare every candidate with the
[latest discussions](references/publication.md#reconcile-a-cause-with-the-discussion-history).

## Publish and finish

Follow the [shared publication procedure](references/publication.md).
After the required passes, publish each confirmed cause as a separate
thread with a localized header. Never post an introductory comment or
a summary alongside findings. A follow-up only reconciles existing threads
and completes the review.

Reconcile any pending publications before completion. If a needed reply
or resolution is outside the caller's authorization, leave it pending
and report it. Never assume that review publication grants either action.

Refresh the claimed inventory. Handle authorized resolutions listed in
`pending_resolutions`, including those from an earlier review. If a fixed or
withdrawn finding still has unanswered questions, explain them in chat and append
`--keep-open THREAD` for that discussion. Refresh after writes, then run
`ori mr review complete IID VERSION_ID --token TOKEN --threads-at THREADS_AT`
using that inventory. If completion reports `recheck` IDs, inspect those open
threads and record a current verdict for each. The `threads` pass result and
claimed `show` also list them under `recheck_threads`. Retry completion with
the refreshed inventory. Reuse the saved reviewer passes.
For dispatcher jobs, `complete` also records the outcome.
On both platforms `complete` publishes a status only when no registered
finding remains outstanding. Draft-only and incomplete reviews stay pending.

If `complete` returns `INCOMPLETE` with `missing_agent_threads`, report the
unavailable IDs and stop. Coverage is saved and the claim is released.
The dispatcher rechecks the discussions. Never treat absence as resolution
or repeat the code passes for a missing thread.

Return the version and links in publication order, existing discussions
for duplicates and any coverage limits. For drafts, return each signed comment
in a separate copyable text block with its intended placement.
