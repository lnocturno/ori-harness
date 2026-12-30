# What leaves your checkout

Choose a workflow by the information it needs and the changes it can make.
A local branch describes where the result lands. The chat, a model provider
or a checking host may still process source while producing it.

## Before the first run

- Review the [adapter](PROJECTS.md) and the commands in the selected
  revision. A project can provide Python extensions, executable lint
  scripts, worker commands and skills. Only bind directories you trust.
  Changing a linked adapter can change the next run.
- Check the destination with `ori project config .`. Use
  `ori check plan --ref HEAD` to inspect the committed jobs locally.
  Planning can load adapter code. It does not select a host.
- Choose a model provider and host authorized to process the repository,
  including its history and submodules. Keep credentials out of prompts,
  tracked files, adapters, command arguments and report attachments.

## Local and remote changes

| Operation | Local effects | External effects |
| --- | --- | --- |
| `install.py setup` and `ori project bind` | Install links and a role, or record Git settings and a registration. | No forge write. Fetching submodules is a separate Git operation. |
| `$ori-dev` and `$ori-series` | Create or advance a topic, or reorganize its commits in a separate worktree. | No push. |
| `$ori-series-finish` and `$ori-series-osak` | Can commit repairs and reorganize the passing topic. Request a report only to leave the topic unchanged. | Can send source to a host even for a report. |
| `ori branch merge` | Checks the final series, advances the local base and removes the integrated local topic on success. | Can send source to a host. Leaves remote refs alone. |
| [`ori journal`](JOURNAL.md) | Stores local findings, review references and decisions. | Autonomous MR deferrals read the live request and discussions. Ordinary journal entries stay local. |
| `$ori-journal-triage` and [`$ori-journal-fix`](JOURNAL.md#repair-accepted-findings) | Record decisions or prepare local repair branches. | The selected executor can read assigned sources and evidence. |
| `$ori-delegate` and `$ori-audit` | Save prompts, results and job state. Audit also records observations. | The chosen executor can read the assigned source. |
| `$ori-mr-publish … text only` | Drafts a title and body in chat. | No push or request creation. |
| `$ori-mr-publish` with publication requested | Can prepare commits, run checks and save a publication plan. | Pushes a branch and opens or reuses a pull or merge request. |
| `$ori-mr-review … drafts only` | Inspects pinned source and drafts findings. | Reads the forge without posting feedback. |
| Explicit `$ori-mr-review` on a ready request | Records assignments, decisions and receipts. | Can post findings and a completion note. Replies and resolutions require their own authorization. |
| [`$ori-mr-fix`](AGENT_WORKFLOW.md#respond-to-an-agent-finding) | Plans one request. Can commit fixes and record deferrals after approval. | Can post approved replies and resolve deferred threads. |
| [`$ori-mr-autofix`](AGENT_WORKFLOW.md#fix-stacks-autonomously) | Refreshes the inventory and delegates each stack to an executor that can read failed CI job logs, commit, rebase and send source to a check worker. | Within the authorized scope, can reply, resolve deferrals and push to existing requests, including authorized rewrites. |

[Queue selection](MR_MONITOR.md#queue-selection) and permission to post
are separate decisions. Give scheduled chats a scope and a list of permitted
actions. Keep claim tokens and publication plans private. After an interrupted
write, [verify the result](AGENT_WORKFLOW.md#open-a-merge-request-or-pull-request)
before retrying.

## Models and workspaces

A delegation includes the user task and separate harness instructions.
The executor receives a private checkout of the chosen commit with reachable
history, tags and recorded submodules. Local edits and untracked files stay
in the caller's worktree. Use `--no-repo` for a prompt without a repository.
A delegated edit returns a patch for inspection. Audit and repair use their
own pinned workspaces. A path filter focuses the investigation and still
allows the agent to read related files.

Worktree separation protects the caller's edits. Access to the host depends
on how the executor runs.

- The native coordinator passes the workspace and prompt to a new agent.
  Native agents and custom CLI adapters must observe the assigned boundaries.
- Kimi runs via bubblewrap with the host filesystem mounted read-only.
  It can read host files. Writable areas include temporary storage, Kimi
  state and task-specific outputs or editable workspaces. Do not rely on
  these mounts to hide other data on the machine.
- A trusted custom CLI receives the prompt on stdin and runs under your
  account. Review its own storage and network behavior before use.

## Worker inputs

`ori check --ref HEAD` sends the committed snapshot. Without `--ref`,
the runner can also include tracked edits, deletions, nonignored new files
and edits in initialized submodules. Inspect `git status --short` and
submodule changes before a worktree run. See [snapshot selection](ORI_CHECK.md#run-your-first-check).

The selected SSH host receives Git packs with available history, the shared
runner and the chosen manifest with its declared Python packages. Scans
also use the pinned OSA-K kit. The host executes the project's commands.
An execution workspace is temporary. Logs and collected evidence return
to the workstation. Inspect the report for cleanup failures.

[`ori host config`](ORI_CHECK.md#inspect-the-host-configuration) reads only
the local configuration file.
`ori host doctor` sends a Python probe in memory, selected tool and package
names and any required analyzer variant digests. It checks the workspace and available host resources,
tests transient systemd limits and, for shared exports, checks private mount
namespaces. It can invoke analyzers for their versions. It sends no project
source and creates no worker workspace or report.

[`ori host status`](ORI_CHECK.md#monitor-hosts) sends a read-only Python
reader over SSH to the selected host or each configured target. Anyone
using the same SSH account can see active project names, refs, snapshot
IDs, stages and resource usage. The live file disappears with the workspace.
The workstation keeps sampled host and run usage in the report directory.

For audits and runner exports, a project's `repository.private_paths` can
block transfer when matching paths appear in the selected Git history,
even after deletion. Worktree checks also inspect current paths. A match
stops the operation rather than producing a filtered copy. This check is
specific to those export paths. Standalone delegation, Git pushes, chat
messages and report contents need separate review.

## Local files

The clone stores local series rewrite records under `ori-series/` in its
Git common directory. Each record contains the base, original and final
commit IDs and their shared tree ID. Reports keep their original paths.

Run `ori storage` to see which projects use the most local disk space.
The largest project comes first. **Journal** includes SQLite side files.
**Runs** covers investigation workspaces and private review tasks.
**Check** and **OSA-K** include interrupted runs and recovery packs in the
default report locations. **Cache** covers MR inventory. **Shared** combines
the registry, dispatcher, MR locks, phone grants and standalone delegation workspaces.

Use `ori storage --project NAME` to measure one project without shared data.
The command finds projects on disk even after unbinding. Add `--paths` to
locate the files and directories behind each total. For individual report
links and timings, use [`ori host stats --runs`](ORI_CHECK.md#compare-runs-over-time).

`--json` returns the sorted `projects` array, optional `shared` object and
overall `bytes`. Each project has byte counts for `journal`, `runs`, `check`,
`osak` and `cache` and its own `bytes` total. With `--paths`, each row also
lists `paths` with the kind, absolute path and allocated bytes.

Storage reads filesystem metadata and leaves databases closed. It skips
symbolic links, custom output locations and unrelated folders. A hard-linked
file contributes blocks only at its first location in the selected scan.
If a location is unreadable, the command returns `INCOMPLETE` and marks
affected totals with `?` or JSON `null`.

Paths below are relative to `$XDG_STATE_HOME`, normally `~/.local/state`.

| Path | Contents |
| --- | --- |
| `ori/registry.sqlite3` | Project identities, primary checkouts, branches and local autofix selections |
| `ori/delegate/ID/` | Original request, prompt, attempt records, workspace, answers and possible patch |
| `ori/projects/PROJECT/journal.sqlite3` | Observations, assessments, findings, runs, assignments, attempts, MR claims, checkpoints, discussions, publication evidence and development chat links |
| `ori/projects/PROJECT/runs/KIND/ID/` | Audit, assessment and repair plans, reports and unfinished workspaces |
| `ori/mr-locks/` | Per-request locks for review and author updates |
| `ori/gui/` | [Phone pairing](MR_MONITOR.md#pair-a-phone) verifiers and expiry times |
| `ori/dispatcher.sqlite3` | Dispatcher tasks and their outcomes |
| `ori/projects/PROJECT/review-tasks/` | Private reviewer snapshots, grants and staged observations |
| `ori/projects/PROJECT/check/SHA/` | Project check reports, logs and possible source packs for recovery |
| `ori/projects/PROJECT/osak/SHA/` | Analyzer reports and invocation archives |

The disposable MR inventory lives at
`$XDG_CACHE_HOME/ori/cache/projects/PROJECT/inventory.sqlite3`. The cache home
defaults to `~/.cache`. Removing the project cache while ORI is idle forces
a refresh and leaves reports, discussions and publication receipts intact.

`--output` can put runner reports elsewhere. A failed dirty snapshot's
`repair-packs/` can reconstruct unpublished edits. Read logs before sharing
them. A short error, the checked SHA and the failed stage often suffice.

Before moving or removing state, finish active jobs, reconcile outstanding
publications and preserve any needed evidence. Keep journal directories
together, including SQLite side files. Losing a project journal also loses
the local record of earlier posts. [Removing installed links](INSTALLATION.md#remove-the-installation)
leaves this data in place.
