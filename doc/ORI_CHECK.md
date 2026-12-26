# Run checks on an SSH host

`ori check` runs lint, builds and tests on one SSH host. The workstation
prepares the snapshot, selects the host and verifies the returned report.
The worker uses the tools installed for the SSH account. It runs each
stage under systemd resource limits. KUnit runs in a QEMU guest with KVM.
Use `ori osak` for separate [source scans](#standalone-osa-k-analysis)
on projects with an analyzer adapter. Both runners keep a local report
for the exact snapshot they examined.

| Task | Start with |
| --- | --- |
| Preview a committed revision locally | `ori check plan --ref HEAD` |
| Check a topic without switching branches | `ori check --ref alice/empty-config` |
| Include current worktree edits | `ori check` |
| Inspect running checks and scans | [Monitor hosts](#monitor-hosts) |
| Understand a failure | [Read the result](#read-the-result) |
| Use earlier evidence | [Reuse a local report](#reuse-a-local-report) |
| Inspect the source of a failed dirty run | [Recover a snapshot](#verify-or-recover-a-snapshot) |

## Install on the workstation

[Install the commands](INSTALLATION.md#install-the-commands) and
[bind a checkout](INSTALLATION.md#project-binding) with the `check`
capability. Install rsync and OpenSSH on the workstation. Use the
[host requirements](#prepare-the-hosts) to provision a trusted machine.
The host must accept SSH connections from this machine and provide rsync and Python.
It receives a temporary runner and project adapter. It needs no separate
binding or forge account.

From the harness root, copy the example only if you have no existing
configuration.

```sh
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/ori-check"
mkdir -p "$config_dir"
test -e "$config_dir/config.toml" || cp tools/profiles/config.example.toml "$config_dir/config.toml"
```

Edit `$config_dir/config.toml`. For a first host you can use
just these tables. Replace `worker.example.org` with your SSH destination
or an alias from your SSH configuration. Choose limits for your host.

```toml
default = "fast"

[hosts.primary]
ssh = "worker.example.org"
cpus = "auto"
ram_gib = "auto"

[profiles.fast]
parallel = 8
hosts = [{host = "primary"}]
```

This minimal profile covers commands without a KUnit guest. The
[full example](../tools/profiles/config.example.toml) adds guest limits and
a second profile with tighter limits on a shared host. For scans
keep `vendor/osa-k` at the pinned revision and use Python 3.14+ with
`compression.zstd`. See [what is transferred](DATA.md#worker-inputs).

## Run your first check

In the bound project, inspect the plan. For `ori-harness` expect `lint`
and `python`. Planning requires local source objects and runs without
contacting a host.

```sh
ori project show --require check
ori check plan --ref HEAD
```

Once the host is ready, check local prerequisites and run the plan.

```sh
ori project doctor
ori check --ref HEAD
```

The runner uses `~/.config/ori-check/config.toml` by default, or
`$XDG_CONFIG_HOME/ori-check/config.toml` when set. Use `--config FILE`
for a single invocation. The first line of a fresh run identifies the
local report directory. Open `report.txt` and compare the reported
snapshot with `git rev-parse HEAD`. For a failure, start with the
[first affected stage](#read-the-result).

### Choose the source

The controller resolves the revision once, including for local branches you have
not pushed. With `--reuse`, a cache miss runs the same commit used for the lookup
even if the branch moves. The selected host receives that commit and its recorded submodule revisions.
Your current edits are excluded. To check the current worktree including edits, run
`ori check` without `--ref`. A clean worktree uses `HEAD` directly. For local changes,
the controller makes a temporary commit containing the current contents of tracked
files, deletions, nonignored new files and changes inside initialized submodules.
The source branch and index stay intact. For an uninitialized submodule,
the recorded gitlink must be available in the clone's local submodule storage.
A file or symlink in place of a submodule directory stops a worktree check.
Worktree checks stop on `assume-unchanged` entries or populated paths marked
`skip-worktree`, including in initialized submodules. Clear those flags to
include edits or use `--ref HEAD` to check only committed files.

In `input.json`, `ref` is
the requested revision or `null` for worktree mode. `head` is its starting commit,
`snapshot` the checked commit, and `tree` its Git tree.
Project-defined gitlink fields record additional submodule revisions.
`working_changes` lists paths that differ between `head` and `snapshot`.

## Choose a profile and hosts

In the [example file](../tools/profiles/config.example.toml), `primary`
and `large` name host tables. The command-line `--target` matches the
**value of `ssh`** in a host table. Replace the example destinations
in both the file and commands before running them.

| Example profile | SSH target | Logical CPUs / GiB | Concurrent stages | QEMU vCPUs / GiB |
| --- | --- | --- | ---: | --- |
| `fast` (default) | `worker.example.org` | All available CPUs / host RAM less reserve | 8 | 8 / 8 |
| `shared` | `large.example.org` | 16 / 16 | 4 | 8 / 4 |

`--profile` selects a profile for this run. If you omit it, the runner uses the
configuration's `default`. Host selection stays within that profile. The first
available host capable of the entire plan runs every stage. Later hosts are
fallbacks during admission only. The selected host must
be able to create a transient systemd slice and run a scope inside it. For checks sharing a compilation
database, the selected host must also support private mount namespaces. The probe
records these capabilities in `hosts.json` as `stage_runtime` and `private_mounts`.
Plans that include KUnit require KVM and QEMU. Repeat `--target` to select
a subset of the profile's SSH aliases. The TOML `hosts` list sets their order of preference.

```sh
ori check --profile shared --target large.example.org --ref HEAD
```

To use your own VMs, add a `[hosts.NAME]` section for each VM in the local
configuration. Add a profile listing those hosts in preference order, for example
`hosts = [{host = "lab_a"}, {host = "lab_b"}]` under `[profiles.lab]` with
`parallel = 4`. Select it with `--profile lab`.

Source delivery uses `rsync` over SSH. The controller prepares a Git pack
for the project and each submodule once per run. The selected host imports the packs and
checks out the pinned commits, preserving the available history of shallow
project and submodule clones. A transfer failure is recorded for that host.

Each `[hosts.*]` section defines `ssh`, `cpus` and `ram_gib`. For KUnit, set
both `guest_cpus` and `guest_mib` or supply the corresponding CLI options.
Without both limits the host remains eligible for analyzer-only plans and
the controller skips it for KUnit. An entry in `profiles.*.hosts` can override
these values for that profile. Unknown host settings in a host table or
a route cause an error. Set `cpus = "auto"` to use the target's full CPU affinity. Set
`ram_gib = "auto"` to reserve one sixteenth of physical RAM for the host, rounded
up to whole GiB (at least 2 GiB). The rest is available to the run.
A fixed `ram_gib` caps the budget at the smaller of the configured limit and
physical RAM minus 2 GiB. Host selection and stage admission use that same budget.

### CPU and memory sharing

Each worker creates a transient slice under `oricheck.slice`. Concurrent runs in
the same systemd instance have equal CPU weight, regardless of how many stages
they start. The profile CPU count or the lower `--jobs` limit caps total CPU time
across a run's stage scopes. Linux can schedule them on any available CPU.

The worker applies the RAM budget to the
entire run. Stages share memory without individual reservations or limits.
At full host capacity the slice uses CPU weights alone. The worker gives
smaller pools more relative weight under contention so a serial scan can
progress alongside busy compilers. The profile's `parallel` and a lower
`--parallel` limit stage concurrency independently of pool size.

OSA-K reads the worker count once at startup. The scheduler divides the
CPU budget among parallel tools with the same prerequisite, rounding up
and respecting each tool's `max_jobs`. On a 40-CPU host with all seven
scans, the export and three independent parallel scans each get ten jobs.
Checkpatch requests one. The three database readers get fourteen jobs
each as soon as the export completes, even if other scans are still busy.
These are pool sizes. Linux shares CPU time across the overlapping stages.
Running multiple projects on one host increases contention and memory use.
`ori check` also uses a shared run budget. Independent builds start together.
Each KUnit guest starts as soon as its module build succeeds and keeps the
configured vCPU count. Lint runs in a private checkout alongside independent
builds and tests. Its commands share a stage timeout and the run's resource
limits. If the host is unavailable, no lint commands run.

## Monitor hosts

Use the following commands from any directory. Replace `primary` with a
host name from `[hosts.NAME]` or its configured SSH target.

```sh
ori host config
ori host config --profile shared --extended
ori host doctor
ori host doctor primary --extended
ori host doctor --project scst --profile shared
ori host doctor --osak
ori host doctor primary --osak --project scst
ori host status
ori host status primary --watch
ori host status primary --json
ori host stats --since 7d
ori host stats --since 24h --hourly
```

### Check profile limits and access

`config` reads the local host configuration and reports. The first
table shows the host defaults. The second shows each profile's candidates
in selection order after applying overrides. A star marks the default
profile. Use `--profile NAME` to see just its routes and hosts.

- **LIMIT** is the CPU and RAM setting. **GUEST** is the KUnit guest size.
  **PARALLEL** caps concurrent stages within a run.
- **Last seen** is the CPU affinity count and whole GiB of RAM from the
  last local report with capacity data for that target. Check the report
  time. A dash means no observation. **Est. budget** applies the runner's
  CPU ceiling and RAM reserve to that observation.
- With `--extended`, **LIVE** and **Live budget** use fresh SSH readings
  from the selected hosts. Budgets are upper bounds. Project limits,
  command options and available memory may reduce
  what a run can use.

### Compare readiness

`ori host doctor` opens one SSH connection per distinct target in parallel.
Hosts are columns. A check mark means ready, a cross means blocked and `?`
means unknown. Narrow terminals show successive groups of hosts. **Ready**
counts eligible routes across the whole selection. Use `NO_COLOR=1` to disable
colors. Redirected output is plain text.

- **SSH** reports connectivity. **Runtime** checks common tools, workspace
  access, cgroup limits and the minimum memory budget.
- Each project row evaluates the full `ori check` plan of a registered
  checkout. **osa-k tests** covers the kit's own suite. The separate **OSA-K**
  row counts available analyzers on each host.
- Choose one host to see reasons next to each project. Use `--extended`
  across hosts to compare missing dependencies. A blank cell means no
  observed problem for that dependency, `✗` means missing and `?` means
  the host could not be inspected. Other problems list affected projects.
- Use `--project NAME` to compare individual jobs, including KUnit guest
  limits. The final row combines those prerequisites with the common runtime.
  `--profile NAME` applies route overrides and selection order. Each route is
  evaluated independently. A profile can run with just one ready host.

`--osak` compares installed versions. **Bundled** means the host supplies Git,
Perl and `diff` for the kit's Checkpatch. The kit supplies the script and
dictionaries. After transfer, `osa-k project probe` checks the script and
verifies that Perl can load `JSON::PP`.

Yellow highlights versions that
differ from the most common ready version. A tie highlights all alternatives.
`MISSING` means the analyzer is absent. `BLOCKED` means a helper, resource
or version probe failed. A version with `!` fails the required minimum.
`UNKNOWN` means the probe was inconclusive. A dash means no inventory.
`--extended` adds full versions, available Git revisions and executable paths.

Add `--project NAME` to check that project's enabled analyzers, executable
overrides, variants and shared build requirements. A count such as `7/7 !`
means all tools are present but another requirement blocks execution.
See the problem column for the reason. A question mark indicates incomplete inspection.

`--json` returns each route's access, runtime and project decisions, selected
jobs and analyzer inventory. Each issue records its scope, project, stage,
requirement, state and detail. Local planning errors appear in `project_errors`.
A known missing requirement gives `FAIL` and exit code 1. Incomplete inspection
takes precedence. A successful inspection gives `PASS` and exit code 0.
The command neither transfers checkouts nor runs builds or guests. The runner
checks admission again on the selected snapshot.

`config`, `doctor` and `status` accept `--config FILE` and `--json`.
A failed inspection gives `INCOMPLETE` and exit code 2 while keeping
the other hosts visible.

### Read the live table

`status` contacts every distinct SSH target in the host configuration
in parallel. Pass `--config FILE` to select another configuration. Selecting
one host limits SSH access to that target and adds a table of active stages.
The reader uses Python on the host. It needs no project binding, installed
service or probe run.

`--watch` keeps a connection per target, refreshes the screen about every
two seconds and retries disconnected targets. In a terminal Rich Live updates
the current table in place. Pipes receive successive plain snapshots.
Ctrl+C closes the monitor.
Use `--json` for a single snapshot. An unavailable target or missing live
snapshot gives `INCOMPLETE` and exit code 2 while preserving available rows.

| Field | How to read it |
| --- | --- |
| Busy CPU | Logical CPUs busy across the whole machine, divided by the online CPU count. Excludes idle, I/O wait and steal time. |
| ORI CPU | Sum of current CPU use by visible runs under the SSH account. Host and run sample intervals can differ. |
| Avail/total GiB | Linux MemAvailable and MemTotal. Run and stage GiB show cgroup memory including file cache. |
| PSI % CPU/Mem/IO | Linux pressure stall information, the ten-second `some` average for each resource. Higher values mean more time with at least one task waiting. |
| Check/OSA-K | Number of active project checks and separate OSA-K scans, including named selections. |
| Done | Completed stages out of the expected total. Early failures remain visible while other stages run. |
| Jobs, CPU now, Avg | Requested stage parallelism, CPU use over the last interval and average occupied CPUs since the stage started. |

A dash means no measurement. Elapsed time is in minutes and seconds.
The live table covers the worker process, from startup through execution.
The worker updates a snapshot in its temporary workspace under `/var/tmp`
about once a second. The reader requires
a held worker lock and a snapshot at most five seconds old. It can see runs
from other workstations using the same account. The three recent results
come from local reports on this workstation, ordered by summary file time.

### Compare runs over time

`stats` works offline. The default window is seven days. Use a positive
number of minutes, hours or days with `--since`. The command reads current
schema summaries for assigned runs started in the window under the default
`ori-check` and `ori-osak` state directories. Reusing an existing report
adds no run. Custom output directories, unfinished attempts without a summary
and runs from other workstations are outside this history.

- **ACTIVE** counts time with at least one worker phase on the target.
  **OVERLAP** counts time with at least two. Each interval counts once.
  **PEAK RUNS** is the highest simultaneous count. The workstation estimates
  these intervals from the [controller phases](#read-the-timing-breakdown).
- **SAMPLES** counts distinct target seconds with a host measurement.
  **BUSY %** averages those samples. **≥90%** counts samples at or above
  90% busy. **Min GiB** and **PSI** show the lowest available memory and
  mean pressure readings. `--hourly` breaks them down by local hour.
  The worker records samples in `hosts/N/usage.jsonl` during execution only.
  Intervals without measurements provide no evidence about idle capacity.
- Duration and resource tables repeat the project, scope, profile and job limits.
  Each project row groups a scope, profile, CPU budget, stage concurrency
  limit and stage inventory. **P50/P90/P95** describe successful end-to-end
  durations. **CPU** is the median of those runs' average CPU counts.
  **LAST** counts which stages finished last on successful runs.
- **MAX GiB** is the largest sampled run peak. **CPU-h** sums measured
  stage CPU time across all outcomes. **COVERED** counts runs with complete
  CPU measurements out of all runs. **AFTER FAIL** sums worker time after
  the first failed stage in runs with a final FAIL and recorded timings.
- **OTHER RUNS** groups successes by observed overlap. Any concurrent
  scan takes precedence, with the maximum number of other simultaneous
  scans shown. Otherwise the count refers to other checks. **VS ALONE**
  compares median duration with the same group's isolated runs. Compare
  the counts and plans before attributing a slowdown to another run.
  Inputs, tool versions and unrelated host load can also differ.

Use `ori host stats --json` for the full inventory and hourly breakdown.
Unreadable reports or malformed samples yield partial results with exit
code 2. Missing optional measurements leave the report verdict unchanged.

## Standalone OSA-K analysis

In a bound checkout whose adapter supplies `OSAK`, [`$ori-series-osak`](../skills/ori-series-osak/SKILL.md)
resolves all active findings, including those on the base branch. It commits
fixes or justified exceptions for false positives locally and reruns the
same selection until PASS with zero active findings. It prepares the
committed series once after that PASS. Ask for a report only to leave the
code and history unchanged.
The CLI runs analysis and produces reports without editing the source.

```sh
ori osak plan --ref HEAD --format json
ori osak --ref HEAD --profile fast --fresh
ori osak --ref HEAD --only csa,clang-tidy
ori osak --ref HEAD --only smatch
ori report verify --require osak --head "$(git rev-parse HEAD)"
```

Omit `--ref` to include worktree edits. The default runs all analyzers
enabled by the selected snapshot. The adapter sets `check.config_dir`
when its policy lives outside `scripts/analyzers`. This plan excludes
project tests, guests and lint. Scans may still cover test sources.

Pass comma-separated analyzer names together. With enough parallel slots
the export, Checkpatch, Coccicheck, Sparse and Smatch start independently.
Only CSA, clang-tidy and Cppcheck wait for `analyzer-build`. They share
one read-only `compile_commands.json` and its manifest. A selection with
no database consumers skips the export. Check `plan` for the actual
dependencies, which come from the pinned OSA-K version.

The complete selection has scope `osak`. An explicit list has scope
`selected`. With `--reuse`, a selected PASS applies only to the same set of
analyzers. It cannot certify a full scan. Without `--reuse` scans run fresh.
The standalone history lives at
`${XDG_STATE_HOME:-$HOME/.local/state}/ori-osak/PROJECT/SHA/`.
Project checks and publication use separate evidence.

## Select checks

`ori check` runs the entire project plan and reports scope `check`.
Each kernel adapter supplies its own guest command and verifies the
suite inventory in the result. Use `ori check plan --ref HEAD`
to see the jobs before contacting the host. Use `--base REV` for a known
series boundary. Otherwise the runner takes the unique merge base with
the configured base branch. All stages use the same snapshot.
The [manifest](PROJECTS.md#declare-remote-checks) defines the commands.

`lint` includes whitespace, project wrappers and any applicable Ruff or
source checks. Inspect `lint/checks.json` for the pinned range and individual
log files. Projects with `[check.checkpatch]` also run Checkpatch in
parallel with these checks. Each policy checks the combined source diff
from the series base to the snapshot. Findings fail the lint component.
Only a verified empty selection can skip the scan. Each stage keeps its
own `invocation.tar.zst`. Reuse verifies the base, snapshot, policy
directory, kit revision and worker dependencies.

A project can declare separate builds when it needs them.
The KUnit job builds its module and runs the tests in QEMU. Only the
guest loads test modules. Run full OSA-K scans separately when supported.

### Shared build and native tools

[Standalone scans](#standalone-osa-k-analysis) use the kit's resolved
plan to choose a single export and its readers. Check the producer
manifest, project and kit commits, compile scope and worker observations
when a consumer cannot verify an export. Keep the whole invocation archive
for offline verification.

## Read the result

1. Open `report.txt` in the printed directory and find the failed stage. `BLOCKED`
   means a prerequisite failed. `INCOMPLETE` means a completion was missing
   or its evidence could not be verified. Log paths are relative to the report directory.
2. For a build failure, open `STAGE/console.log`. For a guest failure, open
   `kunit-run/console.log`. For an analyzer finding, follow the path to its native
   report. Check `snapshot` and `working_changes` in `input.json` to confirm which
   edits the run covered.
3. Rerun on the fixed ref or worktree. Each run writes a new report directory.

Reports live under `$XDG_STATE_HOME` (default `~/.local/state`) in a
directory named after the command.
`--output DIR` selects a parent directory outside the checked worktree. During the
run, `progress.json` lists expected stages, host assignments and results received
so far. The controller records the resolved stages and dependencies in
`input.json` before host admission and adds the selected host identity
before dispatch. Both `input.json` and `summary.json` identify the `project`.
The selected host, remote path and effective limits go into
`assignment.json`. After the run, `summary.json` records the overall status and any problems.
If setup stops before a normal report is available, check for `harness-error.json`.

If a host is unavailable before the run, `hosts.json` records the reason. The run
can still pass if another host can perform the entire plan and cleanup succeeds
on every attempted host. During execution Ctrl+C requests cancellation and
allows the worker to return partial evidence before cleanup. The controller
returns 130. A disconnect after assignment ends the run.
The report retains confirmed results, marks missing completions as
`INCOMPLETE`, and flags any stages whose completion arrived but whose logs were
lost. Exit status zero requires every selected check to pass, a warning-free build
when one was requested, and complete results. After collection the runner removes
temporary workspaces. If the connection drops, a process on the host handles cleanup.

Host probes, workspace startup and cleanup each have a 90-second deadline.
Each auxiliary rsync transfer can take up to 15 minutes. Rsync also stops
after 90 seconds without I/O. Source transfer
uses the run's `--timeout`. The worker watchdog allows two such intervals
plus 90 seconds for RAM admission and execution. Only a
new stage completion resets this deadline. Periodic scheduler messages do
not extend it. On timeout the controller closes the channel and allows
90 seconds to exit.

### Read the timing breakdown

For a fresh run, the last line on the console and `summary.json.seconds` give
wall time from local input selection through verification. The timing table
in `report.txt` uses seconds. Parallel stage times overlap and must not be added.

`summary.json.statistics.phases_seconds` partitions that elapsed time.
`setup` includes initial preparation and any unsuccessful lookup. `plan` includes the
snapshot and scan discovery. `host`, `pack`, `upload` and `probe` cover host
selection, packing, transfer and analyzer prerequisites across all attempts.
`worker` includes the SSH session and concurrent downloads. `collect` covers
the remaining downloads and remote cleanup. `verify` includes checking
local evidence and counting the bytes in stage directories.
A cache hit prints its own lookup time and leaves the original report intact.

The timeline uses the worker clock. Read a row from left to right.

| Column | Meaning |
| --- | --- |
| Start | Start of execution relative to worker startup. |
| Dep | Time until the prerequisite stage finished. Shared readers wait for the build only. |
| Queue | Time after becoming eligible until requesting host resources, shown as `.`. |
| RAM | Time waiting for memory admission, shown as `~`. |
| Run | Command wall time including checkout and scope handling, shown as `#`. The stage result above also includes RAM admission and result checks. |
| Jobs, CPU-s, Avg | Requested parallel jobs or guest vCPUs, measured CPU seconds for the entire scope and CPU seconds per second of execution. |
| Peak | Peak cgroup memory in MiB, including file cache. |

The worker reads `cpu.stat` and `memory.peak` before each transient scope
exits. It samples concurrent `memory.current` for this run about once per
second. Short spikes can be missed. The mean CPU count for the run divides
total measured stage CPU seconds by worker elapsed time, including idle
periods. The percentage uses the worker CPU budget. Missing counters appear
as `-`, and missing CPU samples suppress the aggregate. Timings and resource
counters do not participate in the verdict or the reuse decision.
Analyzer rows show the longest verified invocation and driver phases,
up to three slow operations from `slowest_operations`, and mean occupied slots
when reported. Occupied slots include I/O waits. Phases can overlap and
must never be added to host CPU or wall time.

## Keep detailed analyzer logs

The worker calls `report pack` for terminal attempts, including failed ones.
Transfer `<stage>/invocation.tar.zst` intact. It carries the complete invocation,
including native logs. The public CLI verifies the invocation, per-tool runs,
source coverage and findings. Use the CLI to read them. If packing fails, the original
directory travels with the incomplete report for diagnosis.

On exit 2, `report verify --format json` can return a v1 error. The stage
shows the state and available failure details, including the input, profile,
batch, native status and log. A missing result or interrupted check cannot
certify a failure or a pass. Run informational policy audits on demand
from the archive. A normal scan omits `--audit`.

Use the pinned CLI from the harness checkout. Set `CURRENT` and `PREVIOUS`
to archives for the same analyzer. For example, inspect Cppcheck
diagnostics and compare policies with a previous run.

```sh
kit=vendor/osa-k/osa-k
"$kit" report findings --run "$CURRENT" --analyzer cppcheck --format json
"$kit" report findings --run "$CURRENT" --analyzer cppcheck --grouped
"$kit" policy audit cppcheck --run "$CURRENT" --baseline "$PREVIOUS" --format json
```

Each `report verify --format json --examples 3` call provides the verdict,
phase timings and up to three active examples. The summary distinguishes
active findings from native occurrences (total, active and suppressed).
Repeated hits can share one example. Use `report findings` for the full list.
For Coccinelle, inspect `coccinelle.skipped_rules` for rule paths and reasons.
With a baseline, `comparison.skipped_rules.added` and `.removed` describe
changes to that list. A rule can leave the list when its file disappears.
Use `comparison.coverage_limits` for macro coverage. A non-comparable
baseline cannot establish equivalent coverage.

Omit `--baseline` for a single audit. The audit is informational and can
describe a failed scan. A native declaration with `matches: null` has no
observation. Keep it distinct from a declaration with zero matches.

For diff reports the CLI checks the resolved `selection.base_commit.output`
against the canonical base in `artifacts/sources.json`. A moved branch name
alone cannot identify the base. Input digests can change with absolute build
paths. Inspect `comparison.differences` separately from diagnostic changes.

## Reuse a local report

Use `--reuse` to return the latest applicable PASS or FAIL. A miss or
incomplete attempt starts a new run. Use `--fresh` after repairs. A clean
committed snapshot, matching plan, execution digest, profile, host settings
and verified evidence are required. The base must match for `ori check`.
The runner also checks the host fingerprint and applicable probe results.

Project check reports live at `$XDG_STATE_HOME/ori-check/PROJECT/SHA/`.
After `ori branch rewrite`, the clone records the original tip,
final tip, base and preserved tree. Lookup follows these records only on
the same series base and verifies both Git trees. It checks native evidence
against the commit that ran (`checked_head`) and reports the final commit
as `head`. Build metadata such as an embedded commit ID still describes the
original build. Use `--fresh` to test a binary built from the new commit.

Only a verified PASS can transfer. A matching newer failure or incomplete
attempt on either tip blocks the older PASS. An unrecorded rewrite or a
change to the base or tree requires a check of the new input. A publication
still pins the final local and remote refs and requires a full `ori check`
report. Analyzer reports cannot authorize a push.

## Verify or recover a snapshot

The [finalization](../skills/ori-series-finish/SKILL.md) and
[OSA-K](../skills/ori-series-osak/SKILL.md) skills describe how to handle failures.

To verify a committed PASS locally, supply the final SHA and series base.
Use `--require osak` for an analyzer report and include `--only` only for
the original named selection.

```sh
ori report verify DIR --head SHA --base BASE
ori report verify DIR --head SHA --base BASE --require osak --only csa,clang-tidy
```

For a run with local edits, `input.json` identifies the checked snapshot and
its `working_changes`. A failed run with `snapshot != head` saves Git packs
under `repair-packs/`. To recover that exact input, including captured
submodules, choose an unused worktree path and run

```sh
ori snapshot restore DIR --worktree NEW_PATH --json
```

The command verifies the commit, base, tree and submodules and creates a
detached diagnostic worktree. Its JSON result includes the original committed
`base` and the temporary snapshot SHA in `head`. Inspect the diff between
them, then develop the fix on a clean worktree at `base`. Select only the
intended changes, including any needed submodule edits, and rerun the check
on the final commit. Delivery, rewrite acceptance and MR publication reject
history containing the reserved commit subject `Snapshot working tree for local validation`.
This includes the ancestry of submodule revisions introduced by intermediate
patches. Delivery checks local objects. Publication checks the revisions
fetched from the URLs declared by each patch.
The packs stay with the failed report for repeat recovery. Clean snapshots
and successful runs need no repair packs.

## Prepare the hosts

### Native Fedora hosts

The host administrator prepares the tools and dependencies before the
first run. Choose a host reachable through noninteractive SSH. Give the
checking account access to Git, Make, rsync and Python 3. Verify that it
can create transient systemd slices and scopes. For example, after
substituting your destination, check the tools from the workstation.

```sh
ssh -o BatchMode=yes worker.example.org 'command -v git make rsync python3 systemd-run systemctl busctl'
```

This checks command discovery. The runner probes the actual runtime.
All hosts need cgroup v2 with CPU and memory control, `busctl`, `systemd-run`
and `systemctl`. The host probe verifies a one-CPU quota on a temporary slice and
a 1 GiB memory limit on a scope inside it.

For ori-harness, install the [test prerequisites](../CONTRIBUTING.md#check-a-change).
Both harness submodule revisions must be available on the workstation.

Install the project's [lint tools](PROJECTS.md#configure-worker-lint) on
the host. Provide `uvx` with access to the pinned Ruff release for projects
using Ruff. Before transferring sources the runner checks for these programs
and the declared tools of each command. A missing tool disqualifies the host.
For kernel guests, install matching headers, a bootable kernel with KUnit,
QEMU, KVM, virtme-ng, virtiofsd and the guest module tools. The selected
project controls its build inputs, suite inventory and evidence requirements.

#### Install the analyzers

To prepare a Fedora host for all seven analyzers, copy the standalone
[install_analyzers.py](../tools/install_analyzers.py) helper to the host
and run it as the checking account with Python 3.14 or newer. It uses sudo
for DNF when needed. The controller never runs this step during a check.

```sh
python3 install_analyzers.py install
python3 install_analyzers.py status --details
```

| Analyzer | Source |
| --- | --- |
| Sparse, Smatch, Coccinelle (`spatch`) | Built from each upstream Git `master` |
| Cppcheck | Fedora `cppcheck` 2.22 or newer |
| Clang Static Analyzer (CSA) | Fedora `clang` |
| clang-tidy | Fedora `clang-tools-extra` and `python3-pyyaml`, checked for `yaml.CSafeLoader` |
| Checkpatch | Bundled with OSA-K. The host provides Git, diffutils and Perl with `JSON::PP`. |

Use `check-updates` to inspect the six external tools. Update Checkpatch
by [updating the OSA-K pin](../CONTRIBUTING.md#update-the-pinned-osa-k).
Repeat `install` to update the RPMs, refresh the links and build changed
sources. Use `rebuild` to
force fresh source builds. The runner prepends `~/.local/share/osa-k/bin`
to `PATH`. Install the selected project's additional headers separately.
See [OSA-K's recommended sources](https://github.com/lnocturno/osa-k/blob/main/doc/INSTALLATION.md#recommended-sources).
Check the SSH user's environment with `project probe` after provisioning.

For scans the controller sends the
[workstation's driver snapshot](#install-on-the-workstation) with the project snapshot.
