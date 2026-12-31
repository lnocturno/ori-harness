# Project issue journal

An observation (`O-42`) captures one original report, its revision, source,
evidence and executor. Assessments record who checked it and why. A finding
(`F-8`) tracks a problem the project has accepted for repair. Several reports
can support the same finding. An unassessed observation never enters the
repair queue.

IDs are local to the current project. Use `--project sample` or a qualified
ID such as `sample:F-8` from another checkout. `--all` reads across projects
and returns qualified IDs. Use one kind of ID per query.

## Review assignments

For a claimed review, `ori mr review tasks` supplies each reviewer with a
private `assignment_file` path. Use this file as `$FILE` for every command.
The same `ori journal --assignment FILE` interface serves auditors,
assessors and editors. The controller freezes the selected text and
issues a new file for each attempt. Keep the path private.

```sh
ori journal --assignment "$FILE" list --json
ori journal --assignment "$FILE" search "stale reads" --json
ori journal --assignment "$FILE" show O-7 --json
ori journal --assignment "$FILE" show T-42 --json
ori journal --assignment "$FILE" add --json < finding.json
```

Supply one JSON object with single-line `location`, `cause`, `trigger`, `effect`
and a nonempty `evidence` array of pinned references. Save each supported
observation immediately and include each returned `C-` receipt once in the
report. The coordinator imports each observation into the project journal
with a durable `O-` ID. Use the same ID in decisions across revisions.
Review and publication decisions remain local to each review. An observation
alone does not create an open finding.
A reviewer sees the assigned snapshot and its own additions. Reviewers can
consult earlier revisions. Concurrent assignments stay isolated on retries.
The CLI cannot publish or decide findings through this interface.
Completing a pass, stopping the reviewer, releasing the claim or letting
it expire revokes access.

