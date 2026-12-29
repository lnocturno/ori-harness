# Project issue journal

Use `ori journal` to keep a local record of problems worth revisiting. A finding
has one project, an immutable description and a global ID such as `F-0042`.
Its history records the source of each observation and decision.

## Review assignments

For a claimed review, `ori mr review tasks` supplies each reviewer with a
private `assignment_file` path. Pass that path directly to `ori journal review`.
Keep the file private. The CLI uses the issuing coordinator's [MR journal](MR_MONITOR.md#completion-and-local-state)
even from a different directory or when the coordinator selected a custom database.

```sh
ori journal review --assignment-file "$FILE" list --json
ori journal review --assignment-file "$FILE" search "stale reads" --json
ori journal review --assignment-file "$FILE" show R-7 --json
ori journal review --assignment-file "$FILE" show T-42 --json
ori journal review --assignment-file "$FILE" add --json < finding.json
```

Supply one JSON object with single-line `location`, `cause`, `trigger`, `effect`
and a nonempty `evidence` array of pinned references. Save each supported
observation immediately and include each returned `R-` ID once in the report.
A reviewer sees the assigned snapshot and its own additions. Parallel
observations become visible in the next round. The CLI cannot publish or
decide findings through this interface. Completing a pass, stopping the
reviewer, releasing the claim or letting it expire revokes access.

Run reviewers with permission to read the assignment and write the MR
database, its SQLite journal and lock files. They need no write access to
the repository. If the command fails, report the error to the coordinator
and leave the pass pending. Never send a private observation to the project
journal as a fallback.

Use `ori mr review journal IID --json` in the bound repository to inspect
the evidence and decisions over successive reviews. This history belongs
to the MR. An approved deferral to the project journal below links back to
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
| `manual` | Direct entry | Accepted |
| `mr` | Explicitly deferred MR or PR finding | Accepted |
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
the forge thread ID and both full commit IDs. The journal stores these as
local evidence. It does not contact the forge, reply, resolve or publish.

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

Check `created`, `state` and `assessment` before treating a deferral as recorded
and active. A duplicate can refer to an already closed or rejected finding.
Use `show` to inspect its history.

## Inspect and decide

```sh
ori journal list
ori journal list --all --priority high
ori journal list --project sample --source mr
ori journal list --assessment pending
ori journal show --assessment all F-0042
ori journal show --run "$AUDIT_ID" --page 1 --json
ori journal show --closed F-0042
```

The default scope is the current project, or all projects outside a recognized
checkout. IDs and audit runs work across projects. Use `--project` to narrow
the scope. Paths select a file or directory. The source filter selects the
original observation. Open views default to accepted findings and closed
views include all assessments. JSON results include `items`, `total` and
`next_page`. To paginate, supply `--page` or `--limit`.

```sh
ori journal assess F-0042 accepted --priority high --reason 'Affects every import.'
ori journal assess F-0043 pending --reason 'Need an example input.'
ori journal assess F-0044 rejected --reason 'The caller already flushes the buffer.'
ori journal close F-0042 --reason 'Confirmed the fix on the registered branch.'
ori journal reopen F-0042
```

Only accepted findings have a priority. The latest decision determines
eligibility for [local repair](AUDIT.md#journal-repairs). Closing a finding
retains its history. Reopening restores its previous assessment.

Inside an [audit assignment](AUDIT.md#findings), commands operate on the
assigned snapshot. The controller checks and imports staged observations,
decisions and closures. Routine journal use needs no assignment or executor.

## Storage

The first write creates `$XDG_STATE_HOME/ori-harness/journal/journal.sqlite3`
under the [local state directory](DATA.md#local-files). This is a new schema.
It does not import an older audit database. Keep journal data private and
preserve the associated audit runs when moving the workstation state.
