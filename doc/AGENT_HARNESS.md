# Repository map and maintenance

Keep command domains in `ori/`, worker code in `ori/check/` and
the project contract in `projects/`. The bundled adapters for
[ori-harness](../projects/ori-harness/project.toml),
[OSA-K](../projects/osa-k/project.toml) and [SCST](../projects/scst/project.toml)
use the same interface as
[external project directories](PROJECTS.md).
Each project owns its policies, skills, tests and guides.

## Changing a skill

Codex coordinates the workflows. Keep the task and its constraints in
the skill. For an external executor, register its name in
[agents](../ori/agents/__init__.py) and keep model selection,
process setup and session checks in its adapter. Adding an executor
does not require a separate version of each skill.

The calling chat belongs to the coordinator. Keep chat providers separate
from execution settings. Register a provider in [agents/chats.py](../ori/agents/chats.py).
Its adapter identifies the current thread, builds a link for a valid ID
and resolves display names for a batch of IDs. A saved reference selects
its own provider even when another agent runs `ori mr status`.

Give a task its own [skill](../skills) when a user would invoke it independently.
Describe when to use it in the frontmatter. In `SKILL.md`, state the goal and
constraints and link to `references/` for uncommon cases. Put repeatable
checks in scripts.

Shared setup installs the skills in [HARNESS_ENTRY_POINTS](../ori/entry_points.py).
Keep the workflow in `SKILL.md` and describe any required client features.
For Codex, match each entry's boolean to `allow_implicit_invocation` in
`agents/openai.yaml` and set `interface.default_prompt` to invoke the skill.
Internal skills omit the interface and disable implicit invocation.
[Rerun setup](INSTALLATION.md#develop-the-harness) after integration when
installed links change.

## Installation and agent instructions

| Files | What they control |
| --- | --- |
| [install.py](../install.py) | Command and skill links, managed role copies and project setup. The [Codex integration](../ori/agents/codex/__init__.py) supplies the role paths. |
| [projects/](../projects/__init__.py) | [Clone binding](INSTALLATION.md#project-binding), revision markers and audit registration. |
| [ori-harness](../projects/ori-harness/project.toml) | Candidate worktree lint, [development](../projects/ori-harness/dev.md), [series](../projects/ori-harness/series.md), [review](../projects/ori-harness/review.md) and [publication](../projects/ori-harness/publish.md). |
| [osa-k](../projects/osa-k/project.toml) | Standalone [development](../projects/osa-k/dev.md), [self-test checks](../projects/osa-k/checks/__init__.py), [series](../projects/osa-k/series.md), [review](../projects/osa-k/review.md) and [publication](../projects/osa-k/publish.md). |
| [scst](../projects/scst/project.toml) | [Worker checks](../projects/scst/checks), [lint](../projects/scst/lint), [maintenance skills](../projects/scst/skills) and [acceptance](SCST_ACCEPTANCE.md). |
| [ori check](../ori/check/cli.py) and [ori osak](../ori/osak/cli.py) | Local entry points for project checks and OSA-K analysis. |
| [MR dispatcher](MR_DISPATCHER.md) | [Desktop skill](../skills/ori-mr-dispatcher/SKILL.md), [scheduling turn](../ori/mr/dispatcher/tick.py), [candidates](../ori/mr/dispatcher/plan.py), [queue](../ori/mr/dispatcher/queue.py), [round reports](../ori/mr/dispatcher/report.py), [ownership and recovery](../ori/mr/dispatcher/jobs.py), [author assignments](../ori/mr/dispatcher/author.py) and [local turn status](../ori/agents/codex/runs.py). |
| [Read-only reviewer](../agents/ori_personal_reviewer.toml) | Evidence for [full](../skills/ori-mr-review/references/full-review.md) and [incremental](../skills/ori-mr-review/references/incremental-review.md) reviews. The coordinator handles [publication](../skills/ori-mr-review/references/publication.md). |
| [vendor/osa-k](../vendor/osa-k) | Pinned public CLI used by Checkpatch and source scans. See [updating the pin](../CONTRIBUTING.md#update-the-pinned-osa-k). |
| [vendor/review-prompts](../vendor/review-prompts) | Pinned upstream kernel review material. Its `kernel/review-core.md` points the reviewer to the relevant guides. |
| [HARNESS.md](HARNESS.md) | Development principles used by [ori-dev](../skills/ori-dev/SKILL.md). |
| [AGENTS.md](../AGENTS.md#design-principles) | Design decisions specific to maintaining ORI workflows. |

To update the upstream review material, run
`git submodule update --remote vendor/review-prompts`, inspect the change and
commit the new submodule revision here.

## Local workflow and forges

[bin/ori](../bin/ori) sets the import root. The [command registry](../ori/cli.py)
loads `ori.<group>.cli` only for the selected group. New groups implement
`add_commands(group)`. [Common arguments](../ori/common/cli.py) and
[result rendering](../ori/common/output.py) handle text, JSON and status
codes for structured commands. Checks stream progress and agent jobs emit
their own JSON through a command-specific entry point.

[Host](../ori/host/cli.py) and [MR](../ori/mr/cli.py) own their queries,
models and views. The dispatcher loads the selected view for text output
only. Use [shared tables](../ori/ui/table.py), [status labels](../ori/ui/status.py)
and [the console](../ori/ui/console.py) for human-readable comparisons.
Size columns to their contents. Use the terminal width as a limit and
leave spare space to the right of the table.
Keep argument parsing, JSON and worker code independent of Rich.
The host probes and check controller use [the same SSH options](../ori/common/ssh.py).
See the [package overview](../ori/README.md) for the other groups.

| Files | What they control |
| --- | --- |
| [patch_lint.py](../projects/patch_lint.py) | Parse [lint settings](PROJECTS.md#configure-worker-lint), check prerequisites and select Ruff inputs. |
| [ori/delegate/jobs.py](../ori/delegate/jobs.py) | Standalone delegation and its job index. |
| [agents/tasks.py](../ori/agents/tasks.py), [agents/execution.py](../ori/agents/execution.py), [common/task_tree.py](../ori/common/task_tree.py) | Private checkouts, executor handoffs, saved answers and measurements. |
| [investigation/runner.py](../ori/investigation/runner.py), [workspace.py](../ori/investigation/workspace.py) | Pinned assignments, attempt recovery and project run directories. |
| [Execution profiles](../ori/agents/profiles.py) | Select model and effort defaults and validate workstation overrides before dispatch. |
| [Codex](../ori/agents/codex/), [chat.py](../ori/agents/codex/chat.py), [state.py](../ori/agents/codex/state.py) | Decode delegation requests, format native agent arguments and open the current local state database read-only. |
| [Chat providers](../ori/agents/chats.py), [Codex threads](../ori/agents/codex/threads.py) | Identify the calling chat and resolve saved references to links and optional names. |
| [Kimi CLI](../ori/agents/kimi/cli.py), [session.py](../ori/agents/kimi/session.py) | Select the Kimi model, prepare the sandbox and verify the answer and usage from the CLI session. |
| [investigation/cli.py](../ori/investigation/cli.py), [audit/cli.py](../ori/audit/cli.py), [investigation.py](../ori/audit/investigation.py) | [Static audit](AUDIT.md) selection and the shared audit prompt. |
| [Checkout selection](../ori/project/selection.py) | Resolve a registered name, explicit path or current worktree. Each workflow selects its revision. |
| [Project inventory](../ori/project/inventory.py) | Select all registrations, one primary checkout or the current worktree for configuration, skills and diagnostics. |
| [Storage paths](../ori/storage/paths.py), [local storage](../ori/storage/cli.py) | Discover projects on disk and measure shared and project storage, including [report folders](../ori/check/history.py). The [storage view](../ori/storage/table.py) shows [totals or paths](DATA.md#local-files). |
| [Project readiness](../ori/project/readiness.py) and [workstation](../ori/project/workstation.py) | Share local prerequisites with setup, evaluate workflow dependencies and render [diagnostics](../ori/project/table.py). |
| [project/sources.py](../ori/project/sources.py) | Pin revisions and enforce export exclusions using the [shared registry](../ori/project/registry.py). |
| [journal/cli.py](../ori/journal/cli.py), [journal/database.py](../ori/journal/database.py), [journal/store.py](../ori/journal/store.py), [journal/query.py](../ori/journal/query.py) | Project schema, observations, assessments, findings and the `ori journal` commands. |
| [investigation/commands.py](../ori/investigation/commands.py), [journal.py](../ori/investigation/journal.py), [investigation/records.py](../ori/investigation/records.py) | Assignment-local journal access, independent audit receipts and checkpoints. |
| [investigation/triage.py](../ori/investigation/triage.py), [selection.py](../ori/investigation/selection.py) | [Independent assessment](AUDIT.md#independent-assessment), private assignment snapshots and saved decisions. |
| [journal/repair.py](../ori/journal/repair.py) | Select accepted findings for repair on registered branches. |
| [investigation/workflow.py](../ori/investigation/workflow.py), [series.py](../ori/journal/series.py) | Coordinate independent passes, retain reports and transfer the editor’s Git commits to a new local branch. |
| [common/git.py](../ori/common/git.py) | Shared Git operations. |
| [project/registry.py](../ori/project/registry.py) | Read the [workstation registry](CONFIGURATION.md#local-project-registry). Share primary checkout resolution with audits. |
| [harness_lint](../bin/harness_lint) and [harness_lint.py](../ori/harness_lint.py) | [Instruction and link checks](AGENT_WORKFLOW.md#lint-the-harness), including [Codex skill metadata and role checks](../ori/agents/codex/lint.py). |
| [ori](../bin/ori), [cli.py](../ori/cli.py) | Parse [local commands](AGENT_WORKFLOW.md#local-workflow-commands) and print text or JSON. |
| [branch/operations.py](../ori/branch/operations.py) | Deliver detached worktrees, replace a same-tree series and [integrate a local branch](AGENT_WORKFLOW.md#merge-a-local-series). |
| [snapshot/worktree.py](../ori/snapshot/worktree.py), [snapshot/history.py](../ori/snapshot/history.py) | Validate and restore snapshots. Check source and submodule history for delivery and publication. |
| [report/cli.py](../ori/report/cli.py) and [report/verify.py](../ori/report/verify.py) | Resolve Git revisions with [common/git.py](../ori/common/git.py) at the CLI. Verify pinned commits and scope for local reports and publication. |
| [ori/mr/model.py](../ori/mr/model.py) | Defines the shared revision identity, diff coordinates, CI, discussion and publication interfaces. |
| [ori/mr/snapshot.py](../ori/mr/snapshot.py) | Checks the target ref, diff, discussion inventory and CI evidence for both forges. |
| [ori/mr/review/messages.py](../ori/mr/review/messages.py) | Renders headers, findings and completion notes in the project's public language. Adds verified model IDs to the [Codex signature](../ori/agents/codex/__init__.py). |
| [ori/mr/state.py](../ori/mr/state.py) | Uses the [project journal schema](../ori/journal/database.py) for checkpoints, plans and receipts. Owns per-request locks. |
| [Report publication](../ori/mr/review/notes.py) | Places a single current report after discussions and retires verified earlier reports while preserving replies. |
| [Review reports](../ori/mr/review/report.py) | Determines visibility and separates accepted coverage, current [reviewer evidence](../ori/mr/review/evidence.py), publication receipts and the next action. |
| [ori/mr/review/plan.py](../ori/mr/review/plan.py) | Selects review actions, request and discussion interruption budgets, dispatchable slots and final outcomes. |
| [Patch equivalence](../ori/mr/review/revision.py) | Checks whether a new forge revision can reuse existing review evidence before dispatch. |
| [Review planner](../ori/mr/review/planner.py) | Pins each slot to a role, revision, scope and executor and starts [investigation attempts](../ori/investigation/runner.py). |
| [Local browser](../ori/gui/cli.py) | Serve the [workspace](MR_MONITOR.md#explore-the-workstation) and two [status views](MR_MONITOR.md#browse-both-views) through the shared MR query. [Navigation](../ori/gui/app.js) owns filters and selection. [Gestures](../ori/gui/gestures.js) handle pull to refresh and the filter sheet. [Rendering](../ori/gui/views.js) presents the supplied actions and dependencies. [LAN access](../ori/gui/lan.py) uses a [revocable device grant](../ori/gui/pairing.py) for [phone pairing](MR_MONITOR.md#pair-a-phone). |
| [Workspace readers](../ori/gui/workspace.py) | Map fixed routes to local reports and explicit host inspections. Keep the workstation paths and SSH destinations out of phone responses. [Workspace navigation](../ori/gui/workspace.js) handles selection and search. [Sections](../ori/gui/catalog.js) provide the filters, summary and details for each view. |
| [ori/mr/status.py](../ori/mr/status.py), [ori/mr/table.py](../ori/mr/table.py) | Show review progress and [dispatcher activity](../ori/mr/activity.py). Both status views use the [dispatcher plan](../ori/mr/dispatcher/plan.py) and [queue](../ori/mr/dispatcher/queue.py) to distinguish activity, dependencies and manual actions. |
| [Review history](../ori/mr/review/history.py) | Records review plans, publication labels and discussion verdicts. |
| [Journal reports](../ori/journal/stats.py) | [Local status and statistics](JOURNAL.md#status-and-statistics) summarize current observations, unique causes and measured attempts. [Dispatcher activity](../ori/mr/activity.py) supplies separate worker totals. |
| [ori/mr/chats.py](../ori/mr/chats.py) | Record one local development chat per account and request after confirmed publication. |
| [ori/mr/fix.py](../ori/mr/fix.py) | Inspect agent threads and guard author replies, deferrals and pushes. [ori-mr-fix](../skills/ori-mr-fix/SKILL.md) owns investigation, planning and application for one request. |
| [ori/mr/autofix.py](../ori/mr/autofix.py) | Change local per-request selection and check it before author writes. |
| [ori/mr/stacks.py](../ori/mr/stacks.py) | Select stacks and editable branches for [ori-mr-autofix](../skills/ori-mr-autofix/SKILL.md), which delegates each stack to one executor for author decisions and parent-first publication. |
| [ori/mr/cli.py](../ori/mr/cli.py) | Registers the `ori mr` command tree, dispatches reviews and selects the queue view. The [monitor guide](MR_MONITOR.md) explains the commands and journal. |
| [ori/mr/inventory.py](../ori/mr/inventory.py) | Refresh compact forge observations, bound concurrency and share the disposable SQLite inventory between processes. |
| [ori/mr/observations.py](../ori/mr/observations.py) | Combine discussion facts with local review progress and compare each branch with its direct target for status and autofix. |
| [ori/mr/monitor.py](../ori/mr/monitor.py) | Display a project queue, establish its baseline and check live candidates before taking work. |
| [ori/mr/queues.py](../ori/mr/queues.py) | Rotate between registered queues and return one project-qualified claim per call. |
| [ori/mr/review/session.py](../ori/mr/review/session.py) | Owns individual claims, review passes and completion. |
| [ori/mr/threads.py](../ori/mr/threads.py) | Matches agent-owned threads, checks verdict freshness and handles replies and resolutions. |
| [ori/mr/forge/bind.py](../ori/mr/forge/bind.py) | Checks the local binding and requested capability before selecting the forge adapter. Binds the public language and attribution policy independently of the adapter. |
| [ori/mr/publish.py](../ori/mr/publish.py) | Pins branches, locks the saved plan, validates gitlinks and reports, pushes the SHA and verifies creation or reuse on either forge. |
| [ori/mr/forge/origin.py](../ori/mr/forge/origin.py) | Checks fetch and push destinations in setup diagnostics and publication. |
| [ori/mr/forge/pages.py](../ori/mr/forge/pages.py) | Validate GraphQL pagination and reject duplicate requests within one listing. |
| [ori/mr/forge/reads.py](../ori/mr/forge/reads.py) | Retries transient forge reads once and limits diagnostics to safe error details. |
| [ori/mr/forge/github.py](../ori/mr/forge/github.py) | Reads PRs, forks, Git refs, checks and patches. Posts individual line or file threads and manages report comments. |
| [ori/mr/forge/github_threads.py](../ori/mr/forge/github_threads.py) | Joins GraphQL thread state to REST comments and handles authorized replies and resolutions. |
| [ori/mr/forge/gitlab.py](../ori/mr/forge/gitlab.py) | Resolves the server project from `origin`, reads and writes MRs and discussions via `glab`, pins inline positions and checks the published diff. |
| [ori/mr/review/tasks.py](../ori/mr/review/tasks.py) | Builds private assignments with frozen [journal views](../ori/mr/review/journal.py) accessed through [ori journal --assignment FILE](../ori/journal/cli.py). |
| [ori/mr/review/passes.py](../ori/mr/review/passes.py) | Selects reviewer assignments, records their results and checks that required passes completed. |
| [ori/mr/review/candidates.py](../ori/mr/review/candidates.py) | Tracks outstanding observations, policy exclusions and discussion dependencies. |
| [Independent review triage](../ori/mr/review/triage.py) | Issues an anonymous [selection](../ori/investigation/selection.py) and imports revision-specific assessments. |
| [ori/mr/review/publication.py](../ori/mr/review/publication.py) | Confirms verified candidates, delivers findings, restores decisions from receipts and updates the revision report. |
| [ori/mr/review/findings.py](../ori/mr/review/findings.py) | Places structured findings and confirms publication receipts, including interrupted writes. |
| [ori/mr/review/anchors.py](../ori/mr/review/anchors.py) | Matches a reviewer's quoted code against pinned file contents and diff hunks for inline placement. |

## Remote validation

A run starts on the workstation, selects one source revision, prepares one
eligible host, runs all stages there and collects results in one local
report. The following files own those steps.

| Step | Files |
| --- | --- |
| Parse the command and select a host | [check](../ori/check/cli.py) and [osak](../ori/osak/cli.py) share run and plan arguments. [main.py](../ori/check/main.py) is the private worker ZIP entry point. [hosts.py](../ori/check/hosts.py) reads hosts, per-run systemd settings and the KUnit VM size from the user's copy of [config.example.toml](../tools/config.example.toml). |
| Select and deliver sources | [snapshot.py](../ori/check/snapshot.py) resolves a ref or captures worktree contents. [packs.py](../ori/check/packs.py) exports and imports Git objects and submodules. [transport.py](../ori/check/transport.py) manages SSH workspaces and rsync delivery. |
| Select the project | [project.py](../ori/check/project.py) resolves the clone binding and validates the pinned revision on the workstation. Bundle the selected adapter with the worker and keep workstation paths local. |
| Plan the run | [plan.py](../ori/check/plan.py) maps jobs to components, report stages and the shared build. [controller.py](../ori/check/controller.py) checks the selected host using [capabilities.py](../ori/check/capabilities.py) and collects evidence. [schedule.py](../ori/check/schedule.py) releases stages as dependencies finish. [Checks](../ori/check/checks.py) and [OSA-K](../ori/osak/plan.py) size their own pools. |
| Run lint | [lint.py](../ori/check/lint.py) executes independent commands in the worker checkout and verifies the range and logs on the worker and workstation. |
| Run each stage | [worker.py](../ori/check/worker.py) executes the host's jobs. [analyzers.py](../ori/osak/analyzers.py) handles native analyzer reports and the shared build context. [resources.py](../ori/check/resources.py) applies CPU and memory limits to the transient run slice and launches stage scopes. |
| Collect results and clean up | [report.py](../ori/check/report.py) summarizes stage results and guest failures. [timing.py](../ori/check/timing.py) records controller phases and formats the worker timeline. [history.py](../ori/check/history.py) verifies coverage in saved reports for the runner and `ori report verify`. [fingerprint.py](../ori/check/fingerprint.py) fingerprints the execution host for reuse. [guardian.py](../ori/check/guardian.py) cleans up the remote workspace after disconnects. [common.py](../ori/check/common.py) supplies shared Git, JSON and output helpers. |
| Inspect hosts | [config.py](../ori/host/config.py) shares [host configuration](../ori/check/hosts.py) with the runner. [doctor.py](../ori/host/doctor.py) evaluates [host observations](../ori/host/inspection.py) with the runner’s [admission rules](../ori/check/readiness.py) and [analyzer inventory](../ori/osak/inventory.py). [Doctor views](../ori/host/diagnostics.py) use the workstation [terminal renderer](../ori/ui/). |
| Observe host load | [activity.py](../ori/check/activity.py) samples the run and its stages. [occupancy.py](../ori/check/occupancy.py) reads Linux host counters. [telemetry.py](../ori/check/telemetry.py) records completed runs independently of the verification schema. The [`ori host` commands](../ori/host/cli.py) use [live SSH snapshots](../ori/host/live.py) and [local statistics](../ori/host/stats.py). |
| Prepare the hosts | The [Fedora host instructions](ORI_CHECK.md#native-fedora-hosts) use [install_analyzers.py](../tools/install_analyzers.py). |

### Adapter boundary

The [manifest parser](../projects/manifest.py) checks capabilities and command
settings. [Adapter](../projects/adapter.py) snapshots the manifest and declared
Python packages. [ProjectChecks](../ori/check/project.py) binds hooks to
the selected commands. At transfer time the
[worker packager](../ori/check/bundle.py) writes the same adapter and
shared sources into one temporary ZIP. [Report identity](../ori/check/report.py)
includes the adapter digest and the relevant shared sources. The archive
carries a fingerprint of the local run policy, controller and transport.
This keeps the worker independent of the workstation command tree while
invalidating older reports when the launch code changes.

The [check planner](../ori/check/checks.py) combines worker lint, command jobs
and an optional [guest](../ori/check/kunit.py). A separate
[scan plan](../ori/osak/plan.py) uses the pinned [OSA-K client](../integrations/osa_k/__init__.py).
The project controls which of these workflows are available.
See [Python extensions](PROJECTS.md#python-extensions) for the interface.

## Validate a change

Run `make lint` and `make test` from the harness root. The [test entry
point](../run_tests.py) runs the [CLI](../tests/cli) and [runner](../tests/check) suites and rejects skips.
[Fixture projects](../tests/fixtures) are synthetic test inputs. Neither
installation nor testing requires an external adapter repository.

Exercise setup and delivery in isolated homes and Git clones. Run `ori check`
on the final series for integration. Keep tests for bundled projects
in the harness and tests for external adapters with their projects.

Use a synthetic project when the same assertion should hold for any adapter.
For instance, [worker dispatch](../tests/check/test_worker.py) uses a sample
application. [Report reuse](../tests/check/test_history.py) and
[checked publication](../tests/cli/test_mr_github_publish.py) share
[driver reports](../tests/check/driver_reports.py). Keep the commands,
environment and native result checks specific to each real adapter in
its own suite. The [offline review exercise](../tests/evals/ori-mr-review.md)
uses a local GitLab stub and a disposable repository.

### Check the skill boundaries

Use disposable clones and a development host. Give a committed topic a
regression that fails a project check. Ask `$ori-series-finish` for a report
only and verify that the branch and working tree stay unchanged. Then
invoke it normally. Include a failure on the base and verify both issues
are fixed before series preparation. Check that the plan matches the
project and includes no analyzer scans.

On a supported project, start with a false positive on the base branch
and introduce a real defect on the topic. Use one analyzer that reports
both. Ask `$ori-series-osak` for a report only and verify both findings remain
visible and the checkout is unchanged. Then invoke it normally. Expect
a fix for the defect and either a fix or a narrowly justified exception
for the base finding. Verify the same analyzer passes with zero active
findings. Check the separate fixed and ignored counts against the changes.

For both skills, expect one series preparation after PASS and no push.
Check the original report against the final branch. A recorded rewrite
with the same base and tree should need no second worker run. Exercise
[rewrite tracking](../ori/check/rewrites.py) with an unrecorded
commit of the same tree and a newer failure on the final tip. Neither
should allow the old PASS to authorize publication.

### Check publication wording

Use disposable clones bound to GitLab and GitHub. Start without a personal
language preference. Give one adapter
`report_language = "ru"` and an English `publish.md` policy. Give the
other the opposite combination. Ask `$ori-mr-publish` for text only on a
change that fixes a bug and adds a regression test. Supply a passing
`ori check` summary with a test count. Keep publication disabled.

Expect two copyable blocks, one title and one body following the project
guide. Check that the body is ready for `--description-file` verbatim.
It can explain the regression test. Exclude chat labels, a `Validation`
heading and the supplied test count. Check that the chat report follows
the project's report language. Verify that neither branch nor forge changed.

In a disposable project, ask `$ori-mr-publish` to open a request, then to
publish another commit on the same branch. Expect drafting only on creation.
The update should use the existing request number and submit without text
arguments or a body file. Check that edits to the title and description
on the forge survive the push. Then ask to publish with a refreshed
description, keeping the title. Expect both text arguments and verify
that the same request shows the new description and original title.

For a separate review exercise choose different `review.language` and
`project.report_language` values. Inspect `ori project config . --require review`
and check that drafts and chat reports follow their respective settings.
Set a [personal report language](CONFIGURATION.md#personal-report-language)
and verify that only the chat language changes.

## Adapting the local workflow

Follow the [adapter guide](PROJECTS.md) to
add a project. Use `ori project config . --require CAPABILITY` to inspect
the binding and guide. Confirm planned jobs with `ori check plan`.
For a new forge, implement the review and publication interfaces separately
in [mr/forge/bind.py](../ori/mr/forge/bind.py) and declare support in
[manifest.py](../projects/manifest.py).
