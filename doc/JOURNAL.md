# Project issue journal

Use `ori journal` to keep a local record of problems worth revisiting. A finding
has one project, an immutable description and a global ID such as `F-0042`.
Its history records the source of each observation and decision.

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
