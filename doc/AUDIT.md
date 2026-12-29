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

Try one question in a registered checkout. A new audit uses committed HEAD
in the current worktree. Select another worktree with `--repo PATH` or the
registered primary checkout with `--project NAME`. To investigate a specific
commit in that checkout, supply `--ref REV`.

```text
$ori-audit Do the tests cover empty configuration files?
$ori-audit --ref alice/empty-config Which parser edge cases still lack tests?
```

The coordinator passes the question unchanged. Selected paths narrow
the subject. The auditor can still inspect related files. Each executor
gets the same commit, its reachable history, tags and recorded submodules
in a private checkout. Local edits stay out. Review
[what the workspace includes](DATA.md#models-and-workspaces).

Audit, independent assessment and repair each start in a fresh context
using the [native defaults](CONFIGURATION.md#executors). You can select
Kimi separately for each workflow. The audit starts assessment once all rounds
finish unless you request `--triage none`. Starting a repair always requires
another request.

## Preview and run from a shell

These commands start no model. Use `--full` for the entire selection.

```sh
ori project config
ori audit plan --project ori-harness --prompt 'Trace local setup.' ori/project
ori audit plan --project ori-harness --executor native,kimi --prompt 'Assess the installation tests.'
ori audit status
```

For an unattended investigation with [Kimi configured](CONFIGURATION.md#how-a-new-run-chooses-a-model),
run the following from the registered checkout.

```sh
ori audit run --executor kimi --prompt - < question.txt
```

Add `--triage kimi` for unattended assessment too. A native assignment
needs an active coordinator to dispatch the task and submit its answer.
To compare two models on the same question, use `--executor native,native`
with `--model A-2=MODEL_ID`. The first slot keeps the native default.
Kimi slots using the same model alias share one effort setting.
To use different efforts, leave the global `[thinking]` effort unset
and give each alias a `default_effort` matching its slot. A global
effort overrides every alias default.

You can also mix providers with `--executor native,kimi`. The plan numbers
slots from `A-1` in command order. Each entry in `passes` has its own
assignment ID, private checkout and attempt history. Triage and repair
each use one executor. See the [handoff protocol](../skills/ori-audit/handoff.md)
for coordination, retries and mixed runs.

### Time and interruptions

By default each slot investigates once. With `--time 30m` or `--time 2h`
the slots share a soft deadline starting at preparation. Early completion
starts another round while time remains. Each model sees a short excerpt
of its own previous report and its own earlier discoveries. Assessment
happens once after all rounds, outside the budget. A separate `--timeout`
limits each CLI executor attempt in seconds, including the report.

For each stage, `status` lists the ten most recent runs. Use `status --page N`
to continue. Status queries never dispatch work.

Use `ori audit status ID --reports` for answers, timing, available token
counts and checkpoint errors. For `controller=missing` check that the
previous executor has stopped. Use `ori audit resume ID` to continue at
the original revisions with the same question, settings and deadline.
Waiting tasks keep their attempt IDs. Interrupted tasks start new attempts.
A completed assignment reuses the saved answer, even if the controller
stopped before importing it. If a submission loses its acknowledgement,
repeat the exact command and response for the current attempt. A conflicting
response or an attempt superseded by a retry is rejected.

Automatic assessment shares the audit ID. Standalone assessment and repair
each have their own run ID, `status` and `resume`.

## Audit a standalone Git project

Registration supports all three stages. Choose a local branch.

```sh
ori project register my-project /path/to/checkout --ref stable
ori audit plan --project my-project --ref stable --prompt 'Assess the build scripts.'
```

Run `ori project doctor NAME` to verify the standalone entry.
To remove it, run [`ori project unbind my-project`](CONFIGURATION.md#move-or-remove-a-project).
This preserves the journal and saved runs.

Binding a bundled or [external project](PROJECTS.md)
registers its primary checkout. An empty registry stays empty until you
bind a clone, configure a path or register an audit source. The manifest
can specify file markers to check on the selected commit. To move a project, register its new path under the same name.
Existing runs keep their saved paths. A match for `repository.private_paths`
blocks export of the selected history, including when a matching file was
deleted. A repair starts from the registered branch.

## Findings

The [project journal](JOURNAL.md) also accepts direct entries and deferred
review findings. Audit assignments have a restricted view of that journal.

For every assignment command use the private file in the prompt as
`$FILE`. The auditor pipes each description to
`ori journal --assignment "$FILE" add PATH --title 'short heading'`.
The path identifies a related tracked file. The controller collects valid
observations on status, completion, interruption and recovery. It saves
the final answer separately and lists damaged checkpoints by file name.

The auditor sees open observations at launch and the results of its own
earlier rounds. `--blind` hides the launch snapshot. The snapshot excludes
other executors' new findings and decisions made after launch.

- `ori journal --assignment "$FILE" list PATH` lists titles under a file or directory.
- `ori journal --assignment "$FILE" search TEXT` matches a literal substring of the path,
  title or description, ignoring case.
- `ori journal --assignment "$FILE" show O-42` returns the original text and any short
  rejection reason saved at launch.

Assessors and editors read their assigned findings. Pages default to 20
titles or 5 full findings. Choose a size with `--limit N` and follow
`next_page` with `--page N`. Outside assignments, `list` and `show` return
the full selection unless you request a page or limit.

See [journal queries and decisions](JOURNAL.md#inspect-and-decide) for
project, source, run and assessment filters.

## Independent assessment

After the last audit report is saved, the controller selects observations
from this run without a decision. An empty selection ends the audit immediately.
Otherwise one fresh assessor takes the next slot in `passes`. Inspect `triage`
for its slot, progress and outcome. The audit remains open until the assessor
finishes. Use `ori audit resume ID` to recover either stage.

Use `--triage none` to defer assessment. For a separate request use
[`$ori-journal-triage`](../skills/ori-journal-triage/SKILL.md).
Set `AUDIT_ID` to the source audit and `TRIAGE_ID` to the new assessment ID.

```sh
ori journal triage plan --run "$AUDIT_ID"
ori journal triage run --run "$AUDIT_ID" --executor kimi
ori journal triage status "$TRIAGE_ID" --reports
```

A fresh assessor checks the selected claims against the original question,
scope and commits. It sees neither the auditor's identity nor earlier
decisions. `confirmed` means the claim fits the request, is supported and
worth addressing. `rejected` retains the reason for declining it. Missing
evidence can leave a claim `pending`.

Only accepted findings receive a priority. The assessor weighs likely
impact and frequency against the cost and risks of a fix. Address `high`
first, handle `normal` in regular development and defer `low` indefinitely
if needed. Explain the trade-off in the decision reason.

One assessor handles each project and source audit, regardless of size.
It chooses the order and saves decisions individually or in batches.

```sh
ori journal --assignment "$FILE" show --remaining --limit 8
ori journal --assignment "$FILE" assess O-42 confirmed --priority high --reason 'The default setup fails for new users.'
ori journal --assignment "$FILE" assess - <<'EOF'
O-43 rejected The default configuration already checks this.
O-44 pending The referenced build configuration is missing.
O-45 confirmed low The workaround is documented and only affects an optional build.
EOF
```

Each call commits to the private SQLite selection. On pause or completion
the controller imports decisions into the project journal, skipping observations
changed concurrently. Resume keeps saved decisions, including explicit
`pending` verdicts. Read the first `--remaining` page again after each save.
The coordinator gets counts. Use `status ID --reports` for decisions and
skipped IDs, or `--reassess O-42` for an explicit second opinion.
Mark a repeated claim with `duplicate --duplicate-of O-42` in the same selection.
Confirming a new observation creates or links a finding. Earlier decisions
remain in the journal and in the original assessment report.

## Journal repairs

[`$ori-audit-fix`](../skills/ori-audit-fix/SKILL.md) selects only accepted,
open findings from every source. Both repair and assessment default to the
current project. Select relative paths, `--project NAME`, `--run AUDIT_ID`, qualified
IDs or explicitly `--all` across projects. An empty selection costs no call.

Repairs default to high and normal priorities, highest first. Explicit
finding IDs bypass this default. An explicit `--priority high`, `normal`
or `low` restricts the whole selection, including IDs. Use `--priority all`
to include all three levels. The same filters
work with `ori journal list` and `show`, which default to all levels.

In chat, use `$ori-audit-fix F-48` with the requested finding ID.
For a shell run with Kimi, inspect the selection and then use the returned
repair ID for status.

```sh
ori audit fix plan --project sample
ori audit fix plan --project sample --priority high
ori audit fix run --run "$AUDIT_ID" --executor kimi
ori audit fix status "$FIX_ID" --reports
```

The editor checks `ori journal --assignment "$FILE" show` against the current registered base
in a private checkout. It prepares its own commits. The controller transfers
them unchanged to a new local branch per project. Checks, review, publication
and integration are separate. Submodule findings in `context_only` stay open.

**Preparing a fix leaves the finding open.** After integration, run repair
again. Only an issue already resolved, obsolete or incorrect on the unedited
base qualifies for `ori journal --assignment "$FILE" close F-ID --reason '...'` inside the assignment.
The successful attempt's closures apply if the base, registration and
finding still match. Inspect `findings` for actual outcomes.

Use `--branch NAME` for one project. On a name conflict, retry delivery with
`ori audit fix resume ID --branch FREE_NAME`. This reuses the saved commits.
Check each group's warnings and retained workspace for undelivered work.

## Storage and recovery

The [workstation registry](CONFIGURATION.md#local-project-registry) supplies
the primary checkout and branch. Plans, reports and unfinished workspaces
live under `$XDG_STATE_HOME/ori/projects/PROJECT/runs/KIND/ID/`.
For runs spanning projects, the first project holds the plan. Each project
keeps its own workspaces and [journal](JOURNAL.md#storage). The journal
records the request, revisions, scope, model, attempt times and available
usage counters alongside findings and decisions.

Keep these [state files](DATA.md#local-files) private and together
when moving or restoring work. Resume with the matching stage command and
run ID from the same workstation state.
