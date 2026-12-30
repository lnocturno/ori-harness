# ori-harness

Agent skills and command-line tools for taking a change from a local Git
branch through testing, publication and review on GitHub or GitLab.

Give each chat its own task. One can implement a fix in a separate
worktree while another reviews a pull request. You keep working in the
original checkout. When you are ready to publish, the harness checks the
exact commits you intend to push and records the result.

- **Prepare reviewable commits.** Reorganize a topic while verifying that
  its final Git tree stays identical.
- **Check a specific revision.** Run lint, builds and tests on one
  host. Reuse a verified result when the inputs still match.
- **Follow a review across pushes.** Track findings, recheck fixes and
  pick up changed discussions without repeating completed work.
- **Investigate a question over time.** Keep findings and independent
  assessments in a local journal. Request repair branches when you choose.

## Quick start

Use Linux, Python 3.11+ and Git 2.45+. Configure your Git identity for
commits. Start in a [full clone](doc/INSTALLATION.md#install-the-commands)
of this repository. Keep the clone in place because the installed
commands and skills link to it.

```sh
git submodule update --init --checkout --recursive
python3 install.py setup
export PATH="$HOME/.local/bin:$PATH"
ori project bind ori-harness . --branch-prefix alice
ori project config . --require dev
ori check plan
```

Replace `alice` with your preferred branch prefix. The last two commands
should identify `ori-harness` on `main` and list the `lint` and
`python` worker stages. This preview needs no agent, worker, forge
account or external adapter.

Use `ori --help` to explore [local commands](doc/AGENT_WORKFLOW.md#local-workflow-commands).
Run [`ori project config`](doc/CONFIGURATION.md#local-project-registry) for paths
and automation settings. Add a name for one primary checkout or `.` for this
worktree. The same selection works with `ori project skills` and
[`ori project doctor`](doc/INSTALLATION.md#check-the-local-setup).
Use [`ori host stats --runs`](doc/ORI_CHECK.md#compare-runs-over-time) for
check history and [`ori storage`](doc/DATA.md#local-files) for disk usage.
Each command accepts `--json`.

Open this checkout in your coding agent. Codex is the primary client
and the examples use its `$ori-…` syntax. For other clients, check the
[skill requirements](doc/INSTALLATION.md#choose-an-agent).

For a first local change, try

```text
$ori-dev Add an example of checking a tag to the remote checks guide.
Deliver it on alice/check-tag.
```

Inspect `git diff main...alice/check-tag`. The skill writes commits and
any needed test coverage. Running checks is a separate step. To use your
own repository, follow [the sample project](doc/PROJECTS.md) instead of
binding it as `ori-harness`.

## Choose a workflow

```mermaid
flowchart LR
    D[Develop] --> P[Project checks]
    P -->|Fail| C[Append repairs] --> P
    P -->|Pass| S[Prepare series]
    S --> M[Local merge]
    S --> F[Publish MR or PR]
    R[Review] --> T[Discuss findings] -->|New push| V[Recheck]
    A[Audit] --> I[Assess observations] -->|Accept| J[Journal findings]
    R -->|Defer| J
    E[Manual entry] --> J
    J -->|On request| B[Local repair branch]
```

Start at the step you need. Publication includes series preparation and
the project's full lint, build and test plan. You can also
integrate a checked topic locally. Run reviews on existing requests and
start audits from any registered project.

| Skill | Result |
| --- | --- |
| [`$ori-dev`](doc/AGENT_WORKFLOW.md#develop-a-patch) | A new or updated local topic |
| [`$ori-series`](doc/AGENT_WORKFLOW.md#prepare-an-existing-series) | A prepared commit series with the same final tree |
| [`$ori-series-finish`](doc/AGENT_WORKFLOW.md#finish-a-local-series) | A series prepared after all project checks pass |
| [`$ori-series-osak`](doc/AGENT_WORKFLOW.md#run-standalone-analysis) | A series prepared after the selected analyzers pass with zero active findings |
| [`$ori-mr-publish`](doc/AGENT_WORKFLOW.md#open-a-merge-request-or-pull-request) | A pushed branch and a new or existing MR or PR |
| [`$ori-mr-review`](doc/AGENT_WORKFLOW.md#review-a-change) | Static review with findings and follow-up across revisions |
| [`$ori-mr-fix`](doc/AGENT_WORKFLOW.md#respond-to-an-agent-finding) | A plan for agent findings on your request, then approved local fixes or replies |
| [`$ori-mr-dispatcher`](doc/MR_DISPATCHER.md) | One scheduled round of review and autofix chats in Codex Desktop |
| [`$ori-mr-autofix`](doc/AGENT_WORKFLOW.md#fix-stacks-autonomously) | Prepare fixes and rebases during review and publish authorized updates from parent to child |
| [`$ori-delegate`](doc/AGENT_WORKFLOW.md#delegate-a-task) | An answer or patch from a separate agent or CLI |
| [`$ori-audit`, `$ori-journal-triage`](doc/AUDIT.md) | Recorded observations and independent decisions |
| [`$ori-journal-fix`](doc/JOURNAL.md#repair-accepted-findings) | Local fixes for accepted findings |

**Preview before writing.** Ask for `$ori-mr-publish alice/topic text only`
to draft a title and body. Use `$ori-mr-review #123 drafts only` for a
GitHub PR or `$ori-mr-review !123 drafts only` for a GitLab MR. An
explicit review invocation on a ready request can post comments. For
checks or scans, request `report only` to leave the topic unchanged.

## Project support

A project definition pairs a TOML manifest with short guides. It selects
which operations are available, what to run and how to write for the
project's audience. Your [workstation settings](doc/CONFIGURATION.md)
choose the models and machines.

### Bundled projects

These adapters ship with the harness. Choose a clone to bind by name.
Project skills require project setup. Review monitoring requires an explicit
[configuration entry](doc/CONFIGURATION.md#local-project-registry).
Each worker receives only the adapter for its assignment.

| Project | Project checks | Other workflows |
| --- | --- | --- |
| [ori-harness](doc/INSTALLATION.md#develop-the-harness) | Lint and Python tests | Local integration, GitHub review and publication |
| [OSA-K](doc/INSTALLATION.md#develop-osa-k) | Lint and kit self-tests | Local integration, GitHub review and publication |
| [SCST](doc/SCST.md) | Lint, kernel and userspace builds, KUnit in QEMU | Standalone OSA-K analysis, GitHub review and publication, kernel and QLogic updates |

All three support development and commit preparation. For another repository,
[create an external adapter](doc/PROJECTS.md) and bind its directory.
The same manifest format and extension interfaces apply to both kinds.

The [OSA-K clone](doc/INSTALLATION.md#develop-osa-k) is for developing
the analyzer kit itself. The pinned kit under `vendor/osa-k` scans other
projects whose adapters support it.

## Documentation

| Goal | Start here |
| --- | --- |
| Install commands, connect a forge or diagnose setup | [Installation](doc/INSTALLATION.md) |
| Try a local project, then add checks and PRs | [Project walkthrough and manifest reference](doc/PROJECTS.md) |
| Choose executors, hosts and monitored clones | [Configuration](doc/CONFIGURATION.md) |
| See which data and branches a task can touch | [Data and access](doc/DATA.md) |
| Work on a branch, merge it or publish it | [Agent workflows](doc/AGENT_WORKFLOW.md) |
| Provision a host or read a failed report | [Remote checks and analysis](doc/ORI_CHECK.md) |
| Inspect host routes, access, load and run times | [Host monitoring](doc/ORI_CHECK.md#monitor-hosts) |
| Schedule independent review and author chats | [MR dispatcher](doc/MR_DISPATCHER.md) |
| Browse MRs, projects, hosts and checks with `ori gui` | [Local browser](doc/MR_MONITOR.md#browse-both-views) · [Workspace](doc/MR_MONITOR.md#explore-the-workstation) · [Pair a phone](doc/MR_MONITOR.md#pair-a-phone) |
| Inspect the review queue and claims | [Review monitor](doc/MR_MONITOR.md) |
| Track and repair accepted project findings | [Project journal](doc/JOURNAL.md) |
| Investigate a revision and assess observations | [Audit](doc/AUDIT.md) |
| Change the harness | [Contributing](CONTRIBUTING.md) · [Repository map](doc/AGENT_HARNESS.md) · [Design principles](doc/HARNESS.md) |

## License

ori-harness is licensed under the [GNU General Public License, version 2 only](LICENSE)
(`GPL-2.0-only`).
