# Audit a project and track findings

Use an [audit](../skills/ori-audit/SKILL.md) when you want to revisit
specific findings after the conversation ends. For one answer without
a findings journal, [delegate a task](AGENT_WORKFLOW.md#delegate-a-task).

| Stage | What changes | How to continue |
| --- | --- | --- |
| Audit | A static investigation of a pinned revision adds pending findings. | Check the report and audit ID. |
| Triage | A fresh assessor checks the evidence and records decisions. | Inspect accepted findings by priority. |
| Repair | On request, an editor delivers local branches against the current registered base. | Validate and integrate separately. Recheck the finding after integration. |

## Start in chat

Try one question in a registered checkout. The default source is the
registered local branch. To investigate a topic instead, name its ref.

```text
$ori-audit Do the tests cover empty configuration files?
$ori-audit --ref alice/empty-config Which parser edge cases still lack tests?
```

The coordinator passes the question unchanged. Selected paths narrow
the subject. The auditor can still inspect related files. Each executor
gets the same commit, its reachable history, tags and recorded submodules
in a private checkout. Local edits stay out. Review
[what the workspace includes](DATA.md#models-and-workspaces).

A clean installation uses the calling model for audit, independent
assessment and repair. Each assignment gets its own context. Set
[executor preferences](CONFIGURATION.md#executors) to choose Kimi for
specific roles. The chat follows `next_triage` once after all rounds
unless you request `--triage none`. Starting a repair always requires
another request.

## Preview and run from a shell

These commands start no model. Use `--full` for the entire selection.

```sh
ori-audit projects
ori-audit plan --project ori-harness --prompt 'Trace local setup.' workflow
ori-audit plan --project ori-harness --executor native,kimi --prompt 'Assess the installation tests.'
ori-audit status
```

For an unattended investigation with [Kimi configured](CONFIGURATION.md#how-a-new-run-chooses-a-model),
run the following from the registered checkout.

```sh
ori-audit run --executor kimi --prompt - < question.txt
```

The CLI returns the assessment handoff to the caller. A native run needs
an active coordinator to dispatch and submit each waiting assignment.
For parallel investigation select `--executor native,kimi` and qualify
overrides such as `--model native=MODEL_ID`. Triage and repair each use
one executor. See the [handoff protocol](../skills/ori-audit/handoff.md)
for coordination, retries and mixed runs.

### Time and interruptions

By default each executor investigates once. With `--time 30m` or `--time 2h`
the executors share a soft deadline starting at preparation. Early completion
starts another round while time remains. Each model sees a short excerpt
of its own previous report and its own earlier discoveries. Assessment
happens once after all rounds, outside the budget. A separate `--timeout`
limits each CLI executor attempt in seconds, including the report.

For each stage, `status` lists the ten most recent runs. Use `status --page N`
to continue. Status queries never dispatch work.

Use `ori-audit status ID --reports` for answers, timing, available token
counts and checkpoint errors. For `controller=missing` check that the
previous executor has stopped. Use `ori-audit resume ID` to continue at
the original revisions with the same question, settings and deadline.
Triage and repair each have their own run ID, `status` and `resume`.

## Audit a standalone Git project

Registration supports all three stages. Choose a local branch.

```sh
ori-audit register my-project /path/to/checkout --ref stable
ori-audit plan --project my-project --prompt 'Assess the build scripts.'
```

Run `ori-workflow check-setup --all` to verify the standalone entry.
To remove it, run [`ori-workflow unbind my-project`](CONFIGURATION.md#move-or-remove-a-project).
This preserves the journal and saved runs.

Binding a bundled or [external project](PROJECTS.md)
registers its primary checkout. The manifest can specify audit file
markers. To move a project, register its new path under the same name.
Existing runs keep their saved paths. A match for `repository.private_paths`
blocks export of the selected history, including when a matching file was
deleted. A repair starts from the registered branch.

## Findings

In the audit workspace, the auditor pipes each description to
`ori-journal add PATH --title 'short heading'`. The path identifies a
related tracked file. The controller collects these records on completion
or interruption. It saves the final answer separately as the report.

For duplicate checks the auditor sees the project's open findings at launch
and its own earlier rounds. `--blind` hides the launch snapshot. Other
executors' new findings and later decisions stay out of this view.

- `ori-journal list PATH` lists titles under a file or directory.
- `ori-journal search TEXT` matches a literal substring of the path, title
  or description, ignoring case. Search is only available to auditors.
- `ori-journal show F-0042` returns the original text and any short
  rejection reason saved at launch.

Assessors and editors read their assigned findings. Pages default to 20
titles or 5 full findings. Choose a size with `--limit N` and follow
`next_page` with `--page N`. Outside assignments, `list` and `show` return
the full array unless you request a page or limit.

Independent passes can share an open finding when project, path, title and
description match. Comparisons ignore whitespace around the title, CRLF
versus LF and trailing whitespace at the end of the description. The journal
preserves the original text and each pass's provenance.

```sh
ori-journal list --project sample
ori-journal list --priority high
ori-journal show --run "$AUDIT_ID" --page 1
ori-journal list --assessment pending
ori-journal show --assessment all F-0042
ori-journal list --closed
```

Journal queries default to accepted open findings. Use `--assessment`
to include other decisions. The closed view includes all decisions by
default. For a mistaken closure use `ori-audit reopen F-0042`.

## Independent assessment

Each finding starts `pending`. On completion the chat follows `next_triage`
once for the new findings of that run. Use `--triage kimi` to request Kimi
or `--triage none` to defer. A shell invocation only returns the handoff.
After an unattended run ask [`$ori-audit-triage`](../skills/ori-audit-triage/SKILL.md)
to assess the audit ID. The shell example uses a configured Kimi executor.
Set `AUDIT_ID` to the source audit and `TRIAGE_ID` to the returned assessment ID.

```sh
ori-audit-triage plan --run "$AUDIT_ID"
ori-audit-triage run --run "$AUDIT_ID" --executor kimi
ori-audit-triage status "$TRIAGE_ID" --reports
```

A fresh assessor checks the selected claims against the original question,
scope and commits. It sees neither the auditor's identity nor earlier
decisions. `accepted` means the claim fits the request, is supported and
worth addressing. `rejected` retains the reason for declining it. Missing
evidence can leave a claim `pending`.

Only accepted findings receive a priority. The assessor weighs likely
impact and frequency against the cost and risks of a fix. Address `high`
first, handle `normal` in regular development and defer `low` indefinitely
if needed. Explain the trade-off in the decision reason.

One assessor handles each project and source audit, regardless of size.
It chooses the order and saves decisions individually or in batches.

```sh
ori-journal show --remaining --limit 8
ori-journal assess F-0042 accepted --priority high --reason 'The default setup fails for new users.'
ori-journal assess - <<'EOF'
F-0043 rejected Duplicates F-0042.
F-0044 pending The referenced build configuration is missing.
F-0045 accepted low The workaround is documented and only affects an optional build.
EOF
```

Each call commits to the private SQLite selection. On pause or completion
the controller imports decisions into the shared journal, skipping findings
changed concurrently. Resume keeps saved decisions, including explicit
`pending` verdicts. Read the first `--remaining` page again after each save.
The coordinator gets counts. Use `status ID --reports` for decisions and
skipped IDs, or `--reassess F-0042` for an explicit second opinion.
The latest assessment determines current priority. Earlier decisions
remain in the journal and in the original assessment report.

## Journal repairs

[`$ori-audit-fix`](../skills/ori-audit-fix/SKILL.md) selects only accepted,
open findings. For both repairs and assessment the default is the current
project. Select relative paths, `--project NAME`, `--run AUDIT_ID`, global
IDs or explicitly `--all` across projects. An empty selection costs no call.

Repairs default to high and normal priorities, highest first. Explicit
finding IDs bypass this default. An explicit `--priority high`, `normal`
or `low` restricts the whole selection, including IDs. Use `--priority all`
to include all three levels. The same filters
work with `ori-journal list` and `show`, which default to all levels.

In chat, use `$ori-audit-fix F-0048` with the requested finding ID.
For a shell run with Kimi, inspect the selection and then use the returned
repair ID for status.

```sh
ori-audit-fix plan --project sample
ori-audit-fix plan --project sample --priority high
ori-audit-fix run --run "$AUDIT_ID" --executor kimi
ori-audit-fix status "$FIX_ID" --reports
```

The editor checks `ori-journal show` against the current registered base
in a private checkout. It prepares its own commits. The controller transfers
them unchanged to a new local branch per project. Checks, review, publication
and integration are separate. Submodule findings in `context_only` stay open.

**Preparing a fix leaves the finding open.** After integration, run repair
again. Only an issue already resolved, obsolete or incorrect on the unedited
base qualifies for `ori-journal close F-ID --reason '...'` inside the assignment.
The successful attempt's closures apply if the base, registration and
finding still match. Inspect `findings` for actual outcomes.

Use `--branch NAME` for one project. On a name conflict, retry delivery with
`ori-audit-fix resume ID --branch FREE_NAME`. This reuses the saved commits.
Check each group's warnings and retained workspace for undelivered work.

## Storage and recovery

The [workstation registry](CONFIGURATION.md#local-project-registry) supplies
the primary checkout and branch. All chats using the same
`$XDG_STATE_HOME/ori-harness/audit/` share `journal.sqlite3` and `runs/`.
The default is `~/.local/state/ori-harness/audit/`. Plans, reports and
unfinished workspaces live under the run ID. SQLite retains the original
question, scope and project for independent assessment.

Keep the [complete audit directory](DATA.md#local-files) private, including
unfinished work and external evidence. A different or empty directory has
no record of these findings. Resume from the original directory with the
matching stage command and run ID. The journal requires schema 5.
