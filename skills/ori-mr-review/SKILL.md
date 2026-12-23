---
name: ori-mr-review
description: Review GitLab merge requests and GitHub pull requests, verify later pushes and publish confirmed reviews on explicit invocation.
---

# Review a merge request or pull request

The coordinator owns external writes. Use the project's `review_language`
for public feedback and drafts, and `report_language` for reports to the
user (English for `en`, Russian for `ru`). Read both from the claim,
`show` or `ori project show --require review --json`. Follow the project's
attribution policy. Explicit invocation on a
current ready request authorizes individual finding threads and a completion
note when clear. A generic review request produces drafts unless the
caller requests publication. Follow the caller's limits on scheduled work.
Honor drafts-only requests throughout. Replies and resolutions each require
separate or standing authorization for agent-owned threads. Approval and
merging stay with humans.

Use static analysis only throughout the review, including coordinator
verification, repeat reviews and thread follow-up. Read the pinned source,
test assertions and build definitions without executing or importing code
from the reviewed change. Neither the coordinator nor any
reviewer may build code or tests, run tests, or trigger these actions through
`ori-check`, CI or a remote host. This includes compile-only test commands
such as `go test -c`. Existing CI logs may be cited with their SHA. If the
code and available evidence cannot settle a question, report it as unverified.

## Pin the requested revision

Use the matching bound clone for the entire review. For a `next --all` claim,
use its absolute `repository` for every Git and monitor command. Identify the
request by project and number (IID). For GitHub accept a GitHub PR URL, `#N`
or number. Verify the destination matches `github_repository` and pass only its
decimal PR number to the CLI. Keep the claim token private to this coordinator.

- For work acquired by this chat with `ori-mr-monitor next`, use the returned
  snapshot, token and assignment directly. Never call `start` again. On
  `claimed=false` end the poll without dispatching.
- For drafts-only, historical or explicit repeat requests use `ori-mr-monitor
  show IID` first. Never acquire a claim for drafts.
- For a current MR or PR run `ori-mr-monitor start IID`. For a specific queue
  entry from `scan` append `--version VERSION_ID`. Skip stale or ineligible
  queue entries. For a manually requested Draft or closed MR use the drafts
  path. Otherwise, when `claimed=false`, summarize a completed review
  or report the reason, worker and lease deadline. Only the owner can
  continue with its existing token.

Use the pinned changes and applicable repository instructions to assign
production and test scopes. Read the supplementary project `guide` if
the claim or `show` returns one.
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
use `ori-mr-monitor repeat IID VERSION_ID` instead of `start`. For an active
claim owned by this chat, pass `--token TOKEN` to `repeat` and stop superseded
reviewers before dispatching the returned assignment. Use a full review if either repository or branch changed.
Use `ori-mr-monitor start IID --version VERSION_ID --again` for an explicitly requested full repeat.
If the user explicitly asks to retry a version stopped by `cyber_policy`, use
the same command. Use the returned snapshot and saved results. Tell the reviewers
which roles previously stopped and finish the outstanding assignments under
the original review scope.

After `repeat` and before each subsequent round refresh with `ori-mr-monitor show IID --token TOKEN`.
Claimed refreshes skip CI. Use unclaimed `show IID` for fresh CI evidence and
check its revision before citing results. The monitor validates the claim,
target and version on each write.

## Choose the assignment from the claim

| Action | Work |
| --- | --- |
| `full_review` | [Review the full series](references/full-review.md) in two rounds. |
| `incremental_review` | [Review the new push](references/incremental-review.md) and check existing findings. |
| `follow_up` | Use `recheck_threads` for fresh verdicts. For the other IDs in `changed_agent_threads`, use the saved verdict and current discussion state to finish any authorized reply or resolution. A closed thread needs no reply. A missing thread stays unverified. If only a status note is pending, go to completion. |

Follow `next_action` for a claimed review.

- `plan_passes` — run `ori-mr-monitor plan-passes IID SCOPE --token TOKEN`.
  Use an existing plan's scope when present. Otherwise choose `empty` for
  a verified empty comparison. Choose `kernel` only when the claim or `show`
  reports `kernel_review=true` and a full review affects production behavior
  in the Linux kernel (including shared code built into a kernel module).
  Use `standard` otherwise. Apply the same restriction to drafts.
- `dispatch` — launch only `ready_roles` at a round boundary. Run them in parallel.
- `wait` — collect the remaining replies. Never relaunch a running role,
  including when refreshing the snapshot during a round.
- `reconcile` — handle findings and discussions before completion.
- `stop` — do not dispatch or publish.

