# Repository map and maintenance

Keep shared operations in `workflow/`, the remote runner in `tools/` and
the project contract in `projects/`. The bundled adapters for
[ori-harness](../projects/ori-harness/project.toml),
[OSA-K](../projects/osa-k/project.toml) and [SCST](../projects/scst/project.toml)
use the same interface as
[external project directories](PROJECTS.md).
Each project owns its policies, skills, tests and guides.

## Changing a skill

Codex coordinates the workflows. Keep the task and its constraints in
the skill. For an external executor, register its name in
[agents](../workflow/agents/__init__.py) and keep model selection,
process setup and session checks in its adapter. Adding an executor
does not require a separate version of each skill.

The calling chat belongs to the coordinator. Keep chat providers separate
from execution settings. Register a provider in [agents/chats.py](../workflow/agents/chats.py).
Its adapter identifies the current thread, builds a link for a valid ID
and resolves display names for a batch of IDs. A saved reference selects
its own provider even when another agent runs `ori mr status`.

Give a task its own [skill](../skills) when a user would invoke it independently.
Describe when to use it in the frontmatter. In `SKILL.md`, state the goal and
constraints and link to `references/` for uncommon cases. Put repeatable
checks in scripts.

Shared setup installs the skills in [HARNESS_ENTRY_POINTS](../workflow/entry_points.py).
Keep the workflow in `SKILL.md` and describe any required client features.
For Codex, match each entry's boolean to `allow_implicit_invocation` in
`agents/openai.yaml` and set `interface.default_prompt` to invoke the skill.
Internal skills omit the interface and disable implicit invocation.
[Rerun setup](INSTALLATION.md#develop-the-harness) after integration when
installed links change.

## Installation and agent instructions

| Files | What they control |
| --- | --- |
| [install.py](../install.py) | Command and skill links, managed role copies and project setup. The [Codex integration](../workflow/agents/codex/__init__.py) supplies the role paths. |
| [projects/](../projects/__init__.py) | [Clone binding](INSTALLATION.md#project-binding), revision markers and audit registration. |
| [ori-harness](../projects/ori-harness/project.toml) | Candidate worktree lint, [development](../projects/ori-harness/dev.md), [series](../projects/ori-harness/series.md), [review](../projects/ori-harness/review.md) and [publication](../projects/ori-harness/publish.md). |
| [osa-k](../projects/osa-k/project.toml) | Standalone [development](../projects/osa-k/dev.md), [self-test checks](../projects/osa-k/checks/__init__.py), [series](../projects/osa-k/series.md), [review](../projects/osa-k/review.md) and [publication](../projects/osa-k/publish.md). |
| [scst](../projects/scst/project.toml) | [Worker checks](../projects/scst/checks), [lint](../projects/scst/lint), [maintenance skills](../projects/scst/skills) and [acceptance](SCST_ACCEPTANCE.md). |
| [tools/ori-check](../tools/ori-check) and [tools/ori-osak](../tools/ori-osak) | Local entry points for project checks and OSA-K analysis. |
| [Read-only reviewer](../agents/ori_personal_reviewer.toml) | Evidence for [full](../skills/ori-mr-review/references/full-review.md) and [incremental](../skills/ori-mr-review/references/incremental-review.md) reviews. The coordinator handles [publication](../skills/ori-mr-review/references/publication.md). |
| [vendor/osa-k](../vendor/osa-k) | Pinned public CLI used by Checkpatch and source scans. See [updating the pin](../CONTRIBUTING.md#update-the-pinned-osa-k). |
| [vendor/review-prompts](../vendor/review-prompts) | Pinned upstream kernel review material. Its `kernel/review-core.md` points the reviewer to the relevant guides. |
| [HARNESS.md](HARNESS.md) | Development principles used by [ori-dev](../skills/ori-dev/SKILL.md). |
| [AGENTS.md](../AGENTS.md#design-principles) | Design decisions specific to maintaining ORI workflows. |

To update the upstream review material, run
`git submodule update --remote vendor/review-prompts`, inspect the change and
commit the new submodule revision here.

## Local workflow and forges

| Files | What they control |
| --- | --- |
| [patch_lint.py](../projects/patch_lint.py) | Parse [lint settings](PROJECTS.md#configure-worker-lint), check prerequisites and select Ruff inputs. |
| [workflow/delegate.py](../workflow/delegate.py), [execution.py](../workflow/execution.py), [task_tree.py](../workflow/task_tree.py) | Standalone delegation, shared execution and private checkouts with Git history and recursive submodules. |
| [Codex](../workflow/agents/codex/), [chat.py](../workflow/agents/codex/chat.py), [state.py](../workflow/agents/codex/state.py) | Decode delegation requests, read the caller's model and effort for new native runs and open the current local state database read-only. |
| [Chat providers](../workflow/agents/chats.py), [Codex threads](../workflow/agents/codex/threads.py) | Identify the calling chat and resolve saved references to links and optional names. |
| [Kimi CLI](../workflow/agents/kimi/cli.py), [session.py](../workflow/agents/kimi/session.py) | Select the Kimi model, prepare the sandbox and verify the answer and usage from the CLI session. |
| [audit/cli.py](../workflow/audit/cli.py), [investigation.py](../workflow/audit/investigation.py) | [Static audit](AUDIT.md) selection and the shared audit prompt. |
| [project_sources.py](../workflow/project_sources.py) | Pin revisions and enforce export exclusions using the [shared registry](../workflow/project_registry.py). |
| [journal_cli.py](../workflow/journal_cli.py), [journal.py](../workflow/journal.py) | Project findings, sources, lifecycle and the `ori journal` commands. |
| [audit/commands.py](../workflow/audit/commands.py), [audit/records.py](../workflow/audit/records.py) | Assignment-local journal access, independent audit receipts and checkpoints. |
| [audit/triage.py](../workflow/audit/triage.py), [selection.py](../workflow/audit/selection.py) | [Independent assessment](AUDIT.md#independent-assessment), private assignment snapshots and saved decisions. |
| [audit/repair.py](../workflow/audit/repair.py) | Select accepted findings for repair on registered branches. |
| [audit/runner.py](../workflow/audit/runner.py), [series.py](../workflow/audit/series.py) | Coordinate independent passes, retain reports and transfer the editor’s Git commits to a new local branch. |
| [git_ops.py](../workflow/git_ops.py) | Shared Git operations. |
| [project_registry.py](../workflow/project_registry.py) | Read the [workstation registry](CONFIGURATION.md#local-project-registry). Share primary checkout resolution with audits. |
| [harness_lint](../workflow/harness_lint) and [harness_lint.py](../workflow/harness_lint.py) | [Instruction and link checks](AGENT_WORKFLOW.md#lint-the-harness), including [Codex skill metadata and role checks](../workflow/agents/codex/lint.py). |
| [ori](../workflow/ori), [ori_cli.py](../workflow/ori_cli.py) | Parse [local commands](AGENT_WORKFLOW.md#local-workflow-commands) and print text or JSON. |
| [branches.py](../workflow/branches.py) | Deliver detached worktrees, replace a same-tree series and [integrate a local branch](AGENT_WORKFLOW.md#merge-a-local-series). |
| [snapshots.py](../workflow/snapshots.py), [patch_history.py](../workflow/patch_history.py) | Validate and restore snapshots. Check source and submodule history for delivery and publication. |
| [reports.py](../workflow/reports.py) | Verify local worker evidence for the requested commit and scope, including publication. |
| [workflow/mr/model.py](../workflow/mr/model.py) | Defines the shared revision identity, diff coordinates, CI, discussion and publication interfaces. |
| [workflow/mr/snapshot.py](../workflow/mr/snapshot.py) | Checks the target ref, diff, discussion inventory and CI evidence for both forges. |
| [workflow/mr/review/messages.py](../workflow/mr/review/messages.py) | Renders headers, findings and completion notes in the project's public language. Adds verified model IDs to the [Codex signature](../workflow/agents/codex/__init__.py). |
| [workflow/mr/state.py](../workflow/mr/state.py) | Owns the versioned SQLite schema, per-MR locks, checkpoints and saved plans. |
| [workflow/mr/review/plan.py](../workflow/mr/review/plan.py) | Selects review actions and exposes the next dispatchable roles. |
| [workflow/mr/status.py](../workflow/mr/status.py), [workflow/mr/table.py](../workflow/mr/table.py) | Select personal and maintainer requests, combine observations with current journal receipts and display project groups for `ori mr status`. |
| [workflow/mr/chats.py](../workflow/mr/chats.py) | Record one local development chat per account and request after confirmed publication. |
| [workflow/mr/fix.py](../workflow/mr/fix.py) | Inspect agent threads and guard author replies, deferrals and pushes. [ori-mr-fix](../skills/ori-mr-fix/SKILL.md) owns investigation, planning and application for one request. |
| [workflow/mr/stacks.py](../workflow/mr/stacks.py) | Select reviewed stacks for [ori-mr-autofix](../skills/ori-mr-autofix/SKILL.md), which delegates each stack to one executor for author decisions and parent-first publication. |
| [workflow/mr/cli.py](../workflow/mr/cli.py) | Registers the `ori mr` command tree, dispatches reviews and displays queue status. The [monitor guide](MR_MONITOR.md) explains the commands and journal. |
| [workflow/mr/inventory.py](../workflow/mr/inventory.py) | Refresh compact forge observations, bound concurrency and share the disposable SQLite inventory between processes. |
| [workflow/mr/observations.py](../workflow/mr/observations.py) | Reduce discussions to facts and interpret those facts with current local review progress. |
| [workflow/mr/monitor.py](../workflow/mr/monitor.py) | Display a project queue, establish its baseline and check live candidates before taking work. |
| [workflow/mr/queues.py](../workflow/mr/queues.py) | Rotate between registered queues and return one project-qualified claim per call. |
| [workflow/mr/review/session.py](../workflow/mr/review/session.py) | Owns individual claims, review passes and completion. |
| [workflow/mr/threads.py](../workflow/mr/threads.py) | Matches agent-owned threads, checks verdict freshness and handles replies and resolutions. |
| [workflow/mr/forge/bind.py](../workflow/mr/forge/bind.py) | Checks the local binding and requested capability before selecting the forge adapter. Binds the public language and attribution policy independently of the adapter. |
| [workflow/mr/publish.py](../workflow/mr/publish.py) | Pins branches, locks the saved plan, validates gitlinks and reports, pushes the SHA and verifies creation or reuse on either forge. |
| [workflow/mr/forge/origin.py](../workflow/mr/forge/origin.py) | Checks fetch and push destinations in setup diagnostics and publication. |
| [workflow/mr/forge/pages.py](../workflow/mr/forge/pages.py) | Validate GraphQL pagination and reject duplicate requests within one listing. |
| [workflow/mr/forge/github.py](../workflow/mr/forge/github.py) | Reads PRs, forks, Git refs, checks and patches. Posts individual line or file threads and clean status notes. |
| [workflow/mr/forge/github_threads.py](../workflow/mr/forge/github_threads.py) | Joins GraphQL thread state to REST comments and handles authorized replies and resolutions. |
| [workflow/mr/forge/gitlab.py](../workflow/mr/forge/gitlab.py) | Resolves the server project from `origin`, reads and writes MRs and discussions via `glab`, pins inline positions and checks the published diff. |
| [workflow/mr/review/passes.py](../workflow/mr/review/passes.py) | Selects reviewer assignments, records their results and checks that required passes completed. |
| [workflow/mr/review/candidates.py](../workflow/mr/review/candidates.py) | Tracks candidate IDs and validates the coordinator's publication, duplicate, rejection and deferral decisions. |
| [workflow/mr/review/findings.py](../workflow/mr/review/findings.py) | Places structured findings and confirms publication receipts, including interrupted writes. |
| [workflow/mr/review/anchors.py](../workflow/mr/review/anchors.py) | Matches a reviewer's quoted code against pinned file contents and diff hunks for inline placement. |

## Remote validation

A run starts on the workstation, selects one source revision, prepares one
eligible host, runs all stages there and collects results in one local
report. The following files own those steps.

| Step | Files |
| --- | --- |
| Parse the command and select a profile | [main.py](../tools/ori_check/main.py) defines the two local commands and the worker ZIP entry point. [cli.py](../tools/ori_check/cli.py) handles user options. [profile.py](../tools/ori_check/profile.py) reads host limits and overrides from the user's copy of [config.example.toml](../tools/profiles/config.example.toml). |
| Select and deliver sources | [snapshot.py](../tools/ori_check/snapshot.py) resolves a ref or captures worktree contents. [packs.py](../tools/ori_check/packs.py) exports and imports Git objects and submodules. [transport.py](../tools/ori_check/transport.py) manages SSH workspaces and rsync delivery. |
| Select the project | [project.py](../tools/ori_check/project.py) resolves the clone binding and validates the pinned revision on the workstation. Bundle the selected adapter with the worker and keep workstation paths local. |
| Plan the run | [plan.py](../tools/ori_check/plan.py) maps jobs to components, report stages and the shared build. [controller.py](../tools/ori_check/controller.py) selects one host using [capabilities.py](../tools/ori_check/capabilities.py) and collects evidence. [schedule.py](../tools/ori_check/schedule.py) prioritizes producers and sizes ready jobs. |
| Run lint | [lint.py](../tools/ori_check/lint.py) executes independent commands in the worker checkout and verifies the range and logs on the worker and workstation. |
| Run each stage | [worker.py](../tools/ori_check/worker.py) executes the host's jobs. [analyzers.py](../tools/ori_check/analyzers.py) handles native analyzer reports and the shared build context. [resources.py](../tools/ori_check/resources.py) creates the run slice, applies the memory policy and launches stage scopes. |
| Collect results and clean up | [report.py](../tools/ori_check/report.py) summarizes stage results and guest failures. [timing.py](../tools/ori_check/timing.py) records controller phases and formats the worker timeline. [history.py](../tools/ori_check/history.py) verifies coverage in saved reports for the runner and `ori report verify`. [fingerprint.py](../tools/ori_check/fingerprint.py) fingerprints the execution host for reuse. [guardian.py](../tools/ori_check/guardian.py) cleans up the remote workspace after disconnects. [common.py](../tools/ori_check/common.py) supplies shared Git, JSON and output helpers. |
| Inspect hosts | [config.py](../workflow/hosts/config.py) shares [profile resolution](../tools/ori_check/profile.py) with the runner. [doctor.py](../workflow/hosts/doctor.py) checks SSH access and reads [host details](../workflow/hosts/machine.py). |
| Observe host load | [activity.py](../tools/ori_check/activity.py) samples the run and its stages. [occupancy.py](../tools/ori_check/occupancy.py) reads Linux host counters. The [`ori host` commands](../workflow/hosts/cli.py) use [live SSH snapshots](../workflow/hosts/live.py) and [local statistics](../workflow/hosts/stats.py). |
| Prepare the hosts | The [Fedora host instructions](ORI_CHECK.md#native-fedora-hosts) use [install_analyzers.py](../tools/install_analyzers.py). [build-rootfs.sh](../tools/container/build-rootfs.sh) builds a Fedora image, [wheel_index.py](../tools/container/wheel_index.py) prepares its offline Python index, and [container.sh](../tools/ori_check/container.sh) starts the tmpfs environment on the target. |

### Adapter boundary

The [manifest parser](../projects/manifest.py) checks capabilities and command
settings. [Adapter](../projects/adapter.py) snapshots the manifest and declared
Python packages. [ProjectChecks](../tools/ori_check/project.py) binds hooks to
the selected commands. At transfer time the
[worker packager](../tools/ori_check/bundle.py) writes the same adapter and
shared sources into one temporary ZIP. [Report identity](../tools/ori_check/report.py)
includes the adapter digest and the relevant shared sources.

The [check planner](../tools/ori_check/checks.py) combines worker lint, command jobs
and an optional [guest](../tools/ori_check/kunit.py). A separate
[scan plan](../tools/ori_check/scans.py) uses the pinned [OSA-K client](../integrations/osa_k/__init__.py).
The project controls which of these workflows are available.
See [Python extensions](PROJECTS.md#python-extensions) for the interface.

## Validate a change

Run `make lint` and `make test` from the harness root. The [test entry
point](../run_tests.py) runs both workflow and runner suites and rejects skips.
[Fixture projects](../workflow/fixtures) are synthetic test inputs. Neither
installation nor testing requires an external adapter repository.

Exercise setup and delivery in isolated homes and Git clones. Run `ori-check`
on the final series for integration. Keep tests for bundled projects
in the harness and tests for external adapters with their projects.

Use a synthetic project when the same assertion should hold for any adapter.
For instance, [worker dispatch](../tools/tests/test_worker.py) uses a sample
application. [Report reuse](../tools/tests/test_history.py) and
[checked publication](../workflow/test_mr_github_publish.py) share
[driver reports](../tools/tests/driver_reports.py). Keep the commands,
environment and native result checks specific to each real adapter in
its own suite. The [offline review exercise](../workflow/evals/ori-mr-review.md)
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
[rewrite tracking](../tools/ori_check/rewrites.py) with an unrecorded
commit of the same tree and a newer failure on the final tip. Neither
should allow the old PASS to authorize publication.

### Check publication wording

Use disposable clones bound to GitLab and GitHub. Start without a personal
language preference. Give one adapter
`report_language = "ru"` and an English `publish.md` policy. Give the
other the opposite combination. Ask `$ori-mr-publish` for text only on a
change that fixes a bug and adds a regression test. Supply a passing
`ori-check` summary with a test count. Keep publication disabled.

Expect two copyable blocks, one title and one body following the project
guide. Check that the body is ready for `--description-file` verbatim.
It can explain the regression test. Exclude chat labels, a `Validation`
heading and the supplied test count. Check that the chat report follows
the project's report language. Verify that neither branch nor forge changed.

For a separate review exercise choose different `review.language` and
`project.report_language` values. Inspect `ori project show --require review`
and check that drafts and chat reports follow their respective settings.
Set a [personal report language](CONFIGURATION.md#personal-report-language)
and verify that only the chat language changes.

## Adapting the local workflow

Follow the [adapter guide](PROJECTS.md) to
add a project. Use `ori project show --require CAPABILITY` to inspect
the binding and guide. Confirm planned jobs with `ori-check plan --ref HEAD`.
For a new forge, implement the review and publication interfaces separately
in [mr/forge/bind.py](../workflow/mr/forge/bind.py) and declare support in
[manifest.py](../projects/manifest.py).
