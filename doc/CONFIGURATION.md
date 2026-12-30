# Configure a workstation

The project defines what a workflow does. Your workstation chooses where it
runs, which model handles a task and which clones to monitor. A local
development session needs only a [clone binding](INSTALLATION.md#project-binding).
Create the files below as you enable features.

| I want to change | Where to change it |
| --- | --- |
| The local branch prefix or adapter for a clone | [Git settings](#clone-settings) |
| The language of reports in chat | [Personal report language](#personal-report-language) |
| The model and reasoning effort for new assignments | [`ori-harness/execution.toml`](#executors) |
| The checkout used for audits or the review queue | [`ori-harness/config.toml`](#local-project-registry) |
| The machines that run tests and scans | [`ori-check/config.toml`](#hosts) |
| The base branch, commands, forge, languages or contribution rules | [Project manifest and guides](PROJECTS.md) |

The three TOML paths in the table are relative to `$XDG_CONFIG_HOME`
(default `~/.config`). [Run data](DATA.md#local-files) lives under
`$XDG_STATE_HOME` (default `~/.local/state`). The installer leaves your
workstation settings in place.

## Clone settings

Run these commands in the bound repository.

```sh
ori project config .
git config --local --get-regexp '^harness\.'
```

Git shares the binding across linked worktrees. `harness.project` identifies
the manifest. `harness.projectDir` holds the absolute path for an external
adapter. Bundled projects resolve by name. `harness.branchPrefix` supplies
an optional prefix for local results. For example, `alice` allows a chat
to choose `alice/fix-parser`. To change it, repeat the original bind command
with `--branch-prefix NEW_PREFIX`.

## Personal report language

To receive chat reports in Russian for all projects on this workstation,
put this line **before the first table** in `~/.config/ori-harness/config.toml`
(or the corresponding XDG path).

```toml
report_language = "ru"
```

Choose `"en"` for English or omit the key to use each project's default.
All bundled projects default to English. Run
`ori project config . --require review --json` in a bound clone to see the
effective `report_language` alongside the public `review_language`.
The preference leaves review drafts, published comments, PR descriptions
and worker inputs unchanged.

## Executors

ORI requests `gpt-6.3-astra` with Extra High reasoning (`xhigh`) for new
native assignments. This includes delegation, audits, assessment, repair,
MR reviewers, manual autofix agents and the Desktop workers created by
[the dispatcher](MR_DISPATCHER.md). The client controls the model of an
already open chat. You can preview the audit selection without starting an
agent with `ori audit plan --project ori-harness --prompt 'Check setup.'`.

The defaults need no configuration file or Kimi installation. If you have
an existing `ori-harness/execution.toml`, move it aside before upgrading.
Only the profile tables below are accepted. To customize a workflow, create
`$XDG_CONFIG_HOME/ori-harness/execution.toml` (normally
`~/.config/ori-harness/execution.toml`). For example, to opt into Kimi for
audits and lower the reasoning effort for delegation, use

```toml
[audit]
executor = "kimi"

[delegate]
effort = "high"
```

| Profile | Applies to | Executor |
| --- | --- | --- |
| `[default]` | Shared native model and effort | `native` |
| `[delegate]`, `[audit]`, `[triage]`, `[fix]` | One workflow each | `native` or `kimi` |
| `[review]` | Review workers and all [reviewer roles](../agents/ori_personal_reviewer.toml), including drafts | `native` |
| `[autofix]` | Scheduled and manual stack executors | `native` |

Desktop workers require a supported `thinking` value for the effective
review and autofix effort. If the profiles are invalid, the dispatcher
still collects stopped workers and reports the error. Correct the file
before the next round. A launch that never started picks up the correction.

### How a new run chooses a model

Each table accepts optional `executor`, `model` and `effort` strings.
Native workflows inherit each omitted field from `[default]`. Kimi uses
its own model catalog and defaults to `high`. Its settings stay separate
when an audit uses both executors.

For delegation and audits, explicit `--executor`, `--model` and `--effort`
options take precedence. For multiple audit assignments, use one entry per
slot in `--executor`, including repeats. With `--executor native,kimi`,
`--model A-1=MODEL_ID` selects the native model and `--effort A-2=high`
sets Kimi's effort. An audit also pins the independent `[triage]` profile
at launch. Use `--triage native` or `--triage kimi` to select the assessor,
or `--triage none` to defer assessment. The same profile supplies defaults
for a standalone `ori journal triage run`.

Resuming a job reuses its settings. Reviewers keep their selection across
rounds and interruptions. The dispatcher reuses the worker profile when
retrying the same assignment. A failed launch never selects another
executor. Review signatures use [verified model IDs](../skills/ori-mr-review/references/publication.md#reviewer-models)
from completed turns.

**Running from a shell.** A native run prepares an assignment and returns
`waiting`. An active coordinator must dispatch the agent and submit its
answer. A model ID alone cannot complete that handoff. Prefer the
[chat examples](AGENT_WORKFLOW.md#delegate-a-task) for native work.

The waiting `task` contains `dispatch` arguments for a fresh child and a
`submit` argument list for its response. The coordinator supplies the
workspace and prompt paths in the child message, then adds the actual
child ID to the submission and sends the answer on stdin. Each new
attempt has its own arguments. Use the latest task from the owning run.

For an unattended shell run choose a configured CLI executor. Only
`ori delegate run` also accepts a trusted executable via `--executor PATH`
with explicit `--model` and `--effort`.

**Kimi prerequisites.** Install `kimi` and `bwrap`, sign in and configure
thinking at the chosen effort. The adapter reads
`$KIMI_CODE_HOME/config.toml` (default `~/.kimi-code/config.toml`).
It compares numeric versions of managed `kimi-code/kVERSION` and
`kimi-code/kVERSION-pro` aliases and prefers Pro on ties. Use `--model`
to choose a specific alias. See [executor access](DATA.md#models-and-workspaces)
before sending source.

## Local project registry

Binding a primary clone registers its path and default branch in
`$XDG_STATE_HOME/ori/registry.sqlite3`. A linked worktree resolves
to the primary checkout. Audits and the monitor share this inventory.
Binding leaves both automatic workflows off. Run `ori project` for examples.

| Question | Command |
| --- | --- |
| Where are my checkouts and which jobs are enabled? | `ori project config` |
| Which workflows and languages does each project use? | `ori project config --extended` |
| What does this adapter support and how is it configured? | `ori project config NAME` |
| Which files and tools does this worktree require? | `ori project config . --extended` |
| What would a full check run on HEAD? | [`ori check plan --project NAME --extended`](ORI_CHECK.md#run-your-first-check) |
| Which analyzers and inputs would run? | [`ori osak plan --project NAME --extended`](ORI_CHECK.md#standalone-osa-k-analysis) |
| Which skills can I use? | `ori project skills [NAME]` |
| Which local prerequisites are missing? | [`ori project doctor`](INSTALLATION.md#check-the-local-setup) |

Use `config`, `skills` and `doctor` from any directory to inspect all
registered projects. Give a project name to select its primary checkout.
From a bound worktree, pass `.` to inspect that worktree, including local
changes. A second clone has its own binding. A capability lookup such as
`ori project config . --require dev` requires an explicit name or `.`.

`config` groups adapters by source. The automation columns show the configured
policy. A dash indicates an unsupported operation. Doctor reports unsupported
grants. A single project also shows the host and path of a recognized origin.
Paths in tables use `~` for the home directory. Add `--json` for absolute
paths and machine-readable settings. An unavailable checkout leaves other
rows visible and returns `INCOMPLETE` in the overview.

`skills` lists public harness skills and those declared by registered
adapters. Supply a project name to filter shared skills by capability.
Names link to the skill instructions. Missing links and invalid targets
are visible even when the skill cannot be invoked. Use `--extended` to see
all installed links and their expected sources.

Use `ori-harness/config.toml` for explicit locations and queue policy.
This example assumes you have already bound a review-capable project
named `sample`. The keys under `projects` match manifest names.

```toml
[projects.sample]
repository = "~/src/sample"
ref = "main"
review = "others"
review_existing = false
autofix = false
```

- A configured repository takes precedence over the stored path. Use an
  absolute path or a path starting with `~/`. Keep the clone binding and
  the key in agreement. `ref` names a local branch. If you omit it, a
  registration for the same path can supply the branch.
- [`ori mr status`](MR_MONITOR.md#view-personal-status) shows the
  authenticated author's open requests across registered review projects.
- `review` defaults to `"off"`. Set `"others"` to review other authors or
  `"all"` to include your own requests. These projects participate in
  `next --all` and `ori mr review status`. Explicit CLI flags can include
  your own requests and the backlog for one walk.
- `autofix = true` permits [per-request selection](AGENT_WORKFLOW.md#fix-stacks-autonomously)
  for scheduled and manual autofix passes. The default is `false`, which
  pauses all selected requests. Interactive fixes and publication remain
  available. Configure [dispatcher permissions](MR_DISPATCHER.md#desktop-setup)
  separately.
- The [first poll](MR_MONITOR.md#queue-selection) establishes a baseline.
  Enable `review_existing` if you want to review the backlog. Configure
  [scheduling and posting permissions](MR_MONITOR.md#scheduled-monitoring-chat)
  in the monitoring chat separately.

```sh
ori project doctor --json
ori project config
ori mr review status
```

The first command checks local registrations, including offline or moved
checkouts. The second lists project paths and automation. The third contacts the configured
forges without claiming work. An empty inventory can pass. Check that the
expected project names appear.

An unbound [standalone audit checkout](AUDIT.md#audit-a-standalone-git-project)
appears with `audit_only: true` and an empty capability list. The inventory
checks its local branch and any bundled audit markers. A monitored entry
needs a matching binding with `review`. A missing checkout, mismatched
binding or missing branch blocks the inventory.

### Move or remove a project

After moving a bound clone, repeat `ori project bind PROJECT NEW_PATH`.
When the old path is gone, the registration follows the move and retains
its branch. Binding a second clone leaves the first live registration in
place. Use `ori project register NAME NEW_PATH` to choose another primary
checkout explicitly or to move a standalone audit. Update explicit paths
in `config.toml` yourself.

```sh
ori project unbind sample
ori project doctor
```

`unbind NAME` targets the registered checkout, even from outside Git.
It forgets a missing checkout or a standalone audit and clears
`harness.project`, `harness.projectDir` and `harness.branchPrefix` only
on a matching clone. All its linked worktrees share those keys.
Use `unbind NAME PATH` to target a specific clone or linked worktree.
A different registered clone keeps its entry. Remove an explicit
`[projects.NAME]` table first. Unbinding leaves files, branches, installed
links, audit runs and review history in place.

The registry retains the owner of the project name after unbinding.
For SSH and HTTPS origins it compares the host and repository path,
excluding credentials. For local repositories it compares the root commit
of the first-parent history. Rebind a clone of the same repository to reuse
its [project state](DATA.md#local-files). Choose another project name for
unrelated history.

## Hosts

All projects on a workstation share `ori-check/config.toml`. Define a
`default_host`, one `[hosts.NAME]` table per SSH destination and an optional
`[kunit]` table for the common VM size. See the [example](../tools/config.example.toml)
and [host guide](ORI_CHECK.md#choose-a-host) for per-run limits.
Use `--config FILE` for a different file or `--host NAME` to run a check
or scan on another configured host.

`ori project doctor` validates the local file for projects with `check`.
Use [`ori host config`](ORI_CHECK.md#inspect-the-host-configuration)
to inspect it offline. Run `ori host doctor` to check project requirements
over SSH and `ori host doctor --osak` for installed analyzer versions.
A [local plan](ORI_CHECK.md#run-your-first-check) shows the jobs before you
select a host.
