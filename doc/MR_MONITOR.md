# Monitor GitLab merge requests and GitHub pull requests

For one [private review](AGENT_WORKFLOW.md#review-a-change), open a chat
in a bound clone and ask `$ori-mr-review #123 drafts only` on GitHub or
`$ori-mr-review !123 drafts only` on GitLab. An explicit skill invocation
on a ready request without that restriction can publish findings.

The monitor tracks assignments and discussion history across chats.
Both platforms use the same local journal. Use `ori mr monitor` for queue
actions (`next`, `release` and `scan`) and `ori mr review` for
individual reviews. Use `ori mr fix` for author responses and
`ori mr publish` for branch publication. `IID` means the decimal request number in the
selected project.

| Task | Command or guide | Effect |
| --- | --- | --- |
| View your open work | [`ori mr status`](#view-personal-status) | See your open requests, feedback and autofixes. |
| Find author work | [`ori mr fix stacks`](AGENT_WORKFLOW.md#fix-stacks-autonomously) | Refresh the inventory and group author work without taking review claims. |
| Inspect one request | `ori mr review show 123` | Read the remote state and reconcile local observations. |
| Inspect monitored projects | `ori mr review status` | See queue status without taking work. |
| Compare reviewer contributions | `ori mr review stats` | Count attempts, interruptions and findings from local history. |
| Establish a baseline | [`scan`](#queue-selection) | Record what was already open. |
| Take one assignment | [`next`](#take-the-next-available-mr) | Acquire a claim if work is available. |
| Coordinate regular polling | [Scheduled monitoring chat](#scheduled-monitoring-chat) | Set the schedule, scope and permitted actions. |

Run in a [bound clone](INSTALLATION.md#project-binding) or use the
[registry](CONFIGURATION.md#local-project-registry) for multi-project
commands. Configure [GitHub](INSTALLATION.md#connect-github) or
[GitLab](INSTALLATION.md#connect-gitlab) access on the workstation. The
monitor checks the binding and `review` capability before contacting
the forge.

Put options after the action. For one bound clone, select a worktree with
`--repo PATH` or its registered primary checkout with `--project NAME`.
Use `--all` with `next` for registered queues. Each queue uses its
[project journal](#project-journal). To isolate a test installation, set
`XDG_STATE_HOME` and `XDG_CACHE_HOME` before registering its projects.

`status` displays a table and `format-finding` prints the draft. Other
actions display structured review data. Add `--json` for compact JSON,
including [failure diagnostics](AGENT_WORKFLOW.md#local-workflow-commands).
A partial inventory returns `INCOMPLETE` with the available rows and errors.
If `next` acquires a claim, it returns `PASS` even if an earlier queue
failed. Use the claim and report any errors. An incomplete walk without
a claim returns `INCOMPLETE` and `reason=incomplete_scan`.

## View personal status

Run from any directory with [registered projects](CONFIGURATION.md#local-project-registry).

```sh
ori mr status
ori mr status --project sample 123
ori mr status --project sample --json
ori mr status --refresh
ori mr sync --project sample
```

The table keeps projects in [registry order](CONFIGURATION.md#local-project-registry)
as review states change. Projects listed in `config.toml` appear in the
order of their sections, followed by other registered projects by name.
Only requests by the authenticated author appear, including drafts.
The footer counts open requests, drafts and successful agent reviews,
then lists projects with no matching requests. Failed queries appear separately.

Request details and the review queue show Age from creation on the forge,
including time as a draft. JSON exposes the creation time as `created_at`
in Unix seconds. The personal table leaves that space for the title.

Click the request number to open GitHub or GitLab. Click a CI symbol to
open the corresponding checks or pipeline. When the Chat column
shows `↗`, click anywhere in that cell to open the development chat.
A dash (`—`) means there is no available link.

CI and Rebase follow the widest visible title. Long titles end in an
ellipsis to keep the review columns visible.
On terminals at least 120 columns wide, Chat adds the current display
name when there is room for at least 30 columns of Title and 12 of Chat.
Long names end in an ellipsis. Narrow terminals and requests with an
unavailable name keep the clickable arrow. Narrow tables may omit Chat and
Autofix when both are empty. If fewer than eight cells remain for a
title, the review fields move below it.

The first confirmed [publication](AGENT_WORKFLOW.md#open-a-merge-request-or-pull-request)
from a supported chat records its provider and thread ID locally. Later
publications, reviews and executor choices leave the link in place.
Redirected output and JSON omit names. JSON includes the local `chat_url`
or `null`. The URL contains a private thread ID and stays off the forge.

Codex is the current chat provider. It identifies the publishing chat
through `CODEX_THREAD_ID` and reads display names from the local Codex
database only for saved IDs in visible rows. Opening a chat in ChatGPT
Desktop requires a terminal that supports
[`codex://` links](https://learn.chatgpt.com/docs/app/commands#deep-links).

Within a project, **Action** puts requests that need your attention first.
The detail view shows the same decision. JSON exposes it as `action` in
lowercase, or `null` when you have nothing to do. Drafts appear last
with a single marker in the title.

| Action | What to do |
|---|---|
| Reply | Respond to an open discussion outside the automated review. |
| Inspect | Check a prepared fix, incomplete coverage, unavailable evidence or a problem left after Autofix. |
| Fix | Address an outstanding finding or failed check. |
| Rebase | Update the branch against its direct target. |
| Review | Review manually when the project excludes this request from automatic review. |
| Merge | Check final eligibility on the forge. |
| — | No manual action is due. The other columns show work in progress and dependencies. |

Status reads the [dispatcher plan](MR_DISPATCHER.md#queue-and-recovery)
without reserving a worker. Autofix can show `Pending` before the next
poll. A new eligible discussion on the same commit puts a fix back in
the plan. The earlier `No changes` remains in the attempt history.
A changed revision waits for review first unless its stack needs a rebase
or has failing checks. An active review keeps its slot until it finishes.
If a confirmed push supersedes the cached HEAD, both views wait for Sync.
JSON keeps the observed `version` and identifies the newer `published_head`.
Until refresh, the old checks, thread counts and approval are unavailable
and cannot prompt a manual action. Once the new HEAD appears, both views
can show the next review before the next dispatcher poll. This requires
confirmed results for the whole
Autofix stack and evidence that the worker and its children have stopped.
Only the dispatcher releases the reservation.

Merge advice requires a complete review, human approval, no open agent or human
threads, an up-to-date branch, passing reported checks and no outstanding
autofix work. The forge may enforce additional rules.

A child targets its parent's source repository and branch. Only a unique
visible match nests. Each stack stays with its root, even if a child would
otherwise sort earlier. JSON preserves the same ordering, empty projects
and native forge references.

- **CI** shows the head result. A second result prefixed with `M` belongs
  to a proposed merge of the observed target and head. For example,
  `✓ M✗` means the head passed and the proposed merge failed. The other
  symbols are `◷` pending, `↻` running, `⊘` cancelled or skipped, `—` no
  reported checks and `?` unknown or for a different revision.
- **Rebase** shows `↑ Yes` when the merge base differs from the tip of
  this request's target branch, even for a clean merge. A branch that
  includes its target can still inherit a rebase from an ancestor.
  `↑ #77` or `↑ !77` identifies the nearest ancestor with a direct gap.
  Update that ancestor first. A dash means the branch is current and
  `?` means the comparison is unavailable.
- **Review** shows the same state as `ori mr review status`. A yellow
  `● 2` means two unresolved agent threads, including any from prior
  revisions. Complete coverage can still leave findings for the author.
  A dash means no review activity applies to the request.
  JSON separates coverage in `review.state` from the finished outcome
  in `review.outcome` (clean, findings or partial). Both `review` and
  `autofix` use `null` for absent states, steps and dependencies.
- **Approval** shows another participant's approval (✓), no approval yet
  (◷), unknown approval (?) or a draft (—). The yellow count shows other
  open discussions independently, even on a draft. Each discussion counts
  once by its root. Only a root from your authenticated account with a
  journal receipt or agent signature counts as an agent finding. A reply
  leaves the category unchanged. A signature alone grants no permission
  to edit or resolve a thread.
- **Autofix** links to the worker without changing the state symbol.
  `✓ Published` confirms a push. `! Prepared` identifies unpublished work.
  An interruption with no automatic continuation shows `✗ Error`. A dash
  means no current work. Details retain the reason for a no-change result.
  JSON keeps `autofix.chat_url` separate from the development `chat_url`.
- Both columns show `◷ Pending` before launch, including retries, and
  `↻ Running` from launch through completion. Dependency waits show the
  prerequisite directly, for example `… Review`, `… Autofix`, `… Sync`
  or a parent such as `… #482` or `… !482`. Right-aligned timers show
  time pending, running, waiting or since publication. A child waits from
  stack reservation until its parent finishes. Once the same worker
  publishes the parent, the child's running clock starts at publication.
  A change to the child's merge base alone keeps that worker and its link
  visible. A blank timer means the start is unknown.
  **Autofix retries** groups pending attempts by interruption reason.
- Use `ori mr status --project sample 123` to see the branch, checks,
  both chat links and per-member attempt history, including reasons
  and prepared or published commits. The detail also counts distinct
  reviewed revisions. Rechecking replies does not increase that count.

## Refresh remote observations

`ori mr status` and `ori mr review status` share a local inventory. The first
read of a project fetches the requested scope. Later reads use the last
observation, even offline, and read current assignments and receipts directly
from the journal. Neither view changes the journal. The table
shows the oldest sync age. JSON includes `account`, `updated_at` (Unix time),
`age_seconds` and `stale` per project. A stale result describes the last
observation. It cannot confirm that a request is still open or unchanged.

Use `ori mr sync` to refresh registered projects. It reports observed counts
and errors across the full monitored scope, including other
authors. Add `--refresh` to either view to update and display its own rows.
After switching accounts, refresh before relying on the table.
A failed project refresh keeps its previous rows and timestamp when available
and marks them stale. A failed detail read marks that request unknown.
The monitor also refreshes monitored projects as it visits them. A project
becomes stale after 60 seconds.

Both views accept `--watch`. Every five seconds they reread the local
inventory and journals. Use `--refresh --watch` to fetch once before watching.
Without that initial fetch an absent or insufficient cache is reported as
incomplete. With `--json` each update occupies one line. Stop with Ctrl+C.

For GitHub and GitLab, the harness retries a REST read or a GraphQL query once
after a one-second delay on timeouts, temporary connection failures and
HTTP 408, 429, 500, 502, 503 or 504. A paginated read restarts from the
first page. The client never replays REST writes or GraphQL mutations.

If a read still fails, the inventory records the endpoint and the HTTP
status, a recognized connection error or the CLI exit code. Raw command
output stays out of the cached diagnostic. Use
`ori mr status --project sample --refresh` to replace a cached error
after the service recovers.

Each refresh reads the project and account with the first page of open
requests. GitHub supplies the advertised base and the current target in
the same query. GitLab supplies the diff coordinates and approvers, and
the adapter checks the latest diff version separately. Both adapters read
discussions again even when the head has not moved. Within a project and
account the inventory can reuse a known merge base for an identical pair
of commits. Claims and writes still validate the live request independently.

The list query includes the GitHub commit check rollup or the GitLab head
pipeline. A GitLab merged result needs a separate commit read to verify
its parents. GitHub supplies the proposed merge parents in the same page.
Use `ori mr status --refresh` to update the summaries after a rerun or
an installation update. Use `ori mr review show IID` for live review evidence.

Each project keeps its disposable inventory under
`$XDG_CACHE_HOME/ori/cache/projects/PROJECT/inventory.sqlite3`. Each binding
has its own entry. The cache stores request metadata, revision
coordinates, CI summaries, thread fingerprints and completion markers.
Job logs, discussion text, patches, tokens and reviewer reports stay out of it.
Removing that directory while no command is running forces a new fetch.
Keep the journal itself.

An unavailable project, snapshot or approval produces an incomplete result with exit code 2
and preserves the other rows. JSON includes links, authors, branch and revision
coordinates, parent numbers, separate `review` and `approval` objects, and errors
per project. Unknown approvals appear as `null`. Personal status includes
`target_tip` and `rebase.state` (`current`, `direct`, `inherited` or `unknown`).
Only `inherited` includes `rebase.ancestor`, the numeric request ID.
The `ci` and `synthetic_ci` summaries are separate. Check `ci.current` before using a head result.
Only a verified pair of parents can have a known `synthetic_ci.state`.

## Project context

Claims and `show` expose `review_language` for public feedback and drafts
and `report_language` for chat reports. The project entries in
`ori mr review status --json` also expose both settings. See
[language and attribution policy](PROJECTS.md#choose-the-language-for-each-audience).
Every review adapter supplies a [project guide](PROJECTS.md#5-review-changes).
Claims and `show` return its absolute path in `guide` and any separate
coordination procedures in `coordinator_guide`. The coordinator reads both
for claimed reviews and drafts. Each private assignment starts with the
current `guide` text. Coordinator procedures stay out of assignments.
Guide paths and text stay out of the journal.

The coordinator [chooses reviewers](../skills/ori-mr-review/SKILL.md#choose-the-assignment-from-the-claim)
using `kernel_review` and the pinned changes. With `kernel_review=false`,
the monitor rejects `plan-passes IID kernel` and refuses to resume a
saved kernel plan. `format-finding` uses the local binding offline.
The offline helpers `file-coverage` and `series-brief` require no binding.

## Inspect the queue

Run from any directory to see open non-draft requests by all authors
in monitored projects, including manual claims. Rows link to the request.
The table and JSON omit worker labels, private chat identifiers and links.

```sh
ori mr review status
ori mr review status --watch
ori mr review status --project sample 123
ori mr review status --project library --refresh --json
```

Projects appear in registry order. Within each project the table groups
requests by author, alphabetically ignoring case. Each author's oldest
requests appear first, with request number breaking ties. Requests without
a known creation time follow that author's dated requests. JSON uses
the same order. Status transitions leave rows in place during `--watch`.

The last dispatch timestamp and result describe the whole round. The
summary counts each visible request once and omits empty categories.
The dispatch result describes scheduling. Individual attempts may still
fail. **Worker slots** counts Review and Autofix reservations against
the [shared limit](MR_DISPATCHER.md) across all projects, even with
`--project`. A reservation counts until the dispatcher releases it.
Manual reviews use no slots. JSON exposes `active_workers` and
`limits.total`. **Open findings** totals outstanding agent threads across
visible requests.

- **Status** reports review activity independently of open findings.
  `◷ Pending` awaits launch, including retries. `↻ Running` includes startup.
  A wait names the dependency, as in `… Autofix`, `… Release`, `… Diff`,
  `… Discussion` or `… Sync`. `✓ Complete` confirms full coverage of
  the assigned checks. `! Partial` is a finished review with gaps.
  `✗ Error` indicates unavailable data or a missing revision source.
  A dash means no applicable review.
- Both views time waits for Review, Autofix and missing discussions from
  the first dispatcher round that recorded the block. Diff starts with
  the first observation of an unavailable diff for the target. Release
  starts when a newer revision is observed while an older claim is held.
  Sync starts at a confirmed push or a recorded review awaiting refresh.
  The timer stays blank until a start is known. JSON exposes the dependency
  in `waiting_for` and the start time in `since`.
- The timer at the right edge of Status continues across steps of a run.
  Pending uses the interruption time, queue entry or first observation
  of the revision or discussion. Complete and Partial show time since
  completion.
- **Open** beside Status counts outstanding agent threads. Zero is green,
  positive counts are yellow and a dash indicates unavailable data.
  **Threads** reports the discussion check. A successful check can leave
  findings open.
- **Code**, **Tests**, **Kernel**, **Series** and **Threads** show
  a green ✓ for a complete report, an orange ! for gaps, a blue ↻ for a
  confirmed live reviewer, · for a pending report and — for an unassigned
  role. The counter shows interruptions in this plan. Yellow `✗2/6`
  leaves four attempts. Orange `✗5/6` leaves one. Red `✗6/6` has exhausted
  the limit and red `✗1` indicates an early waiver after one interruption.
  Series uses its remaining allocation. Threads displays only the count
  while retrying at or beyond its soft limit, for example `✗4`.
  A resumed reviewer shows `↻2/6` and a successful one shows `✓2`.
  Narrow tables pack just the symbols in the order shown below the table.
  Request details retain the counters. Below 100 columns the table omits
  author and age. Both JSON views expose `review.state`, `review.step`,
  `review.waiting_for`, `review.interruptions` and the `running` and `waived` flags on each role.
  Only a terminal event from the assigned reviewer can mark that role
  interrupted. An accepted report takes precedence. A muted ✓ marks a completed pass
  from the last full review. These marks persist across successive pushes
  until the next full review. Request details list previous roles separately
  and JSON exposes them in `review.previous_roles`. A check mark says nothing
  about whether the pass found problems.
- **Age** measures time since request creation. A dash means the creation
  time is unavailable.
- **Retries** groups pending reviews by interruption reason below the
  table. A new launch clears the previous reason. Request details show
  the interruption counts for individual roles. History retains the worker's
  optional explanation.
- Request details show **Step** for current or upcoming work. Start covers
  launch, Full the first file checks, Series the series pass and Threads
  the remaining discussion checks. Follow up handles changed discussions
  or a missing report. Reconcile brings the results together.
- Details count distinct **Reviewed revisions** (`rounds`) in the local
  review journal, including manual and partial reviews. Checking replies
  again on the same revision leaves that count unchanged. **Recorded
  review attempts** (`review.attempts`) and **Interrupted attempts**
  (`review.failed`) cover the available dispatcher history for the account
  and project, which can span a different period. A failed launch counts
  once, as does a single attempt with several stopped reviewers.
- Supply a project and positive request number for the full HEAD and base,
  live claim duration, role times and dispatch history across revisions. Role elapsed
  time runs from assignment issue to result recording. An attempt runs
  from start (reservation if it never started) to its recorded outcome.
  Between dispatcher rounds the status view can read terminal events of
  bound workers and their reviewers locally. For interruptions it uses
  the last terminal time in the worker tree or the worker report time
  while awaiting that evidence. Dispatcher reconciliation has its own timestamp.
  JSON timestamps are Unix seconds.

Neither view claims work, renews leases or establishes a baseline.
Use an optional `--worker NAME` with `next`, `start` or `repeat` to identify
the owner in the journal. Only the private token grants ownership.

Run `ori mr monitor scan` for JSON covering every opened
non-draft request in the selected project. Each entry contains its URL,
author, title, description, review decision and discussion history. It can
also include labels and a milestone. The shared [review contract](../ori/mr/model.py)
defines the snapshot returned by each adapter.

- `version` identifies the reviewed code by both repositories and branches,
  the merge base (`base`) and the source commit (`head`). Use `version.id`
  unchanged for `VERSION_ID`. A target advance that leaves the merge base
  unchanged preserves the review.
- `target_tip` is the observed target branch commit in the bound repository
  for an open request. The monitor waits with `version=null` if the source
  is missing or the advertised diff disagrees with that branch's merge base.
  It rechecks the request after collecting discussions.
- `diff` holds the patch coordinates. Use `diff.id` for `DIFF_ID`.
  GitLab supplies a numbered diff, its original target commit in `diff.start`
  and a monotonic `order` for rejecting older observations. A refreshed
  diff can change these values without changing the code revision.
- `ci` gives the reported commit, state and URL when available. Only
  `current=true` ties it to the pinned head. The monitor verifies the
  ordered parents of a proposed merge against `target_tip` and `version.head`
  before reporting its results in `synthetic_ci`. Missing or unexpected
  parents leave that evidence unknown.

Discussions include their forge IDs, open or resolved
status, standalone comments, replies and diff positions. GitLab projects
use the origin host's authenticated `glab api` session. See [GitLab CLI setup](INSTALLATION.md#connect-gitlab).

For a smaller inventory or the full history of one MR, use

```sh
ori mr monitor scan --summary
ori mr review show 123
```

## Take the next available MR

```sh
ori mr monitor next --worker review-1 --include-own --review-existing
```

This command reserves work. Use `status` for inspection. Each call walks
open MRs in creation order, skipping drafts, busy MRs (including those
locked during another remote request) and versions without pending work.
After the initial baseline, it stops at the first successful claim. Each
worker reads and reserves one MR under its own MR lock.

A poll reuses a complete list for the same authenticated project and account
for up to 60 seconds. A new push or discussion may first appear on the next
refresh. If another worker is refreshing a project, the poll can continue
with the next project. The list only selects candidates. Before claiming one,
the worker checks its live revision and eligibility under the request lock
and loads the review context. Author replies, reviewer actions and publication
also use live reads. Use `review show` for a live inspection of a specific MR.
For a single clone, repeat `--skip-iid IID` to omit released, unfinished MRs.
The filter is local to this invocation and never changes the journal.

- On `claimed=true`, use the returned context exactly like a successful
  `start`, including `review_plan`, `next_action`, discussions and token.
  `prior_reason` describes the queue before the claim. `claim_expires_at` is
  the new lease deadline. Calling `start` again would find the MR already taken.
- On `claimed=false`, end the poll. `no_work` means nothing was available
  on this walk. `incomplete_scan` means some MRs could not be read.
- Inspect `errors` even on a successful claim. Other MRs may have failed.

### Registered queues

`next --all` walks monitored projects in registry order until it claims one
MR or runs out of work. Each `[projects.NAME]` entry selects `review`
(`"off"`, `"others"` or `"all"`) and `review_existing` (default `false`).
Explicit CLI flags can include your own requests and the backlog for
all participating projects on that walk.
The usual per-project queue rules, journal and MR locks apply.

A claim includes the local `project_name`, remote path in `project`, absolute
`repository` and a `cursor`. Continue the same poll with the last cursor.
It rotates to the next project, remembers exhausted queues and skips prior
assignments only within their own project. For example, taking `sample!56`
leaves `library!56` eligible. The cursor is local to the poll and carries no
claim credentials. Start each manual or scheduled poll without it.

An unavailable project appears in `errors` and other queues remain eligible.
Errors name their own projects, which can differ from the claim.
Use `--repo`, `--project` and `--skip-iid` only in single-clone mode.

## Queue selection

The first successful `scan` or `next` saves the currently ready MRs as a baseline. To
keep that baseline complete, an initial inventory error fails the scan. On
later polls, process the returned MRs and report individual failures from
`errors`; their checkpoints stay pending for a subsequent poll. To
review that backlog too, add `--review-existing` to either command. A new eligible MR,
including one promoted from draft, requests `full_review`. After a completed
review, a new version requests `incremental_review` when both repositories
and branches match, including after a rebase. The winning claim returns
`previous_version`, the last reviewed revision even if several pushes
arrived. A change to either repository or branch requires a full review.
The first review after a baseline also covers the full range.

On a reviewed diff, a reply, edit, resolution or reopening in a registered
agent thread sets `review_needed` with `action: follow_up`. The chat checks
the changed discussions without repeating the code review. If the monitor
observes a closure and then a reopening, the reopened thread gets a new
`seen_at` even when its text is unchanged. System notes alone do not schedule work.
A missing required report or an interrupted final publication requests a
follow-up without repeating code passes. The checkpoint records intentional
omission only after cleanup succeeds. Closing the last agent thread can
then trigger a clean report.
Human-owned threads do not schedule work. By default, the user's
own MRs are visible with reason `own_mr`. To queue them alongside colleagues'
MRs, set `review = "all"` in the registry or pass `--include-own`. Enable
`review_existing` or pass `--review-existing` to include the backlog.
A manual `$ori-mr-review !123` works for either author. While the forge
is preparing a diff, `diff_pending` preserves previous
thread observations and verdicts. The next consistent snapshot picks up
replies and other changes made during that interval.

If the forge omits a registered thread, `complete` returns `INCOMPLETE`
with `missing_agent_threads` and releases the claim. It saves the code
passes and leaves the finding outstanding. Each dispatcher round retries
the discussion read. A returning thread triggers follow-up on the same
revision. A new push still schedules review of the new revision.

## Claim and resume a review

Use `ori mr review start IID` for a manual review and `start IID --version VERSION_ID`
for a queued entry. This returns the current snapshot, eligibility, claim and
saved review context together. Use `show` for inspection without a claim.
For an explicit full repeat, use `start IID --version VERSION_ID --again`.
When `claimed` is false, stop. Otherwise follow `next_action`. Select the scope
on `plan_passes`, launch only `ready_roles` on `dispatch` and handle findings
and threads on `reconcile`. `pending_roles` includes later rounds.
A partial round returns `wait` on receipt. Dispatch from the claimed snapshot
at a round boundary and never duplicate an in-flight reviewer. A `stop`
response does not authorize dispatch. Refresh with a claimed `show` before
the next round and before completion.

One chat owns an MR per project and account at a time. A push or retarget
immediately invalidates writes for the old revision. The MR stays busy until
the owner stops its reviewers and releases the claim or the lease expires.
A finished review does not delay a different revision.
On a manual request, the owning chat can report its current
stage. Other chats can read `in_progress` and the lease deadline
(`claim_expires_at`, Unix time) from `show IID`.
The owner uses `show IID --token TOKEN` to read current discussions and saved
passes. Claimed refreshes and publication skip CI. Use `show IID` for fresh
CI evidence and match the revision to the claim. During incremental review, the claimed snapshot summarizes the
previous version's `checkpoint` as in `scan --summary`. The current
`review_plan` retains all evidence and carried gaps. Use `show IID` without
a token for the full previous checkpoint.

Claimed `show` extends the claim for two hours. Write commands also validate
the pinned revision and target and renew the claim themselves. An unfinished
run can release it immediately with `release IID TOKEN`. After release or expiry,
the next owner resumes the saved review mode for that version and target,
including an explicit full repeat or a promotion to full review. A new
revision is routed from the last completed checkpoint. On a replacement
assignment the monitor carries only unsettled observations, with
their original range and evidence. After planning, read them from
`review_plan.passes.carried_candidates` and assess them on the new version.
The new assignment starts with no completed passes.

For an explicit incremental review, use `ori mr review repeat IID VERSION_ID`.
Read `version.id` from `show IID`. The command acquires
the claim and returns `previous_version` and the token for `$ori-mr-review`.
To switch your own active pass in place, append `--token TOKEN`. Other owners
keep their claims. Repeat requires an earlier completed version with the same
source and target repositories and branches.

## Review pull requests on GitHub

Use the bound clone and authenticate `gh` for `github.com`. The configured
target comes from `project.github_repository`. The local origin and contributor
forks can differ from the target. To inspect a pull request and its queue, run

```sh
ori mr review show 123 --repo ../sample
ori mr review status --project sample
```

The adapter reads the target branch in the configured repository.
The PR's `base.sha` can lag that branch. The monitor checks that both
comparisons yield the same merge base. A full inventory includes Actions
runs, checks and statuses for the head. It joins GitHub's
paginated inline comments to GraphQL review threads and reads issue
comments and submitted reviews. `outdated` is independent of `status`.

## Publish and update threads

Use the [shared publication procedure](../skills/ori-mr-review/references/publication.md)
on both platforms. Check each confirmed cause against current policy and
discussions with `show IID --token TOKEN` before each write. Pipe one
JSON object per finding to
`confirm IID CANDIDATE --token TOKEN --discussion-at DIGEST --reason TEXT`
using the top-level `discussion_at` from that inspection. This records a
private decision. Use `publish-ready IID --token TOKEN` for delivery.
Refresh after each publication. A changed inventory, outstanding rechecks
or uncertain delivery blocks new findings. If delivery returns `note_due`,
finish the batch before calling `publish-ready` with no confirmed finding
waiting. This places the progress report after the published threads.

The `finding` object contains priority, unsigned `body`, optional attribution,
likelihood and boolean `blocker` and `test` flags. The shared formatter writes
a bold header, the explanation, a fallback location if needed and a signature.
Likelihood defaults to `unknown`. The journal supplies verified model IDs for
the contributing observation, even if its reviewer later stopped. Confirmation
freezes that attribution for delivery. Use `format-finding` offline for drafts.

For placement add an `anchor` alongside `finding` with `path`, an exact
full-line `quote` and an optional `symbol`. A unique match in the entire
pinned file and corresponding diff hunk identifies the line. Use the head
path for new code and the base path for `side: old`. Preview placement
without a claim using `preview-thread IID DIFF_ID` with `diff.id`.

- GitLab supports historical diffs. An omitted or uncertain anchor creates
  a general discussion. A supplied location remains in the body.
- GitHub uses the current pinned PR diff and requires an anchor in a
  confirmed changed file. The monitor posts a [review comment](https://docs.github.com/en/rest/pulls/comments#create-a-review-comment-for-a-pull-request)
  on the line or, when the line cannot be verified, on the file. It uses
  the destination path for both sides of a rename. Readback matches the
  REST root comment to its GraphQL thread. An unverified file stops
  publication. Keep each finding in its own thread.

Use the returned `discussion` to identify the published cause.

For an authorized reply to an open registered thread, pipe unsigned Markdown
to `reply IID THREAD --token TOKEN --seen-at SEEN_AT [--model ID]`. The monitor
appends `— LLM Codex` and the verified ID of the model that wrote the reply
when supplied. Omit `--model` if the ID is unknown. To recover a receipt
after a lost response, retry with the same text, model option and `seen_at`.

An authorized `resolve IID THREAD --token TOKEN` requires a `fixed` or
`withdrawn` verdict for the current MR and discussion snapshot. Use
`withdrawn` only after independently disproving the finding. Both verdicts
require evidence and a null remaining trigger. An [author objection](AGENT_WORKFLOW.md#respond-to-an-agent-finding)
leaves the discussion open for rechecking. To record a follow-up decision, pipe the verdict JSON to `thread-verdict IID THREAD
--seen-at SEEN_AT --token TOKEN` using the discussion's `seen_at` from `show`.
Each finding has a journaled marker so a refresh recovers ownership after an
interrupted publication. Recovery compares the root text with the stored
outgoing message. An edited root retains ownership and requires a verdict.
Inspect `pending_publications` in `show`. To retry a verified unsent draft on
the same revision use `publish-ready IID --token TOKEN --retry MARKER`
after inspecting the current snapshot.
The journal supplies the original text and position. Withdraw a superseded
unsent draft with
`discard-publication IID MARKER --token TOKEN`. The monitor accepts only
structured findings and marker retries.

## Reviewer passes and interruptions

For a claimed code review, `plan-passes` assigns one reviewer per required
role and suggests paths. Each slot pins a model and effort when planned.
To request a second independent Code reviewer alongside the configured
native reviewer, use the following command.

```sh
ori mr review plan-passes "$IID" standard --extra-reviewer code=kimi --token "$TOKEN"
```

Use a native model ID in place of `kimi` for a native reviewer. Repeat the
option for further assignments. Role progress fields list slots such as
`code` and `code2`. Each task gives its role, slot, assignment ID and attempt.
Launch native tasks with their returned dispatch arguments. For a CLI
reviewer use `tasks IID --run ATTEMPT --token TOKEN` once. It runs the
selected executor read-only and records its report. If the executor fails,
collect any saved evidence and follow the interruption rules below.

At each round boundary [prepare the tasks](../skills/ori-mr-review/SKILL.md#shared-reviewer-brief)
with `ori mr review tasks IID --token TOKEN --json`. Supply path corrections,
the user's applicable instructions verbatim in `instructions`, the author's
intent in `intent` with `--input-stdin`.
Resuming an unfinished plan on the same revision keeps those inputs and
completed passes. An unfinished review keeps the user's instructions
across pushes. Refresh author intent for the new version. Keep claim tokens and
publication permissions with the coordinator. Assigned paths specify what
to account for in coverage. Reviewers can trace dependencies beyond them.

The [assignment journal](JOURNAL.md#review-assignments) supplies earlier
observations and a snapshot of discussions including other authors' messages.
Reviewers use `ori journal --assignment FILE add --json` with
one observation on stdin. The file grants access to the assigned view
and private additions. Each addition returns a local `C-` receipt.
The coordinator imports valid checkpoints once and exposes their durable
`O-` IDs. A replacement sees its slot's observations. Parallel reviewers
cannot read each other's new evidence, even within the same role. Series
can see the first round. Unresolved observations retain their IDs across
pushes without transferring any coverage. Release revokes the grant and
keeps damaged files for inspection. Start with a fresh project journal
after archiving the previous one.

While reviewers are running, `show` and repeated `tasks` return `wait`.
The latter returns the original outstanding tasks with the same keys and
snapshots. A new claim issues fresh keys for the remaining roles.

`record-pass IID ATTEMPT AGENT --token TOKEN` reads `ids` and coverage or thread
verdicts on stdin. Include each ID returned by `add` for that assignment once,
or an empty list. The CLI verifies these receipts and the assigned paths
and looks up the direct child's model locally by UUID or unique full agent
path under the coordinator. A code report might contain
`{"ids":["C-<attempt>-00000001"],"coverage":{"reviewed":["replica.c"]}}`. The journal provides findings
independently, even when a reviewer never returns a coverage report.

After release and reclaim,
`show IID --token TOKEN` returns the reports under `review_plan.passes.results`.
The `threads` report also persists `thread_verdicts` by assigned discussion ID
with the reviewed discussion's `seen_at`, status, evidence and remaining
trigger. When several Threads reviewers disagree on status or the inspected
snapshot, recheck the discussion before resolving it. Only `unverified` may omit `seen_at` when the thread was missing
at inspection. Resolution
requires a verdict bound to the current snapshot. Completion checks that
assigned open threads still have current verdicts. A registered thread that
was closed or missing at assignment and has since reopened also needs a
current verdict. A newly published finding is exempt only while its original
root note remains unchanged. A reply, edit or observed closure followed by
reopening requires a verdict even before the first review completes.
For a follow-up this applies to changed open agent threads.
The claimed `show` lists `recheck_threads`;
update only those verdicts and reuse the completed code passes.

### Independent assessment

After full or incremental passes, `next_action=triage` indicates fresh
observations. Empty selections and thread-only follow-up need no assessor.
Run `ori mr review triage IID --token TOKEN --json`. On `dispatch` launch the
returned `task.dispatch` unchanged. On `wait` collect the existing assignment.
Triage uses the native default profile independently of the reviewer slots.
It gets the original request, project guide, pinned revision, discussion
text and [private evidence](JOURNAL.md#review-assignments). Reviewer identity,
models, previous assessments and coordinator advice stay outside its brief.

Use `record-triage IID ATTEMPT AGENT_ID --token TOKEN` after assessment.
If interrupted, use `interrupt IID ATTEMPT --token TOKEN`. Release or lease
takeover also imports saved assessments. A retry selects missing observations.
Explicitly run `triage` again for insufficient evidence once further investigation
is possible. Pending evidence blocks completion. On a new revision carried
observations require fresh assessment.

A claimed `show` separates `review_plan.passes.assessments` from `decisions`.
Use [the decision format](../skills/ori-mr-review/references/publication.md#account-for-candidates)
with `decide IID --token TOKEN` for policy exclusions and newly identified
discussion matches. Only a confirmed cause can enter publication. The
draft inherits its attribution. Each delivery and retry checks the pinned
approval and the current project policy. A receipt settles publication.
Resolve all `pending_candidates` before completing the review.

For a duplicate tied to a discussion, `decide` requires the `discussion_at`
value returned alongside the inspected messages in claimed `show`.
It rejects a stale or missing value even on the first submission or a retry.
Duplicate decisions depend on non-system messages, resolution and, when
available, outdated state. Changes reopen affected candidates and their dependents
until the review completes. A system-only discussion cannot support a duplicate.

`record-pass` returns the next action, role progress, pending candidate IDs
and coverage. The series reviewer opens first-round observations through
the assignment journal. For drafts, the offline
`ori mr review series-brief` command accepts a pass plan on stdin.

### Retry and completion rules

After an issued reviewer stops without a usable report, run
`ori mr review interrupt IID ATTEMPT --token TOKEN`. Never count a pending
reply or a failed launch. Repeated signals for the same attempt count once.
The journal keeps `interruptions` by slot for this
review. A new revision starts a fresh count. Accepted reports remain in
`completed_roles`. A role in `waived_roles` contributes no file coverage
or verdicts and no longer blocks completion.

- Each revision has six file rounds. Code, Tests and optional Kernel run
  together for at most three rounds. Each batch costs one round on its
  first accepted report or confirmed interruption. The journal persists
  `first_rounds` across claims. Keep accepted results and wait for running
  reviewers. Start Series after Tests and either Code or Kernel report.
  Markdown-only changes require Tests alone. After three first rounds,
  send Series the gaps even if no reviewer reported. One, two or three
  first rounds leave five, four or three Series attempts respectively.
  The first Series dispatch costs its own round even within one chat.
- Threads accompanies either file round when there are open registered
  discussions to inspect. Replies can also require Threads alone. Never
  schedule a check just because a new finding was published. Count every
  interrupted Threads attempt, including parallel ones. Keep retrying with
  pending file work. Once it ends, stop at three total interruptions.
  Four joint failures followed by successful file coverage require no
  extra Threads attempt. Leave unverified discussions open.
- Retry the initial Series independently of Threads. After an accepted
  Series, a successful Threads pass can finish an update with a stopped
  Series and partial coverage. Otherwise updates have six Series rounds.
  Explicit skips and waived roles leave coverage gaps.
- A lost coordinator leaves recorded evidence in the journal. The next
  coordinator resumes at `next_action`. A `reconcile` result still requires
  current discussions, authorized writes and decisions on all candidates.
  Missing roles never imply a clean review.

For a full review, the plan includes all paths in the pinned diff. Submit each
reviewer's file report under `coverage`, for example
`{"reviewed":["file.c"],"skipped":{"file.h":"missing context"}}`.
The pass result, `show` and `complete` expose four views of the inventory.
`file_coverage` counts paths across all passes once. `first_round_coverage`
counts paths examined by any first-round reviewer and retains gaps even after
the second round. `first_round_covered_skips` preserves the role and reason for
an explicit independent skip even when another role reviewed that path.
The `series` pass accounts for every assigned path independently.
`series_coverage` exposes its skips even if the first round read the
same files. Detailed paths and reasons stay in local reports.

The journal tracks the last accepted Series separately from the latest
completed review. An update compares against that Series even across
several interrupted pushes. Include `carried_paths` from incomplete checks
and examine their entire current base-to-head change. A skip from either
round survives empty amends until examined or removed. If a push arrives
after the first round but before Series succeeds, review the entire current
series along with the update. Without a usable first round, plan a new full
review. With no open discussions, an update needs only Series.

After any [interruption](../skills/ori-mr-review/SKILL.md#interrupted-reviews),
the journal retains individual observations and accepted passes. Check
`publication_due` before dispatch. With publication authority, independently
verified findings can be delivered before the last pass. Only a confirmed
delivery starts a progress report. The next coordinator can recover a lost
response by marker and finish the batch before dispatch. Never infer
authorization from a retry. Once the claim is released or expires,
`start` and `next` resume an `unfinished` review of the same revision
with its saved results and decisions. Dispatch only `ready_roles`. A pass
that still needs a report runs from the beginning. When no roles remain
pending, continue with reconciliation.

## Completion and local state

An open agent thread with a current `fixed` or `withdrawn` verdict appears in
`pending_resolutions`. Resolve it before completion when authorized.
If questions remain, pass `--keep-open THREAD` to `complete` for each such ID.
This acknowledgement covers only the inspected discussion on this revision.
The thread remains open. Previously completed
reviews with a missed resolution receive a `follow_up` without new code passes.

The skill records completed reviews
and acknowledges inspected discussions with
`complete IID VERSION_ID --token TOKEN --threads-at THREADS_AT`, taking
`threads_at` from `show`. The claim records the review scope and previous head.
Use `promote-full IID --token TOKEN` before expanding an incremental assignment
to a full review. Each MR or PR has at most one current report.

| Review state | Public report |
|---|---|
| In progress, no confirmed publication on this revision | None |
| In progress, at least one finding published on this revision | 🟡 In progress |
| Finished with gaps, with or without findings | 🟠 Partially completed |
| Full coverage, open agent findings | Only the findings remain |
| Full coverage, no open agent findings | 🟢 Completed |

Only authorized `publish-ready` and `complete` calls maintain the report.
After a push they retire the old revision's report even if the new one
needs no table. A new revision or new discussion activity moves the table
to the end at publication time. The CLI confirms the replacement before
retiring its predecessor. Otherwise it updates changed text in place and
skips identical writes. A retry finds a posted replacement by its marker.

The CLI leaves other authors' comments and manual edits untouched.
It deletes its own obsolete reports without replies. A report with
replies keeps its discussion under a short ⚪ Superseded heading.
Reading status and taking a claim never change public comments.

| Report | Meaning |
|---|---|
| Checks | ✅ Accepted, ⚠️ incomplete coverage, ❌ interrupted, 🔵 observed running at publication or ⏳ waiting. |
| Threads | Verification and actual closures are independent. Closing a discussion cannot prove a fix. |
| Series | Describes the check. Publication counts appear only under Findings. |
| Outcome | An empty comparison identifies whether the entire diff or just the latest update was empty. |
| Findings | Lists open agent threads once. Shows the publication count for this revision when the two sets differ. |
| Next | 🔄 identifies retries. Only dispatcher claims announce automatic retries. A terminal gap calls for manual review. |

File counts, private skip reasons and interruption codes stay local. The
footer lists verified models, including those observed on interrupted
attempts. An unknown model contributes no ID.

The checkpoint records coverage as `complete` or `partial`. Completion and
the dispatcher also report `outcome` as `clean`, `findings` or `partial`.
Signed roots from the reviewer account count toward the outcome even
without a local receipt. Only registered roots can be edited or resolved
by the coordinator. Missing reports, explicit file skips and unverified thread
checks make the result partial. A completed partial review ends automatic
retries on this revision.
New discussions can still require follow-up. The next push includes
outstanding paths from the previous review, including a missing Series report.
Approval stays with the human reviewer.

## Review statistics

Run `ori mr review stats` for all local history or
`ori mr review stats --project sample 123 --json` for one request.
The project filter uses the account in the local inventory. Run `ori mr sync`
if that inventory is missing. Closed requests remain in the statistics.

- **Attempts** counts reconciled review jobs, including startup failures.
  **Blocked** counts jobs with a final `cyber_policy` reason. **With role data**
  counts attempts with terminal measurements. Several roles can stop in one
  attempt. Each role's **Runs**, **Blocked** and **Errors** count observed
  dispatcher turns, including retries. Errors exclude policy stops.
- **Reports** and **Candidates** count accepted results, including manual
  reviews and unfinished plans. Resuming a plan reuses its results.
  A fresh review creates a new plan. Discussion-only checks preserve accepted file evidence.
- **Published** counts confirmed discussions once overall. At completion each
  contributing role gets credit once per discussion, including duplicates of
  another candidate. **Solo** requires one current role and no other role
  among carried candidates. **Solo blockers** uses the publication label.
  **Unattributed** includes publications still awaiting a decision or with
  no current candidate. **Rejected** counts explicit candidate rejections.

JSON includes role overlaps, the last recorded discussion verdicts, coverage,
elapsed seconds and token totals where available. Cached input is part of
input. Compare `first_blocked` with `first_runs` to count just the first
observed turn per role, local project, account, request and revision.
A closed discussion alone does not demonstrate a fix.

The journal keeps compact plan and publication measurements. The queue keeps
turn measurements alongside the attempt. Collection starts with new work.
Reports never scan old chats or copy prompts, patches or finding bodies.

## Project journal

Every checkout of a project uses the same [local journal](JOURNAL.md#storage).
The project name selects the file. The forge, host, target repository ID,
account and request number identify a review inside it. Monitoring, review,
author fixes and publication use that same identity. A publication plan
also pins the local project and account for submission and readback.

Writers for the same request and account share a file lock under
`$XDG_STATE_HOME/ori/mr-locks/` across local projects.
Forge operations leave the SQLite writer available to other
requests and journal users. Private assignments live under `review-tasks/`
until their evidence has been collected. Personal status reads development
chat links from the same snapshot as the review. An unreadable project
appears with an error alongside results from the remaining queues.

Drain active workers, reconcile outstanding publications and archive the
old state before switching. Start with fresh project journals and a fresh
dispatcher queue. Establish the baseline before starting the dispatcher.
For `review = "all"`, run `ori mr monitor scan --project NAME --include-own`.
For `review = "others"`, run `ori mr monitor scan --project NAME`.
The first scan initializes the journal. Adding `--include-own` later can
make existing requests appear new.
A new journal has no record of earlier posts or chat links.
A signature alone cannot establish ownership of an old discussion.

## Scheduled monitoring chat

Configure the [local registry](CONFIGURATION.md#local-project-registry) once.
Give each chat its own timer, schedule, authorization and reporting destination.
Set a distinct worker name in each timer prompt, for example `review-1` and
`review-2`. Substitute that name for `NAME` on every call below. Keep the
monitored projects and queue settings in the shared registry.

Keep the authorized projects and actions in the worker prompt. The project
manifest controls language and public causes. The review skill controls
message format and completion. Finish or reconcile in-flight publications
before switching the installed version.

1. Begin each manual or scheduled poll with `ori mr monitor next --all --worker NAME --json`
   and no cursor. This includes unfinished reviews from earlier polls.
2. Inspect `errors` on every response. End the poll when `claimed=false` or
   the queue itself cannot advance. Otherwise invoke `$ori-mr-review` on the
   claim in its `repository`. Review statically and follow the caller's
   publication and follow-up permissions. Leave approval and merging to a human.
3. Finish the assignment or follow the skill's
   [interruption procedure](../skills/ori-mr-review/SKILL.md#interrupted-reviews).
   A failure confined to one MR ends only that assignment.
4. In either case, continue with `ori mr monitor next --all --worker NAME --cursor CURSOR --json`.
   Use the last successful claim's cursor from this chat's current poll.
   It skips every MR already taken, including those released unfinished.
   Repeat from step 2.

Use `ori mr review status` for progress. Report the project, IID, SHA, discussion
links, missing thread IDs and errors. Include each assignment left
unfinished during this poll and its blocker. A final `no_work` only means
there are no more assignments on this walk. Stay quiet when the entire
poll had no work and no errors.

For a single clone without a registry, use
`ori mr monitor next --worker NAME --include-own --review-existing --json`
from that clone. Use `--skip-iid IID` for each assignment already taken
during the poll instead of a cursor. Use `status` for that clone.

Chats sharing a project must use the same journal, forge account and
machine to coordinate claims. They can share the same checkout.