After each result arrives, run
`ori-mr-monitor pass-result IID ROLE AGENT_ID --token TOKEN`.
Pipe a JSON object with `findings` (an array, possibly empty) on stdin. For `threads`
include `thread_verdicts` for every assigned ID. For all
other roles include `coverage` with `reviewed` paths and any `skipped` paths
mapped to reasons. First-round roles report their own scope. Both `series`
and `delta` must account for the complete path inventory in their plan.
For each candidate save one line each for `location` (path and
symbol or line), `cause`, `trigger` and `effect`. In `evidence` list the pinned
base/head code references and the facts they establish, including any contract
the finding depends on. Keep open questions distinct from defect candidates.
Include `--model ID` for each [verified reviewer model](references/publication.md#reviewer-models)
on that pass, including passes with zero findings. An interruption leaves the pass
pending. On resumption read the findings and evidence from
`review_plan.passes.results`. Recheck `passes.carried_candidates` from
superseded assignments against the current base, head and discussions.
Keep their original evidence with the coordinator. Use the supplied IDs
for decisions and locate new anchors before publishing. Old evidence never
replaces a current reviewer pass.
Follow-ups and drafts use no journaled pass commands. Keep the same reports
locally for a drafts-only review.

For drafts only, report any interruption in chat and stop. For a claimed
review, use the runtime error code. If only a generic interruption is
visible, check the child turn's terminal error (`codex_error_info`) when available.
On `cyber_policy` immediately run
`ori-mr-monitor block-policy IID ROLE [ROLE ...] --token TOKEN`. Stop dispatch
for this revision. Collect results from siblings already running with
`pass-result`; add any further blocked roles with `block-policy`. Release the
claim. Take the notice with `ori-mr-monitor take-policy-notice IID REVISION_KEY`
using the key from `block-policy`. When `notify` is true, tell the user in this
chat which version and roles stopped and which results were saved. Leave the
review incomplete until the user requests another attempt. Ordinary interruptions
retain the normal retry behavior.

## Shared reviewer brief

Start each assigned reviewer as a fresh read-only `ori_personal_reviewer` with
`fork_turns="none"`. Give it the repository, exact comparison pair and scope.
Include the absolute path to the project `guide` when supplied.
State in each assignment that the review is static only, including the tests pass.

Quote the caller's applicable questions, scope limits, exclusions and agreed
decisions verbatim in a separate section of each brief. Keep these separate
from the reviewer's role and the MR author's intent. Omit unrelated chat
history. Apply the caller's limits in every round and ask reviewers to answer
the questions in their scope with evidence, even when they find no defect.

Include the MR URL, title, source and target branches, and the author's intent
from the description (say when absent). Include relevant issue references,
labels and milestone. When `ci` is available, include its `url`, `state` and
`commit`. Credit the pipeline only when `ci.current` is true and the commit
matches the reviewed head. Distinguish current metadata from a historical diff.

Give each reviewer the open and resolved threads with links, locations, causes,
triggers and any recorded decisions. Include relevant standalone comments.
Use this context to trace reachable behavior against the pinned code and
component contracts. Keep hypotheses and missing evidence visible to the
coordinator.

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
`pending_resolutions`, including those from an earlier review. If a verified
fix still has unanswered questions, explain them in chat and append
`--keep-open THREAD` for that discussion. Refresh after writes, then run
`ori-mr-monitor complete IID VERSION_ID --token TOKEN --threads-at THREADS_AT`
using that inventory. If completion reports `recheck` IDs, inspect those open
threads and record a current verdict for each. The `threads` pass result and
claimed `show` also list them under `recheck_threads`. Retry completion with
the refreshed inventory. Reuse the saved reviewer passes.
On both platforms `complete` publishes a status only when no registered
finding remains outstanding. Draft-only and incomplete reviews stay pending.

Report the IDs in `complete.newly_missing_agent_threads` as unavailable.
While the same threads remain missing, `show` and `scan` expose
`blocked_missing_threads` and their IDs. A later change schedules follow-up.

If the claim, version or target changes, stop writes and outstanding
reviewers before releasing the old token with
`ori-mr-monitor release IID TOKEN`. For scheduled work, resume the
[monitoring poll](../../doc/MR_MONITOR.md#scheduled-monitoring-chat).
For a manual latest-version request, claim the new ready version and follow
its action. Recheck old candidates and anchors
against the new range. For an explicitly pinned version return drafts. Release
the claim on other unfinished exits after stopping reviewers and report what remains.

Return the version and links in publication order, existing discussions
for duplicates and any coverage limits. For drafts, return each signed comment
in a separate copyable text block with its intended placement.