Reviewers need read access to the snapshot and write access only to their
private `observations/` directory. The controller owns the [MR journal](MR_MONITOR.md#completion-and-local-state).
It collects checkpoints on inspection, submission, interruption, release
and recovery. It can import evidence without crediting a completed pass.
If the command fails, report the error to the coordinator and leave the
pass pending. Never send a private observation to the project journal as
a fallback.

For Threads, read `show T-42` and save the verdict before reading the next
assigned discussion. Use the bare ID and copy the inspected `seen_at`.

```sh
ori journal --assignment "$FILE" verdict 42 --json < verdict.json
```

Include `status`, `seen_at`, `evidence` and `remaining`. Use null for
`remaining` on `fixed` or `withdrawn`. Explain the remaining trigger or
uncertainty for `partial`, `unchanged` or `unverified`. An identical write
is safe to repeat. The final Threads report contains only the `ids` of
any observations saved with `add`.

A separate [review assessor](MR_MONITOR.md#independent-assessment) can read
the selected observations and record one verdict per assigned ID. Use
`ori journal --assignment FILE show --remaining --json` for outstanding
evidence. The full selection also includes read-only observations for
comparison. Record a verdict as soon as the evidence supports it.

```sh
ori journal --assignment FILE assess O-3 confirmed --attribution introduced \
    --reason "The new caller skips validation" --evidence "head:src/read.c:42"
```

Use `--discussion ID` for a confirmed cause covered by an existing thread.
For another observation of the same cause use `duplicate --duplicate-of O-3`.
Use `rejected` for a disproved observation and `pending` for missing evidence.
Include the reason for every verdict and pinned evidence for each settled one.
A review confirmation records attribution without assigning a tracking priority.

Use `ori journal show --mr IID --json` in the registered repository or add
`--project NAME` to inspect the saved review history offline. Each observation
lists its assessments and a `reviews` entry for each revision and review plan,
including the account scope, decision, receipt and latest known thread verdict.
A carried observation can be pending on a new head after an earlier confirmation.
Use claimed `ori mr review show` first to collect live reviewer checkpoints. An approved deferral to the project journal below links back to
the published discussion. A private observation alone never enters the
project repair queue.

## Record a problem

In a [registered project](CONFIGURATION.md#local-project-registry), confirm the
problem on the registered local branch. Supply a tracked file relative to the
repository root and pipe the evidence as Markdown.

```sh
ori journal add src/parser.c --title 'Empty input drops the last record' <<'BODY'
An empty final line makes read_record() return before flushing the pending
record. A two-line input ending with a blank line loses its first entry.
BODY
```

Choose a project from another directory with `--project NAME`. Use `--base SHA`
to require the exact commit you inspected. The command checks the registered
branch and file even when your checkout is on a topic. It uses local Git data.
The caller is responsible for confirming the behavior on that revision.

| Source | How it enters the journal | Initial assessment |
| --- | --- | --- |
| `manual` | Direct entry | Confirmed |
| `mr` | Explicitly deferred MR or PR finding | Confirmed |
| `review` | Private observation from a review assignment | Pending independent assessment |
| `audit` | Observation collected by the [audit controller](AUDIT.md#findings) | Pending independent assessment |

Direct entries default to `normal`. Choose `--priority high|normal|low` and
explain the decision with `--reason` when appropriate.

## Defer a review finding

Use [ori-mr-fix](AGENT_WORKFLOW.md#respond-to-an-agent-finding) to coordinate
an approved deferral with a public reply and discussion resolution.

Only record a problem confirmed on the project's registered branch. A stacked
MR can inherit a problem from an unmerged parent. Leave that case in review
for a decision about which series should fix it.

```sh
ori journal add src/parser.c --title 'Empty input drops the last record' \
    --mr "$REQUEST_URL" --thread "$DISCUSSION_ID" --head "$REVIEWED_SHA" \
    --base "$CHECKED_BASE_SHA" --reason 'Reproduces on the base before this series.' \
    --json < evidence.md
```

Supply the GitHub pull request or GitLab merge request URL without a fragment,
the forge thread ID and both full commit IDs. Interactive entries store
this evidence locally without contacting the forge.

During autofix, add `--autofix` to the command above. Scheduled workers
also get this protection automatically. Under the request lock, the
command checks the live thread, revision, review activity and current
selection before committing the journal entry. The subsequent reply and
resolution have their own checks.

Retries with the same project, request URL and discussion ID return the
original finding ID, even after a new push or closure. If the reviewed head
or registered base moved before resolution, verify the problem again and
repeat `add` with both current SHAs. An accepted open finding records each
verified pair once per thread. The original observation and decision stay
intact. Inspect the thread again before retrying `ori mr fix defer`. It can
reuse an identical deferral reply if it is still the last message.

Matching open findings can also share an ID across sources. The journal
matches project, path, title and description, ignoring title padding, CRLF
differences and trailing description whitespace.

Use `--finding F-8` to associate a differently worded report with an
existing open finding. A thread stays on its original finding. Inspect
`created` and `state` and verify the corresponding observation with `show`.
Deferral requires a current confirmation for that exact head and base.

## Status and statistics

```sh
ori journal status
ori journal stats --project sample
ori journal stats --source audit
ori journal stats --source review --project sample --mr 123 --json
```

Both reports read existing local journals, including unbound projects.
Use `--project NAME` to select one. Status counts observations awaiting
assessment, open findings by priority and closed findings. A private
confirmation does not enter the repair queue automatically.

Statistics group outcomes by project, source, role and model. The `review`
source includes its assessor. The `audit` source includes audit triage.
Use `fix` for repair assignments, `mr` for explicit deferrals and `manual`
for direct entries. A request number selects all local accounts for that
project. Reports need no inventory, forge connection or chat logs.

- Each observation contributes once using its current verdict and original
  attempt, even after a push. A confirmed cause groups observations linked
  by a tracked finding, duplicate reference or the same scoped discussion.
  Each contributing role and model gets credit once per cause. Solo counts
  confirmed causes attributable to just one known role or model. Adding
  rows can overcount shared work.
- Published causes require a recorded receipt. Withdrawn causes remain in
  the published count and have a latest recorded verdict of `withdrawn`.
  A closed discussion alone says nothing about the fix. JSON separates
  review plan and receipt counts, role overlap and discussion verdicts.
- Assignment counts reflect the latest state. Attempts include retries.
  Elapsed time sums recorded attempt durations. Runtime and token counters
  include only measured attempts. Check `measured` and `metered` in JSON
  for coverage. Token keys follow the executor. Cached input can be part
  of input. Missing or ambiguous model evidence appears as `unknown`.
- The separate `dispatch` section counts reconciled worker attempts and
  observed turns by role, including interruptions. These can overlap with
  assignment measurements. Compare `first_blocked` with `first_runs` for
  first turns per role, local project, account, request and revision.

## Inspect and decide

```sh
ori journal list
ori journal list --all --priority high
ori journal list --project sample --source mr
ori journal list --assessment pending
ori journal search 'empty input' --all
ori journal show sample:O-42
ori journal show --run "$AUDIT_ID" --assessment all --page 1 --json
ori journal show --closed F-8
```

Open findings are the default. `--mr IID` and `--source review` select review
observations. `--assessment all` selects observations from any source,
including those that have never been assessed. Source and run filters on
findings match any linked observation. Paths select a file or directory.
Search matches a substring of the path, title or description ignoring case.
JSON results include `items`, `total` and `next_page`. To paginate, supply
`--page` or `--limit`.

```sh
ori journal assess O-42 confirmed --priority high --reason 'Affects every import.'
ori journal assess O-43 pending --reason 'Need an example input.'
ori journal assess O-44 rejected --reason 'The caller already flushes the buffer.'
ori journal assess O-45 duplicate --duplicate-of O-42 --reason 'Same import path.'
ori journal close F-8 --reason 'Confirmed the fix on the registered branch.'
ori journal reopen F-8 --reason 'The failure returned.'
```

A confirmation alone records a verdict. Adding `--priority` also accepts the
problem for tracking. This creates a finding or links the observation to a matching
open one. Specify `--finding F-8` for an explicit link. New evidence leaves
the existing priority intact. Confirming a linked observation again sets
the priority. Assessments can include `--evidence` and `--attribution`.
Each decision remains in the observation history. A changed assessment
does not close or reopen the finding. Use `close` or `reopen` explicitly.
A [local repair](#repair-accepted-findings) leaves new fixes open until
the result is verified on the registered branch. Repairs skip open findings
without a currently confirmed observation.

For [independent assessment](AUDIT.md#independent-assessment) of deferred
audit observations use `ori journal triage plan --run "$AUDIT_ID"` and
`ori journal triage run --run "$AUDIT_ID"`. Each source audit gets a fresh
assessor on its original revision. The selection excludes every observation
with a decision, including an explicit `pending` verdict. For a second
opinion on that verdict use `ori journal triage run --reassess O-43`.

Inside an [audit assignment](AUDIT.md#findings), commands operate on the
assigned snapshot. The controller checks and imports staged observations,
decisions and closures. Routine journal use needs no assignment or executor.

## Repair accepted findings

Ask [`$ori-journal-fix`](../skills/ori-journal-fix/SKILL.md) to prepare
local commits for accepted open findings. The editor sees each observation
whose latest assessment confirms the issue, with its description, evidence
and decision. Manual entries, deferred review comments and audit results
can support the same finding. An empty selection starts no editor.

```sh
ori journal fix plan --project sample
ori journal fix plan --priority high
ori journal fix run sample:F-48
ori journal fix status "$FIX_ID" --reports
```

Use relative paths or IDs in the current project, `--project NAME`,
qualified IDs or `--all` for several projects. Use `--run AUDIT_ID` for
issues linked to a particular audit. By default repair selects high and
normal priorities, highest first, plus explicit IDs. Use `--priority low`
for low priority alone or `--priority all` for every priority. A specific
priority also filters explicit IDs.

Each editor starts from the project's registered local branch at launch.
The plan pins its commit, checkout and finding versions. Inspect the
frozen selection with `ori journal --assignment "$FILE" show` in the
assigned workspace. Findings inside submodules appear in `context_only`
and stay open.

**Preparing a fix leaves the finding open.** After integration run
`ori journal fix run F-48` again to check the new base. For claims already
resolved, obsolete or incorrect on that base, the editor records
`ori journal --assignment "$FILE" close F-48 --reason '...'` before editing.
A retry with private commits can verify the pinned base in a clean linked
worktree. Only the successful attempt's closures apply, and only while
registration, branch tip and finding version still match.

The controller transfers the assigned branch's commits unchanged to
`fix-PROJECT-RUN_ID` under the configured branch prefix. Use `--branch NAME`
for one project. If the name is taken at launch, retry `run` with a free
name. If a collision occurs during delivery, `status` shows `prepared_head` and
the private workspace. `ori journal fix resume ID --branch FREE_NAME`
delivers that exact tip. Check `findings`, warnings and retained workspaces
for each project. Validation, publication and integration are separate.

## Storage

The first write creates `$XDG_STATE_HOME/ori/projects/PROJECT/journal.sqlite3`
under the [local state directory](DATA.md#local-files). All worktrees share
the project database, including [MR review and publication evidence](MR_MONITOR.md#project-journal).
Reads leave absent stores untouched. The schema
requires a fresh journal. Archive previous journals and unfinished runs
before switching. Keep journal data private and preserve the associated
[audit runs](AUDIT.md#storage-and-recovery) when moving workstation state.
