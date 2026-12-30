# Work on a change with a coding agent

Open a chat in a [bound checkout](INSTALLATION.md#project-binding).
The chat examples use Codex syntax such as `$ori-dev`. Use the skill
picker in the desktop app or the equivalent invocation in
[another client](INSTALLATION.md#choose-an-agent). In a terminal, run
`ori project config .` for the base branch, forge and available capabilities.

| What do you want to leave behind? | Start here |
| --- | --- |
| A local branch with an implementation and tests | [Develop a patch](#develop-a-patch) |
| The same files in easier-to-review commits | [Prepare an existing series](#prepare-an-existing-series) |
| A series with all project checks passing | [Finish a local series](#finish-a-local-series) |
| A series with zero active analyzer findings | [Run standalone analysis](#run-standalone-analysis) |
| The checked changes on the local base branch | [Merge a local series](#merge-a-local-series) |
| A title and description, or a published request | [Open a merge request or pull request](#open-a-merge-request-or-pull-request) |
| Draft feedback or published findings | [Review a change](#review-a-change) |
| Local fixes or replies to agent findings | [Respond to an agent finding](#respond-to-an-agent-finding) |
| Checked rebases, CI fixes and review follow-up | [Fix stacks autonomously](#fix-stacks-autonomously) |
| An overview of your open MRs and PRs | [View personal status](MR_MONITOR.md#view-personal-status) |
| A single answer or an unapplied patch | [Delegate a task](#delegate-a-task) |
| A persistent set of findings and decisions | [Project journal and repairs](JOURNAL.md) |

## Develop a patch

```text
$ori-dev Handle an empty configuration file. Cover it with a regression
test. Deliver the change on alice/empty-config.
```

[Development](../skills/ori-dev/SKILL.md) starts from the requested base
or the existing topic. The agent works in a detached Git worktree,
writes coverage according to the project guide and commits locally.
Delivery checks ancestry, ownership, worktree contents and submodules,
moves the local topic and removes the task worktree on success.

The result is a commit to inspect. This step runs no linters, builds or
tests. For another iteration, name the same topic. Give concurrent tasks
different branch names.

```sh
git log --oneline main..alice/empty-config
git diff main...alice/empty-config
```

These examples assume `main`. Substitute the binding's `base_branch` for
other projects. Your primary checkout can still be on `main`, so name
the topic explicitly when checking it.

## Prepare an existing series

```text
$ori-series alice/empty-config
```

[Series preparation](../skills/ori-series/SKILL.md) can rewrite the topic's
history. It starts with the combined diff, then inspects existing commits
and the project's `series.md`. It separates independent fixes, orders
dependencies and folds follow-up corrections into the patches they complete.

The default boundary is the unique merge base with the local target.
Specify the last commit to keep for a stacked series. The result gives
the base, old and new counts, subjects and final tree ID. If the series
already matches the plan, commit IDs stay intact. Otherwise the helper
requires identical final trees and checks that the original branch has
not moved before accepting a rewrite.

## Finish a local series

Choose one request. The first can change commits. The second keeps the
topic as it is.

```text
$ori-series-finish alice/empty-config
$ori-series-finish alice/empty-config report only
```

[Finalization](../skills/ori-series-finish/SKILL.md) runs the full project
plan on the committed topic. It appends fixes for all reported issues,
including those on the base, and repeats the plan until PASS. Only then
does it prepare the series once, folding corrections into their owning
patches. It [verifies the report locally](ORI_CHECK.md#reuse-a-local-report)
against the final tip. A blocker leaves the work local with a diagnostic.

### Check without an agent

```sh
ori check plan --ref alice/empty-config
ori check --ref alice/empty-config
```

Planning is local. The second command needs a [checking host](ORI_CHECK.md)
and writes a report. A bare `ori check` targets the **current worktree**,
including uncommitted changes. A passing dirty snapshot cannot authorize
publication. See [recovering a failed snapshot](ORI_CHECK.md#verify-or-recover-a-snapshot).

### Run standalone analysis

For a project with an `OSAK` adapter, `ori osak plan --ref HEAD` previews
the analyzers. `ori osak --ref HEAD` produces a report. The
[`$ori-series-osak` skill](../skills/ori-series-osak/SKILL.md) resolves all
active findings in local commits and reruns the same selection until PASS.
It then prepares the series once and verifies the original report against
the final tip. Ask for a report only to leave code and history unchanged.
[Scan evidence](ORI_CHECK.md#standalone-osa-k-analysis) is independent of
the project checks used for publication and local integration.

## Merge a local series

Use this path when the desired result is an updated local base branch.
It requires the [merge capability](PROJECTS.md#manifest-reference),
a clean checkout of `base_branch` and a topic that is free in all
worktrees. Prepare the series and inspect **all** commits unique to the
topic, including dependencies on earlier topics.

```sh
ori project config . --require merge
branch=alice/empty-config
base=$(git rev-parse HEAD)
head=$(git rev-parse "refs/heads/$branch")
git log --oneline "$base..$head"
```

After confirming the range and the intended base, continue in the same
shell. This advances the current branch and deletes the integrated local
topic on success.

```sh
task=$(mktemp -d)
git worktree add --detach "$task" "$head"
ori branch merge --worktree "$task" --branch "$branch" --base "$base" --head "$head"
```

An up-to-date series keeps its commit IDs. If the target advanced, the
helper rebases in the detached worktree, preserving patch order and any
commits that become empty. Only for a requested squash, append
`--squash MESSAGE_FILE` with the desired message and attribution. The
single commit must have the replayed series' final tree.

Once `ori check` passes, the helper fast-forwards the target. An initialized
submodule whose pin changes must have a detached HEAD and the new object
available locally. The helper moves it to the recorded revision. New or
uninitialized submodules stay uninitialized. The helper verifies the
target and source tips before removing the local topic and task worktree.
It does not fetch, push or remove remote branches.

A checked-out topic, dirty target, integrated source or merge commit in
the series stops integration. A replay conflict or failed check leaves
the worktree for inspection. If cleanup failed, inspect both branch tips
before retrying. The target may already contain the series.

## Open a merge request or pull request

Start with a [publication-capable binding](PROJECTS.md#4-publish-a-github-pull-request).
The project's `publish.md` defines the language and conventions for the
title and body. For a draft in chat, try

```text
$ori-mr-publish alice/empty-config text only
```

The agent reads the requested range and returns two copyable blocks, one
title and one description. You can also give an explicit `base..head` range.
Without a branch the skill uses HEAD. This path skips finalization and
leaves Git and the forge unchanged. The body explains the problem and
change. Check results belong in the chat report.

To authorize finalization, a push and creation or reuse of a request, use

```text
$ori-mr-publish alice/empty-config
```

[Publication](../skills/ori-mr-publish/SKILL.md) pins the target and prior
remote tip, finalizes the branch and verifies the origin, source history,
submodule revisions and the `ori check` report for the final base and head.
You can go directly from development to this step.

New requests are ready by default. Updates skip drafting and preserve the
title, description and draft state. To refresh the text after reworking a
series, ask the agent to publish and update the title and description.
It can keep the same title. Request a draft state change separately.
The chat report uses the [effective report language](CONFIGURATION.md#personal-report-language)
and distinguishes a pushed branch from a confirmed request.

### Inspect the publication sequence

Run these commands in the bound clone or add `--repo PATH` or `--project NAME`
after each action. With `--project`, always name the source branch in
`prepare`. Keep the plan and any publication text in a private directory
outside the checkout. Only `publish submit` writes to the remote.

```sh
ori mr publish prepare --source BRANCH --target TARGET
# Finalize the topic. Use the final SHA and the original report directory.
ori mr publish prepare --source BRANCH --target TARGET --head SHA --json > PLAN
```

The first `prepare` displays the pinned range. Save the complete JSON from
the second one in a new file. Check that the remote tips, merge base and
request still match. Choose one command and submit once.

| Intent | Command |
| --- | --- |
| Push to an existing request and keep its text | `ori mr publish submit --plan PLAN --report-dir DIR` |
| Open a request (`existing` is `null`) or refresh its text | `ori mr publish submit --plan PLAN --report-dir DIR --title TITLE --description-file BODY` |

Supply both text arguments together. On an existing request the pair
authorizes an update to any differing fields. Autofix always omits both.
A successful `submit` confirms the request and reports its URL, revision
and action (`created`, `reused` or `recovered`). If you supplied text,
both `submit` and `verify` compare it with the published title and body.

When a chat provider identifies the calling conversation, `submit` saves
the provider, thread ID and forge account scope in the private attempt
file. The choice of task executor does not affect the chat. Confirmation links
the request to that chat for [personal status](MR_MONITOR.md#view-personal-status).
Recovery with `verify` uses the submitting chat. Later publications leave
the first link in place. A `chat_warning` reports a local write failure
after a successful publication.

A non-fast-forward update requires explicit authorization and
`--rewrite-from SHA` matching the pinned previous remote tip. A moved
remote requires reassessment. If submission was interrupted, keep both
`PLAN` and `PLAN.attempt` together. Run `ori mr publish verify --plan PLAN` to
read back the result without sending another request.

## Review a change

For private feedback in the matching bound clone use one of these requests.

```text
$ori-mr-review #123 drafts only
$ori-mr-review !123 drafts only
```

Use `#` for GitHub and `!` for GitLab, or supply the full URL. Drafts read
the pinned change and discussions without claiming work or posting feedback.
For a current ready request, **invoking the skill without `drafts only`
authorizes posting confirmed findings and maintaining one current report**.
A general review request defaults to drafts. Replies and resolutions each
need separate or standing authorization. Approval and merging stay with humans.

[Reviewers](../skills/ori-mr-review/SKILL.md) work statically. They can cite
existing CI evidence for the revision but do not execute the change.
Public feedback and drafts use `review.language`. The coordinator reports
scope, evidence and limits in the [effective report language](PROJECTS.md#choose-the-language-for-each-audience).

### What the review covers

1. Code and Tests independently review each revision. Code checks production
   behavior across commits. Tests checks the evidence for that behavior,
   including tests, fixtures, CI, build files and documentation. Markdown-only
   changes need only Tests. Relevant kernel changes add an independent
   Kernel reviewer using the pinned kernel guides.
2. On a push, reviewers inspect the current series with special attention to
   the update since the last completed review. Threads checks outstanding
   discussions in parallel. A reply alone can trigger a discussion follow-up.
3. An independent assessor checks new observations before publication.
   The coordinator reconciles confirmed causes with current discussions.
   [Retries](MR_MONITOR.md#retry-and-completion-rules) preserve completed
   reports on the same revision.

The [monitor](MR_MONITOR.md) tracks posted findings and completion per
revision. Each finding explains the trigger and impact, carries priority
and likelihood and includes verified reviewer model IDs when available.
A report follows findings published before coverage is complete. It stays
visible for partial coverage. After full coverage, only the findings remain
until the last open agent thread closes and a follow-up posts the clean result.

### Respond to an agent finding

In the bound project, ask [ori-mr-fix](../skills/ori-mr-fix/SKILL.md) to
inspect your open request.

```text
$ori-mr-fix #123
$ori-mr-fix !123
```

The first response is a read-only plan. Review the evidence and proposed
actions in chat. You can approve just one fix, change the scope or ask for
more investigation. A separate request for `$ori-mr-publish` checks and
publishes local commits when you are ready.

| Decision | What happens after approval |
| --- | --- |
| Fix | Append commits to the local source branch. Leave the thread open for verification. |
| Decline | Post the counterevidence. The reviewer can withdraw the finding after checking it. |
| Defer | Save a [project issue](JOURNAL.md#defer-a-review-finding), post the explanation and resolve the thread. |
| Skip or discuss | Leave the code and thread alone. |

Use `ori mr fix threads IID --json` to inspect the same inventory yourself.
It reads the forge and a private copy of the local review journal without
claiming a review. Only open discussions with a registered root from your
account are eligible. Missing roots, unverified agent signatures and mixed
discussions appear under `blocked`. Human findings stay outside this workflow.

For an approved public reply, use the exact thread ID and `snapshot` from
that inventory. Supply unsigned Markdown on stdin. Choose one action.

```sh
ori mr fix decline IID THREAD --snapshot SNAPSHOT < objection.md
ori mr fix defer IID THREAD --snapshot SNAPSHOT --finding F-42 < deferral.md
```

An active review or changed discussion blocks the write. Deferral requires
an accepted open issue matching this project, request, thread, reviewed
head and current registered base. Check the defect on that base before
recording it. A problem inherited only from a stacked parent needs a
decision about the parent. If the reply succeeded but resolution failed,
inspect the thread and retry with the original inputs only if still valid.

Before relying on a completion note compare its target branch, base and
head with the current request. Inspect new and reopened threads too.

### Fix stacks autonomously

Every request starts with autofix off. Set `autofix = true` for the
[registered project](CONFIGURATION.md#local-project-registry), then
select individual requests in the bound checkout or by project name.

```sh
ori mr autofix enable 42 --project sample
ori mr status --project sample 42 --refresh
ori mr autofix disable 42 --project sample
```

Selection is local to this workstation, project, repository, account and
request number. It survives pushes, rebases and a project pause. Publication
and one-off fixes leave it unchanged. To select a stack, enable each current
member. New children need their own selection. A draft waits until ready.
Disabling a request serializes with author writes already in progress.
It prevents subsequent autofix writes and leaves completed updates intact.

Run [ori-mr-autofix](../skills/ori-mr-autofix/SKILL.md) in one separate
author chat for the projects you authorize. It can start
in a neutral directory on the review machine with the same accounts,
[registry](CONFIGURATION.md#local-project-registry) and review journal.
Use a client that supports fresh executors without parent chat history.
You can preview the assignments from any directory.

```sh
ori mr fix stacks --json
ori mr fix stacks --project sample --json
```

This refreshes the inventory and reads the journal without reserving work.
It selects a stack when a selected member has failing CI, needs a rebase or has
an open registered agent finding without other participants. As in
[`ori mr status`](MR_MONITOR.md#view-personal-status), a branch needs a
rebase when its merge base differs from its direct target tip, even if
it merges cleanly.

The assignment includes all your open, non-draft requests in that tree in
the bound repository. Rebases and CI fixes can start before the first
review. Only selected members can have `actionable=true`. A parent update
propagates through selected children and stops at an unselected branch.
For example, if only the first and third members are selected, the second
stays untouched. The third can still address its own findings against the
second branch's actual tip. Drafts, forks and other authors' branches are
outside the assignment.

Each entry in `stacks` includes the bound checkout, account and parent-first
`requests` with their revisions, target tips, initial
[rebase states](MR_MONITOR.md#view-personal-status), eligible discussion
IDs and `failed_ci`. A `direct` rebase affects the request itself.
An `inherited` rebase names the nearest affected ancestor in `rebase.ancestor`.
Always follow the immediate parent's confirmed update. Each failure has a `commit` and
a `url` when available. The `head` entry covers the current source tip.
The `merge` entry covers a test merge verified against that head and target.
For a selected request, an empty `failed_ci` map means neither has a
confirmed failure. Unselected dependencies always have an empty map,
even when their checks fail.

`review_active` describes a reservation at discovery time. Autofix can
push a checked fix or rebase during review if the pinned source, target
and registered discussions still match. The [old review](MR_MONITOR.md)
can no longer write against the new head. Its owner retains the claim
until release or expiry. Replies and deferrals still wait for release.
`waiting` lists stacks with moving targets. A missing discussion is excluded
from the assigned IDs. Other verified threads, rebases and CI fixes remain
eligible. A failed refresh,
unknown revision, ambiguous source or cycle excludes the affected project
and returns `INCOMPLETE` with errors and the other projects' assignments.

For one pass or a recurring timer, use this prompt if you want to authorize
the complete workflow. Replace “all registered projects” with specific names
to narrow the scope.

```text
Run one $ori-mr-autofix pass in all registered projects.
Decide and apply fixes, objections and deferrals, including journal
entries, replies and deferral resolutions. Fix all project CI failures.
Rebase outdated branches, resolve conflicts and publish checked updates through
$ori-mr-publish. I authorize rewriting these existing source branches with
their pinned leases. Report here.
```

One executor owns the whole stack. It [handles findings](../skills/ori-mr-fix/SKILL.md#investigate)
in the earliest eligible request that owns the cause and resolves rebase conflicts
autonomously. It publishes each changed parent first. Each eligible child
then rebases onto its direct parent's confirmed SHA, even if it started
up to date and had no findings. Independent stacks can run in parallel.

The executor reads failed job logs on demand. If one job exhausts the
runner's disk space and Checkpatch reports a code issue in another, the executor
fixes the code and leaves the runner alone. Only proven external
infrastructure failures can be skipped. They stay out of the journal.
Each pass sees any remaining failures, even on an unchanged commit.

The `--fix-snapshot` argument to `ori mr publish submit` uses the request-level
`fix_snapshot` from `ori mr fix threads`. This guards the original source
and registered conversations. The publication plan must have the expected
target tip as its merge base. Pass `--autofix-topic TOPIC` to both
`ori mr publish prepare` calls. Checks, repairs and history rewrites stay
on this separate local branch. Autofix requires the destinations in
`remote.origin.fetch` to be under `refs/remotes/` because Git updates
tracking refs even on push. Submission checks selection again under
the request lock immediately before pushing. It leaves the local source
branch untouched and reports this in `source_warning`. Another worktree
can check out the branch at any time. Start each repair at the assigned
remote head even when the local source still points to an older commit.

Autofix saves `PLAN.attempt` before the push. If Git loses the server's
response, run `ori mr publish verify --plan PLAN` to check the remote
tips, request and report without pushing again. A rejected push also
consumes the plan. A later pass prepares a new one.

Pass `--autofix` on `ori mr fix threads`, `decline`, `defer` and
[`ori journal add --mr`](JOURNAL.md#defer-a-review-finding) during an
autonomous pass. Journal entries, replies and resolutions require both
current selection and a ready request.

If a parent update is still local, the executor keeps the child's commit at the
`prepared_ref` returned by `ori mr fix threads`. The ref depends on the
account, request, source head, registered discussions and direct target tip.
Manual passes use `ori mr fix prepared` to save a candidate or remove one
included in a confirmed publication. Like scheduled writes, both operations
check selection under the request lock and require the expected old SHA.
The next pass checks the work against fresh evidence before using it.
An unpublished parent update delays dependent pushes. Independent siblings
can proceed.

Publication is per branch. If a later update fails, inspect the reported
published tips and remaining local work before resuming. Keep the
[review chats](MR_MONITOR.md#scheduled-monitoring-chat) separate and enable
`review = "all"` there for automatic rechecks. Follow `ROUNDS` in
[`ori mr status`](MR_MONITOR.md#view-personal-status). The author pass has
no round limit. Approval and merging stay with people.

## Delegate a task

Use [delegation](../skills/ori-delegate/SKILL.md) for a single question
or an edit you want to inspect as a patch. It also works
[without a project binding](INSTALLATION.md#install-delegation-alone).

```text
$ori-delegate Explain how the parser handles missing values. Leave files unchanged.
$ori-delegate native Prepare a patch correcting the README examples.
$ori-delegate status
$ori-delegate resume
```

The skill relays the task verbatim, separate from workspace instructions.
It returns the full answer and links the patch separately. See
[executor selection](CONFIGURATION.md#executors) for the native defaults,
optional Kimi setup and handoff.

### Source and prompts

The private checkout starts at committed HEAD or `--ref REF`, including
reachable history, tags and recursive submodules at their recorded commits.
Missing submodule objects or shallow history stop preparation. Other branches,
untracked files and local edits stay out. Use `--no-repo` for an empty
workspace. The default is read-only. `--mode edit` allows edits in the
private repository. Start a separate task at a submodule to edit it.
Inspect a returned patch against `base` before applying it.

In Codex, `ori delegate run --chat` accepts the current user message
content array from the desktop app or the complete `$ori-delegate`
invocation on stdin. It removes the invocation, optional executor and
separator. Ambiguous input or an executor mismatch stops dispatch. If the
shell rejects the encoded argument with `E2BIG`, no job starts. Provide
the task as a file for a new request.

### Use a CLI executor

For a plain UTF-8 task, omit `--chat` and pass the exact prompt on stdin.
With Kimi configured, try either command.

```sh
printf '%s\n' 'Explain how the parser handles missing values.' | ori delegate run --executor kimi --compact
ori delegate run --executor kimi --compact --no-repo < task.txt
```

A custom executable receives `--model`, `--effort` and the prompt on stdin.
Return one JSON object with matching `model` and `effort`, a string `answer`
and optional integer counters in `tokens`. Review
[workspace access](DATA.md#models-and-workspaces) first.

### Inspect or resume a job

```sh
ori delegate status
ori delegate status --all
ori delegate status ID
ori delegate resume ID
```

`status` lists open jobs without prompts or answers. `--all` includes
completed jobs. A running job with `controller=missing` has no active local
writer. Check whether an external executor is still running before resuming.
Resume reuses the saved settings and snapshot. For a paused native answer
the next attempt receives the first 2,000 characters and the working files.
See the [dispatch protocol](../skills/ori-delegate/references/native.md)
and [recovery procedure](../skills/ori-delegate/references/recovery.md).

A single-job query returns the full answer. `--compact` trims metadata.
If output is clipped, recover the full text from `result`. The harness
verifies the size and digest of long answers. `tokens` sums reported
executor counts across attempts. `usage_incomplete` flags missing counters.
Account separately for the coordinating chat. `elapsed_seconds` includes
the native submission wait. `execution_seconds` measures executor time.
Each total is null if any attempt lacks that measurement.
`coordination_seconds` is the difference when both totals are available
and null otherwise. Time between attempts is excluded.

## Local workflow commands

Use `ori --help` to list groups and `ori branch --help` to explore a group.
Use [`ori check` and `ori osak`](ORI_CHECK.md) to start a run. Their
`plan` actions accept `--json`. [`ori audit`](AUDIT.md),
`ori journal triage`, [`ori journal fix`](JOURNAL.md#repair-accepted-findings)
and [`ori delegate`](#delegate-a-task) emit JSON directly.

For the other groups, add `--json` after the action for structured output in
scripts and agents, for example `ori project config . --require dev --json`.
The JSON object includes `status`. Exit codes are 0 for `PASS`, 1 for
`FAIL` (including invalid arguments) and 2 for `BLOCKED` or `INCOMPLETE`.

[`ori journal`](JOURNAL.md) records and manages local project findings.
Use `ori journal list --all` for accepted open issues across projects.
[`ori storage`](DATA.md#local-files) summarizes disk usage by project.
Add `--paths` to locate individual stores.

Commands that work on one checkout use the current worktree by default.
Choose a different worktree with `--repo PATH` or the registered primary
checkout with `--project NAME`. Give the option after the action.

| Workflow | How the revision is chosen |
| --- | --- |
| `check`, `osak` and their plans | Include edits in a worktree. Named projects use committed HEAD. `--ref REV` pins either source. |
| `audit plan`, `audit run`, `delegate run` | Committed HEAD or `--ref REV`. Delegation also supports `--no-repo`. |
| `report verify` | Committed HEAD or `--ref REV`. Use `--base REV` to constrain the series base. |
| `snapshot verify` | Supply the full expected SHA with `--head`. |
| `snapshot restore`, `branch` actions | The report or supplied commits pin the input. `--worktree` identifies the separate task directory. |
| Single-checkout MR actions | The request, source branch or saved plan identifies the change. |

For inventories and history, `--project` filters records. Triage uses the
original finding revision. Repairs and manual findings use the registered branch.

`ori project bind PROJECT [PATH]` registers a clone with its adapter.
Use `ori project register NAME PATH [--ref BRANCH]` for a standalone audit source.
[`ori project unbind NAME [PATH]`](CONFIGURATION.md#move-or-remove-a-project)
removes a matching binding and registration.

[`ori project config`](CONFIGURATION.md#local-project-registry) shows paths
and automation. Use `ori project skills` for the skill catalog. These
commands and `ori project doctor` inspect all registrations by default.
Give a name for one primary checkout or `.` to inspect the current worktree.

`ori project config . --require CAPABILITY` checks the clone binding and
the named capability. `dev`, `series`, `publish` and `review` return the
corresponding guide path. See [review guides](PROJECTS.md#5-review-changes)
for the coordinator's optional instructions. Use
`ori project doctor` for [prerequisite diagnostics](INSTALLATION.md#check-the-local-setup).

`ori snapshot verify` checks a candidate against its base and expected HEAD.
Use [`ori snapshot restore`](ORI_CHECK.md#verify-or-recover-a-snapshot)
to recover a failed worktree check in a new directory.

`ori branch deliver` creates or advances a local topic. `ori branch rewrite`
requires the original branch tip and preserves its final tree.
[`ori branch merge`](#merge-a-local-series) checks the replayed candidate
before fast-forwarding. Use `ori branch deliver --help` for the required
worktree and revision arguments.

Use [`ori mr status`](MR_MONITOR.md#view-personal-status) to inspect your
open requests and [`ori mr review status`](MR_MONITOR.md#inspect-the-queue)
to see which reviews are in progress. Use `ori mr sync` to refresh the
[shared inventory](MR_MONITOR.md#refresh-remote-observations).
The [publication commands](#inspect-the-publication-sequence)
prepare, publish and verify a single topic on GitHub or GitLab.

Use [`ori host status`](ORI_CHECK.md#monitor-hosts) for live checks and
scans. Use `ori host stats --runs` for local check and scan history.
[`ori host stats --since 24h`](ORI_CHECK.md#compare-runs-over-time) summarizes local telemetry across projects.
Both commands work outside a bound checkout.

Use `ori report verify` to verify the latest applicable `ori check` report
for committed HEAD. Use `ori report verify DIR --ref SHA --base BASE` for
a specific report and range. Supply `--branch BRANCH` to check that its local
tip still matches, or `--require osak` for separate analyzer evidence. Repeat
the original `--only` list for a named analyzer selection. In JSON, compare
`checked_head` with `head` to see whether the series was rewritten.

## Lint the harness

From the harness root use `make lint` for instruction checks and Ruff.
Run `./bin/harness_lint` alone for a JSON verdict. It inspects
tracked working files including unstaged edits. Stage new files so it
can discover them. Use `--repo PATH` to select another checkout.

The linter checks required skills, metadata, invocation policies, references,
roles and local inline Markdown link paths. It skips heading fragments
and external URLs. The JSON result has `status` and `errors`. Exit codes
are 0 for PASS, 1 for FAIL and 2 for BLOCKED.
