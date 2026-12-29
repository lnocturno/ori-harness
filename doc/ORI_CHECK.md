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
| Preview the current worktree | `ori check plan` |
| Preview a registered checkout's local HEAD | `ori check plan --project NAME` |
| Run checks from any directory | `ori check --project NAME` |
| Scan a registered project | `ori osak --project NAME` |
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
test -e "$config_dir/config.toml" || cp tools/config.example.toml "$config_dir/config.toml"
```

Edit `$config_dir/config.toml`. For a first host you can use
just these tables. Replace `worker.example.org` with your SSH destination
or an alias from your SSH configuration.

```toml
default_host = "primary"

[hosts.primary]
ssh = "worker.example.org"
```

The [full example](../tools/config.example.toml) sets the shared KUnit
VM size and adds a second host with per-run ceilings. For scans
keep `vendor/osa-k` at the pinned revision and use Python 3.14+ with
`compression.zstd`. See [what is transferred](DATA.md#worker-inputs).

## Run your first check

In the bound project, inspect the plan. For `ori-harness` expect `lint`
and `python`. Planning requires local source objects and runs without
contacting a host.

```sh
ori project config . --require check
ori check plan
```

From any directory, `ori project config NAME` links to the plans supported
by the registered checkout. For a linked worktree, use `ori project config .`
inside it. Both previews resolve the selected snapshot locally.

```sh
ori check plan --project NAME --extended
ori osak plan --project NAME --extended
```

Read **Requires** as a dependency. Independent stages run in parallel.
A blocked prerequisite can prevent its readers from running. The check
preview counts changed files between the base and snapshot. An empty diff
leaves builds and tests in the plan. Use `--extended` for configured linters,
Checkpatch policies, command arguments and KUnit templates. The worker
resolves runtime values such as `{jobs}`. Inspect actual prerequisites with
`ori host doctor --project NAME --extended`.

Plans and runs share [source selection](#choose-the-source). In `--json`,
each entry of `plan` has a stage `name`, display `group`, `action` and
`after` (the prerequisite name or null). Extended details such as `argv`
and `lint` belong to the relevant stage. Put options after `plan`.
Host, resource, report and reuse options apply only to execution.

Once the host is ready, check local prerequisites and run the committed
revision. To preview that exact input from the current worktree, use
`ori check plan --ref HEAD`.

```sh
ori project doctor .
ori check --ref HEAD
```

The runner uses `~/.config/ori-check/config.toml` by default, or
`$XDG_CONFIG_HOME/ori-check/config.toml` when set. Use `--config FILE`
for a single invocation. The runner shows the project, source and host
before checking for a saved report or contacting the host. A fresh run
also prints the local report directory and full snapshot ID. Open
`report.txt` to inspect that snapshot. For a failure, start with the
[first affected stage](#read-the-result).

### Choose the source

Use the same arguments for `ori check` and `ori osak` with or without
`plan`. Remove `plan` and any display options (`--json`, `--extended`)
to run the selection on the configured host.

```sh
ori check plan --project NAME
ori check --project NAME

