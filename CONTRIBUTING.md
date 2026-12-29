# Contributing to ori-harness

Start with a task someone can reproduce from a fresh checkout. Describe the
expected result, the actual outcome and the first command or skill that
exposes the difference. Share only the [parts of a report](doc/DATA.md#local-files)
that can be made public.

## Choose where the change belongs

Read the [development principles](doc/HARNESS.md) and
[repository map](doc/AGENT_HARNESS.md). The map points to the owner of
each command, skill, project rule and verification step.

- Describe a user's goal and constraints in the skill. Put deterministic
  checks in code. Keep one source for each rule.
- Keep command domains in `ori/`, worker code in `ori/check/` and
  project capabilities in `projects/`. Test external adapter policy with
  the adapter that owns it.
- Give new behavior a focused regression case. For a documentation change,
  try the example from the directory and initial state the reader will have.
- Use English for project text and commits. Follow the
  [commit conventions](projects/ori-harness/series.md). Give each patch
  one reviewable purpose and keep intermediate commits usable.

## Work in isolation

Start from an up-to-date `main` with both pinned submodules. If you have
[installed this checkout](doc/INSTALLATION.md#develop-the-harness), keep
it on `main`. Changing its files changes the commands used by other chats.
Use a separate branch and worktree for each task. For manual development
from the primary checkout, for example, run

```sh
git worktree add -b alice/check-output ../ori-harness-check-output main
cd ../ori-harness-check-output
git submodule update --init --checkout --recursive
```

For agent development follow [AGENTS.md](AGENTS.md) and the
[development guide](projects/ori-harness/dev.md). `$ori-dev` manages its own
detached worktree and delivers a local branch. Run candidate scripts by
path, for example `python3 bin/ori --help`. Commands on PATH
can still point at the installed revision.

### Try installation in a disposable home

Use a separate clone as well as an isolated home. Linked worktrees share
Git settings. From the root of a **committed** candidate, run this Bash
example. It makes a local clone and fetches the submodules from their
recorded URLs. The clone contains the committed files only.

```sh
sandbox=$(mktemp -d)
(
    set -eu
    export HOME="$sandbox/home" CODEX_HOME="$sandbox/home/.codex"
    export XDG_CONFIG_HOME="$HOME/.config" XDG_STATE_HOME="$HOME/.local/state"
    export PATH="$HOME/.local/bin:$PATH" GIT_CONFIG_NOSYSTEM=1
    unset GIT_CONFIG_GLOBAL
    mkdir -p "$HOME"
    git clone --no-local --recurse-submodules . "$sandbox/ori-harness"
    cd "$sandbox/ori-harness"
    python3 install.py setup
    ori project bind ori-harness . --branch-prefix alice
    ori project config . --require dev
    ori check plan --ref HEAD
)
printf 'Inspect the disposable clone and home under %s\n' "$sandbox"
```

When testing branch delivery, use a clone with a local `main` and set a
local Git identity there. Never run candidate setup against your normal
home. Remove the disposable directory after inspecting its contents.

## Check a change

Use Linux with Git 2.45+, GNU Make, `uv`, `uvx` and Python 3.14+ with
`compression.zstd` for the full suite including the pinned OSA-K CLI.
Bundled Checkpatch requires diffutils and Perl with `JSON::PP`.
The test target uses `uv run` with [requirements.txt](requirements.txt).
Provide a warm cache or access to the package index.
From the candidate checkout run

```sh
make lint
make test
```

The [GitHub Actions workflow](.github/workflows/ci.yml) runs these commands
in the `harness` job on the proposed merge of each pull request into `main`
and on each push to `main`. To reproduce a pull request failure locally,
check out the merge commit from the run in a separate worktree and
initialize its [pinned submodules](#work-in-isolation).

Lint checks instructions, tracked Markdown file paths and Python code.
Stage new files before linting so Git lists them. Verify heading links
and external destinations separately. The [test entry point](run_tests.py)
runs both suites in one process pool. `ori check` sets `BUILD_JOBS` for the
Python stage. Standalone `make test` defaults to the CPUs available to
Python. Use `BUILD_JOBS=1 make test` to reproduce a failure serially.

Test cases can run concurrently, even within a class. Isolate temporary
files and repositories per test. Modules with shared class or module
fixtures run as a unit. The runner prints logs in discovery order and
rejects skipped or missing tests. Both suites use
[fixture projects](tests/fixtures) and require no private adapter
repository or configured checking host.

For changes to prompts or publication, use the
[manual exercises](doc/AGENT_HARNESS.md#validate-a-change) and the
[offline review exercise](tests/evals/ori-mr-review.md). Use disposable
targets and keep external writes disabled during a dry run.

## Submit a change

Target the `main` branch of [lnocturno/ori-harness](https://github.com/lnocturno/ori-harness).
Follow the [pull request guide](projects/ori-harness/publish.md)
and inspect the diff for machine-specific paths, logs and personal settings.
Report the tested revision, what ran and any checks you could not run.

If you can push to the upstream repository, [connect GitHub](doc/INSTALLATION.md#connect-github)
and use [`$ori-mr-publish`](doc/AGENT_WORKFLOW.md#open-a-merge-request-or-pull-request)
with your topic branch. If you push to a fork, open the PR on GitHub.
To [review the PR](doc/AGENT_WORKFLOW.md#review-a-change) without posting comments,
use `$ori-mr-review #123 drafts only` with the actual PR number.

Before merging on GitHub, make sure the branch is up to date with `main`
and the `harness` check has passed. Maintainers can enforce both conditions
in the branch protection settings for `main`.

Maintainers run [`ori check`](doc/ORI_CHECK.md#run-your-first-check)
during [local integration](doc/AGENT_WORKFLOW.md#merge-a-local-series).
After integration, refresh the
[installed resources](doc/INSTALLATION.md#update-an-existing-installation).

## Update the pinned OSA-K

Routine setup uses the committed gitlink. To adopt a newer published
[OSA-K](https://github.com/lnocturno/osa-k) revision, use a dedicated task
worktree. [The submodule](.gitmodules) tracks `main` for this operation.

```sh
git submodule sync -- vendor/osa-k
git submodule update --init --checkout vendor/osa-k
git submodule update --remote --checkout vendor/osa-k
git diff --submodule=log -- vendor/osa-k
```

Inspect the range and the affected CLI contracts. Stage `vendor/osa-k`
and commit the gitlink with any required caller updates. Check the harness
and, for analyzer changes, try `ori osak plan --ref HEAD` in a project
that exports `OSAK`. This pin is independent of any standalone OSA-K clone.
