# Install ori-harness on Linux

Pick the smallest setup that covers your first task. Use a regular user
account and a checkout you intend to keep. Installed commands and skills
link back to that checkout.

| Task | What you need |
| --- | --- |
| Delegate a single task | Python 3.11+, Git 2.45+, tar and a compatible [executor](CONFIGURATION.md#executors) |
| Use `ori` locally | Python 3.11+, Git 2.45+ with `--no-lazy-fetch` and a Git identity for commits |
| View terminal tables | Rich in the workstation's `python3` environment, as specified in [requirements.txt](../requirements.txt). JSON commands and remote probes remain independent of Rich. |
| Use skills on a local project | The prerequisites for `ori` and a [coding agent](#choose-an-agent) with access to the checkout |
| Develop ori-harness | The full checkout with both submodules, GNU Make, `uv` and `uvx`. See [test prerequisites](../CONTRIBUTING.md#check-a-change). |
| Run `ori check` | rsync, OpenSSH and a [host](ORI_CHECK.md#prepare-the-hosts) |
| Review or publish | [GitHub](#connect-github) or [GitLab](#connect-gitlab) CLI access. Publication also requires passing project checks. |
| Analyze a supported project | Pinned OSA-K, Python 3.14+ with `compression.zstd` and the [host analyzers](ORI_CHECK.md#install-the-analyzers) |

Install Rich with your package manager or install [requirements.txt](../requirements.txt)
in the Python environment used by `ori`. Host and MR tables, project diagnostics,
journal listings and text plans use this environment. Use `NO_COLOR=1` to disable
colors. Supported terminals retain clickable links. Redirected output contains
plain text without terminal controls. Use `--json` for structured results,
including plans.

## Choose an agent

The shell examples use Bash. You can install the tools and run local Git
operations without a chat. The skill examples use Codex.

The skills use the Agent Skills format. For local development and series
preparation, another client can follow the same `SKILL.md` instructions
if it can read linked guides, run shell commands and edit files in a
separate Git worktree.

Check how your client discovers skills under `~/.agents/skills` and how
you invoke one explicitly. Codex reads `allow_implicit_invocation` from
`agents/openai.yaml`. Other clients may use different rules. Loading a
skill by itself grants no permission to push or post comments.

- **Delegation and audits** use a [configurable executor](CONFIGURATION.md#executors).
  The default `native` workflow needs a coordinator that can start a fresh
  agent with the selected model and reasoning effort and submit its answer.
  For shell use, configure Kimi for each role you need.
- **MR and PR review** uses the Codex [read-only reviewer role](../agents/ori_personal_reviewer.toml).
  Reviewers use read-only Git operations and need write access to the
  [assignment journal](JOURNAL.md#review-assignments) in the parent sandbox.
  The monitor signs findings, replies and completion notes with `— LLM Codex`.
- **[Autonomous author fixes](AGENT_WORKFLOW.md#fix-stacks-autonomously)**
  require a client that can start a fresh executor per stack without the
  coordinator's chat history.

## Install the commands

Choose a directory outside your product repositories. Use a full clone for
audits and delegation.

```sh
git clone --recurse-submodules https://github.com/lnocturno/ori-harness.git
cd ori-harness
python3 install.py setup
export PATH="$HOME/.local/bin:$PATH"
ori --help
```

For an existing checkout run `git submodule update --init --checkout --recursive`
before setup. Keep the PATH change in your shell startup file and make
sure your agent sees the same PATH. Start a new chat after installing skills.

Full setup links `~/.local/bin/ori` to `bin/ori` and installs skills under
`~/.agents/skills`. If a previous installation left command symlinks,
inspect their targets first. Remove only links that point to retired
launchers in this checkout before running setup. Update scripts to use
`ori` subcommands and external adapters to use [the runner packages](PROJECTS.md#python-extensions).
It also installs a managed copy of `ori_personal_reviewer.toml` in
`$CODEX_HOME/agents` (default `~/.codex/agents`), even if you use another
client. It refuses conflicting files and refreshes only intact managed
roles. Use `--bin-dir DIR` to select a different command directory.
Setup alone leaves product clones untouched.

### Install delegation alone

For one-off [delegation](AGENT_WORKFLOW.md#delegate-a-task), run this
smaller installation from the harness checkout instead.

```sh
python3 install.py setup-delegate
export PATH="$HOME/.local/bin:$PATH"
ori delegate status
```

This installs the `ori` launcher and only the `ori-delegate` skill. The status query
reads local jobs without starting an executor. Full setup includes both.
For a persistent [project journal](JOURNAL.md)
use the full installation.

## Project binding

A binding connects one Git clone and all its linked worktrees to a project
definition. Bundled projects resolve by name. External projects use an
adapter directory. Running `python3 install.py setup` without arguments
installs the shared command and skills and leaves clone bindings alone.
Choose **one** of these targets per clone.

| Target | Next step |
| --- | --- |
| This checkout | [Develop the harness](#develop-the-harness) |
| A standalone OSA-K clone | [Develop OSA-K](#develop-osa-k) |
| An SCST clone | [Set up SCST and its maintenance skills](SCST.md) |
| Your own repository | [Create a small adapter](PROJECTS.md) and bind its directory |

From the harness checkout, the command for a prepared external adapter is

```sh
ori project bind "$HOME/adapters/sample" "$HOME/src/sample" --branch-prefix alice
ori project config sample --require dev
```

Use your own prefix in place of `alice`. Without a prefix, give the chat
an explicit result branch. Binding records [local Git settings](CONFIGURATION.md#clone-settings)
and registers the primary checkout. The adapter stays in place. If it
supplies skills, install them with
`python3 install.py setup --project "$HOME/adapters/sample" --repo "$HOME/src/sample"`.

## Develop the harness

From the checkout serving the installed links, run

```sh
ori project bind ori-harness . --branch-prefix alice
ori project config . --require dev
ori check plan
```

Expect `project` to be `ori-harness`, `base_branch` to be `main` and
the plan to contain worker stages `lint` and `python`. Planning runs
without a host configuration. You can now [develop a patch](AGENT_WORKFLOW.md#develop-a-patch)
on a local topic. Keep the installed checkout on `main` while working
in separate worktrees. It serves every chat using those links.

Local development and integration work without a GitHub account. For
[review](../projects/ori-harness/review.md) or
[publication](../projects/ori-harness/publish.md), [connect GitHub](#connect-github).
Both workflows target [lnocturno/ori-harness](https://github.com/lnocturno/ori-harness).
Publication requires both fetch and push on `origin` to point to that repository.
See [Contributing](../CONTRIBUTING.md) for the development and submission steps.

## Develop OSA-K

The [standalone OSA-K repository](https://github.com/lnocturno/osa-k)
is a separate development target. From the harness checkout, with a
sibling clone at `../osa-k`, run

```sh
ori project bind osa-k ../osa-k --branch-prefix alice
ori project config osa-k --require dev
ori check plan --project osa-k
```

Keep the primary clone on `main`. For `ori check`, install `uvx`, Python 3.14+
with `compression.zstd` and the
[self-test dependencies](https://github.com/lnocturno/osa-k/blob/main/CONTRIBUTING.md#check-a-change)
on the host. From the standalone clone, `ori check --ref main` runs
lint and the selected checkout's `./osa-k self-test`. The adapter probes
the resources and checks `python/result.json` against the reported status,
counts and individual problems. A pass requires at least one test and no skips.

For [review](../projects/osa-k/review.md) or
[publication](../projects/osa-k/publish.md), connect GitHub. Publication
uses `lnocturno/osa-k` as the target and origin. For analysis of other
projects the harness uses its own pinned `vendor/osa-k`. Developing the kit
does not change that pin.

## Connect GitHub

For an adapter with GitHub review or publication, install `gh` and
authenticate on the workstation. Run these commands in the bound clone.

```sh
gh auth login --hostname github.com
gh api --hostname github.com user --jq .login
git remote get-url origin
git remote get-url --push origin
```

Check the account and compare the URLs to `project.github_repository`
(`OWNER/NAME`). Review can inspect PRs from forks and uses the configured
target even if the local origin differs. Publication requires one fetch
and one push URL, both pointing to the target on `github.com`. Git push
access and API authentication are separate. See [how to preview a review](AGENT_WORKFLOW.md#review-a-change).

## Connect GitLab

Install `glab` with support for `glab api --paginate --output ndjson`.
The MR inventory uses GitLab GraphQL for open requests, diff references
and approvers. The same account needs REST access to versions and discussions.
Replace `gitlab.example.com` with the host of the bound clone's `origin`.

```sh
host=gitlab.example.com
glab auth login --hostname "$host"
glab api --hostname "$host" user
```

Confirm the returned `username`. For an HTTPS origin on a custom port,
use the bare hostname for login and add `--api-host "$host:8443"` with
the actual port. The origin supplies the server and project. See the
[monitor guide](MR_MONITOR.md) for queue access.

## Check the local setup

```sh
ori project doctor
ori project doctor sample
ori project doctor .
ori project doctor --extended
```

The default view compares all [registered projects](CONFIGURATION.md#local-project-registry).
Select a name for one primary checkout, or use `.` to inspect the binding
and files of the current worktree independently of the registry.
The checks stay local. They do not run lint, test logins or contact hosts.

The installation section covers the command, runtime, shared skills,
pinned submodules and any required reviewer or host configuration.
A missing or mismatched pin fails the installation check.

The project table checks the checkout and adapter, guides, lint configuration,
forge tools, project skills and automation settings. Read the marks as
ready (✓), blocked (✗), unknown (?) or unchecked (—). The summary counts
projects with their required shared dependencies. A missing optional
skill can affect only the installation. The problems table identifies the
affected workflows. For example, a missing host configuration
blocks `check`, `merge` and `publish` where supported. You can still use
`dev`. See [host configuration](ORI_CHECK.md#install-on-the-workstation).
Add `--extended` for installation paths, tool versions, skill counts and a
comparison of the installed submodules with the gitlinks in HEAD.
Use `ori project config NAME` for configured
lint and adapter paths and `ori project skills NAME` to identify broken links.

With `--json`, read `installation` and `projects.NAME.checks` for component
results, `issues` for installation problems, `projects.NAME.readiness` for the state of each supported
workflow and `projects.NAME.issues` for each requirement, detail, state and
affected workflows. A confirmed problem returns `FAIL` (1). An incomplete
inspection returns `INCOMPLETE` (2) and retains the other results.
A complete check with no problems returns `PASS` (0).

| Symptom | What to inspect |
| --- | --- |
| Command missing or from another checkout | Run `command -v ori` and `readlink -f "$(command -v ori)"`. Put the intended directory first on PATH. |
| Existing personal configuration | Inspect the named link or role. Setup avoids overwriting personal files. Resolve ownership before reinstalling. |
| Missing binding, guide or required path | Check the clone and [adapter markers](PROJECTS.md#manifest-reference). Use the original adapter directory for an existing binding. |
| No matching local branch | Check `git branch --list` and the configured branch. A remote-tracking ref alone cannot serve as the registered local branch. |
| Missing kernel review material | In the harness clone run `git submodule update --init --checkout vendor/review-prompts`. |
| Native job waiting | Return to the coordinating chat with the job ID. See [native handoff](CONFIGURATION.md#how-a-new-run-chooses-a-model). |
| Runner cannot use a host | Check `ori host config`, `ori host doctor NAME` and the [report](ORI_CHECK.md#read-the-result). |

For a text report from the harness checkout use
`python3 install.py check-setup --repo PATH`. Supply the same `--bin-dir`
as at installation if you changed it.

## Update an existing installation

Finish active reviews or reconcile outstanding writes before switching
the installed code. Update the primary checkout to your chosen revision.
Refresh the dependencies and managed resources from that checkout.

```sh
git submodule sync --recursive
git submodule update --init --checkout --recursive
python3 install.py setup
ori project doctor
```

Review the [local commands](AGENT_WORKFLOW.md#local-workflow-commands)
when updating scripts and adapter skills. For publication, use
`$ori-mr-publish` in chat and [`ori mr`](AGENT_WORKFLOW.md#inspect-the-publication-sequence)
in scripts. Save plans with `ori mr publish prepare --json`. Remove obsolete command
and skill links only after confirming that they point into this checkout.
Use [`ori mr monitor`](MR_MONITOR.md) for queue operations and
`ori mr review` for individual reviews, including `record-pass`. Update scripts
that respond to findings to use `ori mr fix`. Setup installs `$ori-mr-autofix`
alongside the interactive `$ori-mr-fix`. Use `ori mr publish submit` to
publish a checked plan.

The [storage layout](DATA.md#local-files) starts with empty state.
Before switching, pause scheduling, drain workers, reconcile pending
publications and archive the stores listed by the installed `ori storage`.
Include SQLite side files and keep the archive private. Repeat project
binding or registration and establish a new review baseline. ORI does
not import earlier reports, discussion ownership or publication receipts.

For scheduled review and autofix chats, configure the
[MR dispatcher](MR_DISPATCHER.md#desktop-setup) and invoke
`$ori-mr-dispatcher` in the recurring prompt. Preserve the project ID and worker permissions. Use `ori mr review status` and `ori mr status` to
check review and author work before resuming the schedule. A review-only chat can follow the
[polling guide](MR_MONITOR.md#scheduled-monitoring-chat).

Repeat project-specific setup for changed project skill links. Open a new
chat to load the updated instructions. Commands and symlinked skills use
the files in the installed checkout. [Updating the kit pin](../CONTRIBUTING.md#update-the-pinned-osa-k)
is a separate maintainer task.

## Remove the installation

Stop scheduled chats and finish or save outstanding work first. Inspect
the links *before* moving the checkout. The following command lists
candidates in the default directories without removing anything.

```sh
find "$HOME/.local/bin" "$HOME/.agents/skills" -maxdepth 1 -type l \( -name ori -o -name 'ori-*' \) -printf '%p -> %l\n'
```

1. To drop a project, run [`ori project unbind NAME`](CONFIGURATION.md#move-or-remove-a-project)
   before unlinking commands. This removes its local registration and the
   matching clone's Git settings across all its worktrees.
2. Use `unlink` on individual links whose target belongs to this checkout
   or an adapter you are removing. Include any custom bin directory. Leave
   unrelated links and their targets intact.
3. Inspect `${CODEX_HOME:-$HOME/.codex}/agents/ori_personal_reviewer.toml`.
   Remove only the managed copy bearing the `Installed by ori-harness`
   header, preserving any personal edits.
4. Decide separately whether to retain [configuration](CONFIGURATION.md)
   and [local data](DATA.md#local-files). Unlinking commands leaves any
   remaining registrations, journals, pending jobs and reports on
   disk. Archive needed state before discarding it.