ori osak plan --project NAME --only csa,clang-tidy
ori osak --project NAME --only csa,clang-tidy
```

| Arguments | Source |
| --- | --- |
| None | Current worktree, including local edits |
| `--repo PATH` | Worktree at PATH, including local edits |
| `--project NAME` | Local HEAD of the registered primary checkout, excluding edits |
| `--ref REV` with any of the above | Commit resolved in the selected checkout, excluding edits |

Choose either a project name or a path. Omit the selector for the current
worktree. Even inside a linked worktree, `--project NAME` selects the
primary checkout. Its HEAD can be on a topic branch. Neither command
fetches or switches branches. Each invocation resolves its own input.
Pass the same `--ref SHA` to both commands to pin a commit across calls.

The **Source** row shows the starting commit and identifies local changes.
In preview JSON, `ref` is null for a worktree, `HEAD` for the default named
selection, or the explicit revision. `branch` identifies an attached branch
for HEAD or worktree selection. Compare `head` with `snapshot` to detect a
temporary commit. Check plans also identify the resolved `base` and either
the explicit `base_ref` or the branch used for the automatic merge base.

The controller resolves the revision once, including for local branches you have
not pushed. With `--reuse`, a cache miss runs the same commit used for the lookup
even if the branch moves. The selected host receives that commit and its recorded submodule revisions.

A clean worktree uses `HEAD` directly. For local changes,
the controller makes a temporary commit containing the current contents of tracked
files, deletions, nonignored new files and changes inside initialized submodules.
The source branch and index stay intact. For an uninitialized submodule,
the recorded gitlink must be available in the clone's local submodule storage.
A file or symlink in place of a submodule directory stops a worktree check.
Worktree checks stop on `assume-unchanged` entries or populated paths marked
`skip-worktree`, including in initialized submodules. Clear those flags to
include edits or use `--ref HEAD` to check only committed files.

In `input.json`, `ref` is
the effective revision or `null` for worktree mode. `head` is its starting commit,
`snapshot` the checked commit, and `tree` its Git tree.
Project-defined gitlink fields record additional submodule revisions.
`working_changes` lists paths that differ between `head` and `snapshot`.

## Choose a host

Every invocation of `ori check` or `ori osak` uses one configured host for
the entire plan. Set `default_host` to the name in a `[hosts.NAME]` table.
Pass `--host NAME` to choose another host for one invocation. Each name
must have a unique SSH destination. The runner rejects unknown settings
and stops if the selected host cannot run the plan.

```sh
ori check --host shared --ref HEAD
ori osak --host primary --ref HEAD
```

The selected host must support a transient systemd slice with a scope inside
it. A shared compilation database also requires private mount namespaces.
Plans with KUnit require KVM and QEMU. The controller records the host probe
in `_worker/capabilities.json`, including `stage_runtime` and `private_mounts`.

Source delivery uses `rsync` over SSH. The controller prepares a Git pack
for the project and each submodule once per run. The selected host imports the packs and
checks out the pinned commits, preserving the available history of shallow
project and submodule clones. A transfer failure is recorded for that host.

### CPU and memory sharing

Each `ori check` or `ori osak` run gets its own transient slice under
`oricheck.slice`. Each stage runs in a scope inside that slice. By default
the run can use all CPUs in its affinity mask. Its memory limit is physical
RAM in whole GiB minus one sixteenth rounded up, with at least 2 GiB left
for the host. This calculation uses capacity, independent of current load.

Use the optional `[hosts.NAME.systemd]` table to control runs on a shared host.

```toml
[hosts.shared.systemd]
CPUQuota = "800%"
MemoryMax = "16G"
CPUWeight = 100
```

| Property | Meaning | Override for one run |
| --- | --- | --- |
| `CPUQuota` | Total CPU time. Use a positive whole percentage. `100%` is one CPU, `250%` is 2.5 CPUs. | `--cpu-quota 250%` |
| `MemoryMax` | Hard memory limit across all stages. Use a positive integer followed by `M`, `G` or `T` for binary units. | `--memory-max 12G` |
| `CPUWeight` | Relative share among competing runs, from 1 to 10000. The default is 100. | `--cpu-weight 50` |

Command-line limits can only lower the host settings. The command-line
weight replaces the configured weight. Systemd shares CPU time across
the stages of a run and enforces the total quota. There is no child CPU
quota when the full affinity mask fits.

An administrator can limit all concurrent runs together on `oricheck.slice`.
The harness reads the parent CPU quota and memory limit during the probe
and uses the tighter limits for both `ori host doctor` and job admission.
The parent stays under administrator control. Per-run ceilings alone cannot
guarantee free memory when multiple runs overlap. The effective budget is
recorded in `statistics.worker.budget` in the summary, in CPU percent, bytes
and relative weight.

The optional `[kunit]` table sets `cpus` and `memory_gib` for one VM across
all hosts. Both default to 8. Override the size for one check with
`--kunit-cpus` and `--kunit-memory-gib`. The guest needs its full vCPU count
and one additional GiB for QEMU. A smaller run budget blocks KUnit.
Checks without a VM and OSA-K scans ignore the configured VM size.

Each independent `ori check` build or test command can use one job per
physical core in the worker's CPU affinity mask, up to the effective CPU
budget rounded up and the command's `max_jobs`. Linux reports the logical
CPUs on each core through `core_cpus_list`. Each CPU with unavailable
topology counts separately. On a host with 40 threads across 20 cores,
the module gets `-j20` even when other builds and lint start alongside it.
A quota of `850%` reduces the pool to nine jobs. This controls parallelism
without reserving CPUs for any stage.

Lint runs in a private checkout. Its pool also respects the number of
configured commands and only launches workers for selected commands.
Each diff Checkpatch stage uses one job. The KUnit VM starts after the
module build and keeps its configured vCPU count. Within a check, builds,
test commands and lint have weight 1000, diff Checkpatch has 10000 and
the guest has 100. Changing the build width leaves these weights unchanged.

OSA-K reads the worker count once at startup. Its planner divides the
CPU budget among parallel tools with the same prerequisite, rounding up
and respecting each tool's `max_jobs`. On a 40-CPU host with all seven
scans, the export and three independent parallel scans each get ten jobs.
Checkpatch requests one. The three database readers get fourteen jobs
each as soon as the export completes, even if other scans are still busy.
Smaller analyzer pools receive more relative CPU weight within a scan.
Running multiple projects on one host increases contention and memory use.

## Monitor hosts

Use the following commands from any directory. Replace `primary` with a
host name from `[hosts.NAME]`.

```sh
ori host config
ori host config primary
ori host doctor
ori host doctor primary --extended
ori host doctor shared --project scst
ori host doctor --osak
ori host doctor primary --osak --project scst
ori host status
ori host status primary --watch
ori host status primary --json
ori host stats --runs
ori host stats --runs failed --project engine --since 24h
ori host stats --since 7d
ori host stats --project engine --stages
ori host stats --since 24h --hourly
ori host stats --project engine --json
```

### Inspect the host configuration

`ori host config` reads only the local TOML file. It shows the default
host, the shared KUnit VM size and one row per host. Add a host name to
show only that entry. **Host** names the
entry for `--host`. **SSH target** is its connection destination. The
[systemd properties](#cpu-and-memory-sharing) apply to one run. An omitted
ceiling appears as `auto` and the default CPU weight is 100. JSON shows
only explicitly configured properties in each host's `systemd` table.

### Compare readiness

`ori host doctor` opens one SSH connection per distinct target in parallel.
Hosts are columns. A check mark means ready, a cross means blocked and `?`
means unknown. Narrow terminals show successive groups of hosts. **Ready**
counts eligible hosts across the whole selection. Use `NO_COLOR=1` to disable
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
  The doctor checks the configured VM size against each host’s budget.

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

`--json` returns each host’s access, runtime and project decisions, selected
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
Use `--json` for a single snapshot. An unavailable target, missing live
snapshot or failed disk measurement gives `INCOMPLETE` and exit code 2.
Other hosts and available measurements stay visible.

The Busy CPU cell shows `Connecting` until the first reading. `Timeout` means
SSH timed out or the reader produced no snapshot for ten seconds. SSH has
a two-second connection timeout. `Offline` indicates a network or name
resolution failure. `Error` covers authentication, SSH configuration and
reader failures. Run `ori host status NAME` for the diagnostic below the
table. JSON includes each host's `state` and the diagnostic in `error` on failure.

| Field | How to read it |
| --- | --- |
| Busy CPU | Logical CPUs busy across the whole machine, divided by the online CPU count. Excludes idle, I/O wait and steal time. |
| ORI CPU | Sum of current CPU use by visible runs under the SSH account. Host and run sample intervals can differ. |
| RAM GiB | Available / total memory from Linux MemAvailable and MemTotal. Run and stage GiB show cgroup memory including file cache. |
| Disk GiB | Free / total space on the filesystem containing `/var/tmp`, where checks and scans create their workspaces. |
| PSI % CPU/Mem/IO | Linux pressure stall information, the ten-second `some` average for each resource. Higher values mean more time with at least one task waiting. |
| Check/OSA-K | Number of active project checks and separate OSA-K scans, including named selections. |
| Done | Completed stages out of the expected total. Early failures remain visible while other stages run. |
| Jobs, CPU now, Avg | Requested stage parallelism, CPU use over the last interval and average occupied CPUs since the stage started. |

A dash means no measurement. In JSON, `disk_free_bytes` and `disk_total_bytes`
are null if the filesystem query failed. See `disk_error` for the reason.
Elapsed time is in minutes and seconds.
The live table covers the worker process, from startup through execution.
The worker updates a snapshot in its temporary workspace under `/var/tmp`
about once a second. The reader requires
a held worker lock and a snapshot at most five seconds old. It can see runs
from other workstations using the same account. The three recent results
come from local telemetry on this workstation, latest finish first.

### Compare runs over time

`ori host stats` works offline. The default window is seven days. Use a
positive number of minutes, hours or days with `--since`. The command
selects runs started in the window. `--project NAME` selects a project
by its recorded name, even outside a checkout. All SSH targets with
matching runs appear in the output.

Use `ori host stats --runs` for individual results, newest finish first.
Select `--runs failed` for FAIL results only. Snapshot links open report
directories. JSON returns absolute paths in `runs[].report`. The time
and project filters apply to this view too. Use `--hourly` and `--stages`
with aggregate statistics. [`ori storage`](DATA.md#local-files) counts all
default run directories, including interrupted attempts.

- **Active** counts time with at least one selected worker phase on the
  target. **Overlap** counts the part with another worker active. **Peak
  runs** is the largest simultaneous count during selected work. Each
  interval counts once. Runs from other projects and those already in
  progress at the start of the window still contribute to contention.
  Intervals use the workstation's [controller phases](#read-the-timing-breakdown).
- **Samples** counts distinct target seconds measured during selected
  runs. **Busy %** averages those readings. **≥90%** counts samples at
  or above 90% busy. **Min RAM** and **Min disk** show the lowest
  available memory and free space on the filesystem containing `/var/tmp`,
  in GiB. If several runs sample the same second, both minima include all
  observations. CPU and PSI use one reading per second. `--hourly` breaks
  these values down by local hour. Unsampled time gives no evidence about
  idle capacity.
- Tables group runs by project, scope, stage inventory, effective CPU and
  memory limits, weight and KUnit VM size. **P50/P90/P95** describe successful
  end-to-end durations. **Avg CPU** is the median of those runs' average
  CPU counts. **Last** counts which stages finished last.
- **Peak GiB** is the largest sampled run peak. **CPU-h** sums measured
  stage CPU time across all outcomes. **Covered** counts runs with complete
  CPU measurements out of all runs. **After fail** sums worker time after
  the first failed stage in runs with a final FAIL and recorded timings.
- **Other runs** groups successes by observed overlap. Any concurrent
  scan takes precedence, with the maximum number of other simultaneous
  scans shown. Otherwise the count refers to other checks. **Vs alone**
  compares median duration with the same group's isolated runs. Compare
  the counts and plans before attributing a slowdown to another run.
  Inputs, tool versions and unrelated host load can also differ.

`--stages` shows timed stages of successful runs, slowest median first.
Each job count gets a separate row. P50 and P95 measure execution in seconds,
excluding waits. **Queue ms** is the median scheduler wait after prerequisites
finish. **Avg CPU** is the median of CPU seconds divided by execution seconds.
**Peak GiB** is the highest recorded stage peak. Parallel stages overlap,
so adding their times overstates elapsed time. Missing counters do not
contribute zeroes.

### Reuse telemetry

For automation, `ori host stats --json` always includes hourly measurements
in `hosts[].hours` and stage metrics in `hosts[].groups[].stages`. Durations
are in seconds and memory and disk sizes are in bytes. Use `cpu_samples`
and `memory_samples` to check stage coverage and `disk_samples` to check
disk coverage. Stage rows also include median dependency wait and P90.

Each fresh check or OSA-K scan with a final verdict writes a versioned
`telemetry.json` beside `summary.json`. Version 1 records the project,
snapshot, SSH target, result, controller times, budget, VM size and stage
measurements. The optional per-second samples live in `_worker/usage.jsonl`.
Telemetry has its own format independent of the verification schema.
Failure to save telemetry leaves the check verdict intact.

History begins with the first fresh run using this format. Both local views
read each project's `check` and `osak` directories, including those of offline
projects. Reusing an existing report adds no run. Custom output directories,
runs from other workstations and attempts without telemetry are outside this history.
Unsupported or corrupt records and malformed samples produce partial
statistics with exit code 2. A missing optional measurement appears as a dash.

## Standalone OSA-K analysis

In a bound checkout whose adapter supplies `OSAK`, [`$ori-series-osak`](../skills/ori-series-osak/SKILL.md)
resolves all active findings, including those on the base branch. It commits
fixes or justified exceptions for false positives locally and reruns the
same selection until PASS with zero active findings. It prepares the
committed series once after that PASS. Ask for a report only to leave the
code and history unchanged.
The CLI runs analysis and produces reports without editing the source.

```sh
ori osak plan --extended
ori osak plan --only csa,clang-tidy --json
```

For reports pinned to the current commit, use the same explicit `--ref HEAD`
when previewing and running.

```sh
ori osak --ref HEAD --host primary --fresh
ori osak --ref HEAD --only csa,clang-tidy
ori osak --ref HEAD --only smatch
ori report verify --require osak
```

To include local edits, omit both `--project` and `--ref`. The default runs all analyzers
enabled by the selected snapshot. The adapter sets `check.config_dir`
when its policy lives outside `scripts/analyzers`. This plan excludes
project tests, guests and lint. Scans may still cover test sources.

Pass comma-separated analyzer names together. Each selected analyzer runs
a full scan of its configured inputs. Standalone Checkpatch scans tracked
sources. The Checkpatch stages in `ori check` inspect the series diff.
`--extended` identifies the pinned kit, policy directory, requested
compilation targets, Kbuild checks and fixed job limits. A dash in
**Max jobs** means the analyzer has no fixed cap. Targets describe planned
inputs. Consult the report for actual coverage.

The export, Checkpatch, Coccicheck, Sparse and Smatch start independently.
Only CSA, clang-tidy and Cppcheck wait for `analyzer-build`. They share
one read-only `compile_commands.json` and its manifest. A selection with
no database consumers skips the export. Check `plan` for the actual
dependencies, which come from the pinned OSA-K version.

The complete selection has scope `osak`. An explicit list has scope
`selected`. With `--reuse`, a selected PASS applies only to the same set of
analyzers. It cannot certify a full scan. Without `--reuse` scans run fresh.
The standalone history lives at
`${XDG_STATE_HOME:-$HOME/.local/state}/ori/projects/PROJECT/osak/SHA/`.
Project checks and publication use separate evidence.

## Select checks

`ori check` runs the entire project plan and reports scope `check`.
Each kernel adapter supplies its own guest command and verifies the
suite inventory in the result. Use `ori check plan`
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

Default reports live under `$XDG_STATE_HOME/ori/projects/PROJECT/` in
`check/SHA/` or `osak/SHA/`. All worktrees of a project share these reports.
`--output DIR` selects a parent directory outside the checked worktree. During the
run, `progress.json` lists expected stages, the SSH target and results received
so far. The controller records the resolved stages and dependencies in
`input.json` with the host name and SSH target before admission. Both `input.json` and `summary.json` identify the `project`.
The selected host, remote path and effective limits go into
`assignment.json`. After the run, `summary.json` records the overall status and any problems.
If setup stops before a normal report is available, check for `harness-error.json`.

If host admission fails, `report.txt` records the reason and the run ends
with `INCOMPLETE`. During execution Ctrl+C requests cancellation and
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
uses the run's `--timeout`. The worker watchdog allows one such interval
plus 90 seconds. Only a new stage completion resets this deadline. Periodic scheduler messages do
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
| Queue | Time between becoming eligible and starting execution, shown as `.`. |
| Run | Command wall time including checkout and scope handling, shown as `#`. The stage result above also includes result checks. |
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
committed snapshot, matching plan, execution digest, host name, SSH target,
run settings and verified evidence are required. Changes to other hosts have
no effect on reuse. The base must match for `ori check`.
The runner also checks the host fingerprint and applicable probe results.

Project check reports live at `$XDG_STATE_HOME/ori/projects/PROJECT/check/SHA/`.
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

`ori report verify` checks the latest applicable report for committed HEAD
in the selected checkout. Local changes are excluded. Supplying a report
directory selects the evidence and leaves the expected revision unchanged.

Use `--ref REV` for another local commit and `--base REV` to require a
specific series base for a check. Both accept Git revisions such as a
branch, tag, SHA or `HEAD~1`. For a prepared series, pass the saved full
SHAs and `--branch BRANCH` to detect branch movement.

Use `--require osak` for an analyzer report. Repeat the original `--only`
list for a named selection. Use `--host NAME` to require a specific host
in the recorded result.

```sh
ori report verify
ori report verify --project NAME
ori report verify --repo PATH --ref topic --base main
ori report verify DIR --ref SHA --base BASE --branch BRANCH
ori report verify --require osak --only csa,clang-tidy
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
and `systemctl`. The host probe verifies a 50% CPU quota, weight of 200 and
a 2 GiB memory limit on a temporary slice, plus a 1 GiB memory limit on a
scope inside it.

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
