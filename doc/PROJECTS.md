# Connect your own project

An **adapter** is a directory that describes one repository to the harness.
It can start as two text files. Keep it outside both the product checkout
and the harness. You can version adapters separately and share them with
your team. Each developer chooses their own hosts and model preferences.

This walkthrough adds one capability at a time to a Python project called
`sample`. Stop after any step. The first two need only the
[installed commands](INSTALLATION.md#install-the-commands) and a Git clone.
For complete bundled adapters see [ori-harness](../projects/ori-harness),
[OSA-K](../projects/osa-k) and [SCST](../projects/scst). SCST demonstrates
custom lint, guest checks and [project-specific skills](SCST.md).

## 1. Deliver a local patch

Use a repository at `~/src/sample` with a local `main` branch and a tracked
`README.md`. To try the whole guide in an empty directory, create this
small example first. Git needs a configured author for the commit.
Skip the block if you already have a project.

```sh
(
set -e
mkdir -p "$HOME/src"
mkdir "$HOME/src/sample"
cd "$HOME/src/sample"
git init -b main
printf '# Sample\n' > README.md
cat > test_sample.py <<'PY'
import unittest
from pathlib import Path


class ReadmeTest(unittest.TestCase):
    def test_title(self):
        self.assertTrue(Path("README.md").read_text().startswith("# Sample"))
PY
git add README.md test_sample.py
git commit -m 'sample: add a title and a test'
)
```

Create a new adapter directory. Use unused paths for these examples and
keep the same shell for the remaining steps.

```sh
adapter="$HOME/adapters/sample"
(
set -e
cd "$HOME/src/sample"
mkdir -p "$HOME/adapters"
mkdir "$adapter"
cat > "$adapter/project.toml" <<'TOML'
[project]
name = "sample"
base_branch = "main"
forge = "local"
report_language = "en"
capabilities = ["dev"]

[repository]
required_files = ["README.md"]
required_submodules = []
TOML
cat > "$adapter/dev.md" <<'GUIDE'
Keep the project title on the first line of README.md.
Cover changes to the title contract in test_sample.py using unittest.
GUIDE
ori project bind "$adapter" . --branch-prefix alice
ori project config . --require dev
ori project doctor .
)
cd "$HOME/src/sample"
```

Look for `project` equal to `sample` and `guide` pointing to your `dev.md`.
Open the product checkout in your [coding agent](INSTALLATION.md#choose-an-agent)
and try this request.

```text
$ori-dev Document how to run the test with python3 -m unittest.
Deliver the change on alice/readme.
```

Inspect `git diff main...alice/readme`. The original checkout stays on
its branch. The task branch now contains the change. To follow only the
configuration steps you can skip the chat and use `HEAD` throughout.

## 2. Prepare a series

Each capability names a workflow you want to enable. Create the guide
before enabling `series`.

```sh
cat > "$adapter/series.md" <<'GUIDE'
Start subjects with the affected area and an imperative verb.
Keep a behavior change and its regression test together.
Put independent documentation changes last.
GUIDE
```

**Replace** the `capabilities` line under `[project]` in `project.toml`.

```toml
capabilities = ["dev", "series"]
```

Run `ori project config . --require series`. It should return the new
guide path. The next invocation reads the directory in place. There is
no need to rebind after editing its files. Use `$ori-series alice/readme`
to organize the commits while preserving the resulting Git tree.

## 3. Add lint and remote tests

Replace the same line again.

```toml
capabilities = ["dev", "series", "lint", "check"]
```

Append this table to the manifest. The test discovers `test_sample.py`
from the repository root.

```toml
[check.commands.python]
argv = ["python3", "-m", "unittest"]
```

```sh
ori project config . --require check
ori check plan --ref HEAD
```

Expect `lint` and `python` on the same host. Planning works
before SSH setup. To run the plan, [configure a host](ORI_CHECK.md#install-on-the-workstation),
then run `ori check --ref HEAD` or `ori check --ref alice/readme`.
Inspect the printed `report.txt` for the snapshot, stage verdicts and
test count. Add `"merge"` to the capability list if this project also
uses [local integration](AGENT_WORKFLOW.md#merge-a-local-series).

## 4. Publish a GitHub pull request

Continue with a real GitHub repository where you can push topics. The
example repository created above has no remote. Set up
[GitHub access](INSTALLATION.md#connect-github) and replace `OWNER/NAME`
with the repository used by both fetch and push on `origin`.

Create `publish.md` in the adapter. This guide controls the public title
and body, including their language. For example, use the following text.

```md
Write the title and description in English. Use the commit subject style
for the title. Explain the problem, who sees it and how the change helps.
Mention any change to the command users run.
```

Replace the entire `[project]` table. Keep the repository, lint and
command tables from the previous steps.

```toml
[project]
name = "sample"
base_branch = "main"
forge = "github"
github_repository = "OWNER/NAME"
report_language = "en"
capabilities = ["dev", "series", "lint", "check", "publish"]
```

Run `ori project config . --require publish` to inspect the target and
guide. Try `$ori-mr-publish alice/readme text only` on a nonempty topic to
preview the title and description. An explicit [publication request](AGENT_WORKFLOW.md#open-a-merge-request-or-pull-request)
runs finalization and requires a passing `ori check` report for the final
range before pushing.

For GitLab, use `forge = "gitlab"`, omit `github_repository` and
[connect glab](INSTALLATION.md#connect-gitlab). The origin identifies
the GitLab host and project.

## 5. Review changes

Create `review.md` in the adapter before enabling review. Each independent
reviewer receives the guide text, including on subsequent pushes. Explain
what the product does, who relies on it and which engineering contracts
matter. Describe the contracts that guide investigation without prescribing
a path through unrelated code. Keep detailed references with the code.

Put project-specific coordination procedures in a separate
[`review-coordinator.md`](../projects/scst/review-coordinator.md) beside
`review.md` when needed. The coordinator receives its path in
`coordinator_guide`. Only `review.md` goes to reviewers. Neither guide
grants permission to publish.

For example, a guide for a library could read as follows.

```md
# Review the sample library

The library stores readings for the desktop and mobile clients.
Both clients can open the same archive.

## Engineering considerations

Follow changes to a stored record through the writer, both readers
and the examples in the file format guide.
```

Add `"review"` to the capability list and append this table.

```toml
[review]
language = "en"
kernel = false
allowed_attributions = ["introduced", "worsened", "preexisting"]
```

For a review-only project you can set `capabilities = ["review"]` with
the forge settings, `[repository]` and `[review]`. Omit `[lint]` and
`[check.commands.*]` in that case.

```sh
ori project config . --require review
ori project doctor .
```

Try
`$ori-mr-review #123 drafts only` on an actual GitHub PR or
`$ori-mr-review !123 drafts only` on GitLab. This keeps findings in chat.
[Monitor multiple projects](CONFIGURATION.md#local-project-registry) only
after choosing which queues and actions to authorize.

### Choose the language for each audience

| Audience | Source | Example |
| --- | --- | --- |
| Chat reports about reviews and publication | [Personal preference](CONFIGURATION.md#personal-report-language), then `[project].report_language`, then `"en"` | `"ru"` for the team following a review |
| Public findings, drafts and completion notes | `[review].language`, required for review | `"en"` for contributors |
| MR or PR title and description | `publish.md` | English title and a body in the project's chosen language |

Both TOML fields accept `"en"` and `"ru"` independently. The forge does
not choose either language. `kernel` defaults to true and enables an
additional reviewer for relevant kernel changes. Omit `allowed_attributions`
to leave the set unrestricted. A configured list must be nonempty and
contain distinct values from `introduced`, `worsened`, `preexisting` and
`unrelated`. Every published finding then needs an allowed attribution.

### Finish the example

When you are done with the sample clone, run `ori project unbind sample`
before deleting the directory. If you already deleted it, the same command
[removes the registration](CONFIGURATION.md#move-or-remove-a-project).

## Manifest reference

Use a unique `project.name` beginning with a lowercase ASCII letter,
followed by lowercase letters, digits or hyphens. Bundled project names
(`ori-harness`, `osa-k`, `scst`) are reserved. Choose a local branch for
`base_branch`. External bindings
pin the adapter's absolute path and declared name.

| Capability | Required inputs |
| --- | --- |
| `dev` | `dev.md` |
| `series` | `series.md` |
| `lint` | Adds project linters to the mandatory `git diff --check`. |
| `check` | One or more named `[check.commands.NAME]` tables |
| `merge` | `dev`, `series`, `lint` and `check` |
| `publish` | `publish.md`, `series`, `lint`, `check` and a supported forge |
| `review` | A supported forge, `[review].language` and a nonempty regular file `review.md`. |

Both `repository.required_files` and `repository.required_submodules` are
arrays of relative paths. Use empty arrays for unused marker types.
The runner checks files and gitlinks at the requested revision. Use
`[audit].required_files` for different audit markers. Registering a clone
and checking its markers are separate operations.

Set `private_paths` under `[repository]` to Git path patterns such as
`["private/*.key"]` to [block selected exports](DATA.md#worker-inputs).
Keep real credentials outside the checkout.

### Configure worker lint

With the `lint` capability you can extend the sample manifest with
the following settings if your project provides these files.

```toml
[lint]
tools = ["bash"]
unset_env = ["EXAMPLE_SKIP"]

[lint.scripts]
style = "scripts/check-style"

[lint.diff_scripts]
patch = "scripts/check-patch"

[lint.ruff]
config = "ruff.toml"
include = ["bin/my-tool"]
```

`ori check` always runs `git diff --check` over the selected range. Independent
linters run concurrently in a private checkout on the same host as the
builds and tests. Declare extra programs on the worker PATH in `lint.tools`.
The worker probe and reuse fingerprint include these programs and add
`uvx` automatically for Ruff. Executable wrappers run from
the repository root. Entries under `scripts` receive no arguments. Entries
under `diff_scripts` receive the base SHA. Give each check a distinct name.
`unset_env` removes the named overrides from the lint environment.

`[lint.ruff]` uses `uvx` on changed Python files that still exist.
`include` adds whole repository-relative paths matched with Python
`fnmatchcase`. Omit `config` for the [shared settings](../ruff.toml).
Set `version` to pin a different Ruff release.

### Declare remote checks

Each named command runs independently in a private checkout on the host.
Use an argument array and put any shell logic in a tracked wrapper.
For a project with a build target, append a separate job.

```toml
[check.commands.library]
description = "Build the shared library"
component = "build"
argv = ["make", "build"]
tools = ["cc"]
env = { V = "1" }
max_jobs = 4
```

Use an optional single-line `description` for the action in `ori check plan`.
Without it the preview shows the command. The extended plan always includes
the argument array. KUnit adapters can declare `build_template` and
`guest_template` to illustrate commands with host-dependent arguments.
Planning never invokes build or guest hooks.

The default component is `test`. The default verifier expects exactly one
Python unittest summary with a nonzero count and a plain `OK` on success.
Skipped tests change that footer. A build must exit successfully without
warnings. List extra worker programs in `tools`, string values in `env` and
a positive `max_jobs` when concurrency needs a cap. See the
[command schema](../projects/manifest.py) and [verifiers](../ori/check/commands.py)
for accepted names and outputs. A different evidence format needs a verifier.

To require Checkpatch on the series diff, map OSA-K project names to
checkout-relative policy directories. Include the adapter's own name.
Its directory also selects the policy for standalone analysis.

```toml
[check.checkpatch]
sample = "scripts/analyzers"
sample-tools = "scripts/analyzers/tools"
```

This example adds two independent lint jobs, `checkpatch` and
`checkpatch-sample-tools`. Each uses one slot and the same base and
snapshot. The worker probes the pinned kit for each policy. Full
analysis and compilation database generation stay in `ori osak`.

### Local prerequisites and skills

Declare workstation dependencies separately from worker tools.

```toml
[setup]
tools = ["bash"]
executables = ["scripts/check-style"]
skills = ["ori-sample-release"]
```

`ori project doctor` checks PATH, execution permissions and skill links without
running the listed programs. Provide `skills/ori-sample-release/SKILL.md`
in the adapter. To install project skills run the following from the
harness checkout. Plain `bind` only records the binding and registration.

```sh
python3 install.py setup --project "$HOME/adapters/sample" --repo "$HOME/src/sample"
```

### Python extensions

Use extensions for evidence or orchestration that the manifest cannot
express. Add `extensions = ["checks", "lint"]` under `[project]` and
supply the corresponding packages. Enable only the packages you provide.

- `checks/__init__.py` exports `CHECKS`, a
  [ProjectChecks](../ori/check/project.py) instance. Declare executable names
  in the manifest and map package groups to pkg-config modules in `packages`.
  Attach groups to command stages with `CommandHooks.packages`. A command or
  KUnit `probe(caps)` reads host facts and raises `ValueError` with a reason
  when a requirement fails. The controller and `ori host doctor` run these
  hooks locally. Reserve `checkout_probe` for checks requiring remote sources.
  Hooks can also collect artifacts and verify results. See the
  [OSA-K self-test adapter](../projects/osa-k/checks/__init__.py) for
  verification of a structured result and resource digests.
- For kernel tests use [`KernelCheckPlanner`](../ori/check/checks.py) with the
  [KUnit interface](../ori/check/kunit.py). The worker builds in a
  private checkout. The guest sees that checkout read-only and runs
  `make kunit-run`. The command hook receives the report directory.
  Leave module selection and loading to the project. Verify the native
  result and raw evidence on the worker and support offline verification
  during collection and reuse. For standalone analyzer
  scans export a separate `OSAK` instance. Without `[check.checkpatch]`,
  set `check.config_dir` if the policy lives outside `scripts/analyzers`.
  Track additional
  environment inputs in `fingerprint_env`. For kernel overrides set
  `kernel_tree_env` to the variable names for the build directory and
  release. The worker fingerprints the selected tree for guest runs.
- `lint/__init__.py` implements `run_selected(tree, base, head, paths)`
  for extra [worker lint](../ori/check/lint.py). Return a process exit
  code. The optional `collect(tree, dest)` saves additional evidence in the
  stage directory. The optional `verify(folder, check, manifest)` validates
  each result on the worker and again after transfer. Keep verification
  independent of the worker's executables and checkout.

Import runner contracts from `ori.check`, for example
`from ori.check.project import ProjectChecks`. The worker archive includes
the shared check and OSA-K runtime, integrations and the selected project.
Keep workstation commands and project registry access out of worker hooks.

Use relative imports within each package. The harness captures the manifest
and Python sources once for the run. The same adapter travels with the worker
and participates in [report reuse](ORI_CHECK.md#reuse-a-local-report).
Guides, skills and unrelated adapters stay on the workstation.
