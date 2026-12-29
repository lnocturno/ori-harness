# Develop SCST

The bundled [SCST adapter](../projects/scst/project.toml) targets
[SCST-project/scst](https://github.com/SCST-project/scst) on GitHub.
Use a separate clone with a local `master` branch. Run setup from the
[installed harness checkout](INSTALLATION.md#install-the-commands) and
replace `../scst` with the path to that clone.

```sh
python3 install.py setup --project scst --repo ../scst --branch-prefix 3.11/alice
ori project doctor scst
```

Replace `3.11/alice` with your result branch prefix. The
SCST manifest requires the top-level
`Makefile`, `scst/include/scst.h`, `.conform.yaml` and
`scripts/policy/project.json`. Use `$ori-dev` and `$ori-series` in the
clone. The series base defaults to local `master`. Binding registers the
primary clone in the local project registry.

Setup links both SCST maintenance skills
under `~/.agents/skills/`. Only SCST checks for these links during
`ori project doctor`. After adding a skill, repeat the SCST setup command above
and start a fresh chat. The kernel inventory
reader uses Python and HTTPS access to kernel.org. QLogic imports require
complete local SCST and Linux history and the tracker in the SCST tree.

For remote checks, [provision the host](#scst-host).
Run `ori check plan --ref master` in the bound clone to preview the
builds and KUnit.

For publication and review, [connect GitHub](INSTALLATION.md#connect-github).
The bound target is `SCST-project/scst`.
Publishing requires permission to push the topic branch and open a PR
in that repository. Configure a single fetch URL and push URL for `origin`
using HTTPS or SSH. Both must identify `SCST-project/scst`.
Review also covers PRs from contributor forks.

Use `ori project config . --require publish` to inspect the binding and
guide. `$ori-mr-publish` can draft text locally. For review, run
`ori project config . --require review`. Use `ori mr status --project scst`
to see your open PRs and `ori mr review status --project scst` to inspect the review
queue without claiming work. Both views use the latest local observations.
Run `ori mr sync --project scst` to refresh them. The local registry must
explicitly enable scheduled monitoring.

## Maintain SCST

Start in a bound SCST clone. For example,

```text
$ori-scst-kernel-update List upstream candidates for nightly/update without editing.
$ori-scst-kernel-update Refresh existing kernels on nightly/update and check both CI matrices.
$ori-scst-qla2xxx-update Plan the import from the last reviewed Linux SHA to v7.3.
```

The kernel skill compares a
committed `ABT_KERNELS` list with kernel.org releases and archive indexes.
It checks distribution entries against the repositories supported by the
SCST runner. Name new upstream series explicitly. Matrix generation needs
Bash and jq and runs on request.

For a qla2xxx import provide
the Linux mirror, last reviewed upstream commit and release tag. The agent
uses the SCST tracker's history, diff, audit and export commands. Keep
the review record outside both repositories. Imports, merge resolutions and
SCST adaptations remain separate commits on the `qla2x00t-32gbit` series.

Both tasks use local delivery when you request edits.
An existing destination must be free in every worktree and accept a
fast-forward. Request builds, tests or publication separately. Use an audit
to assess a committed change. Inspect accepted findings from audits,
manual reports and deferred reviews with `ori journal list --project scst`.

## SCST audits

Binding SCST registers its primary clone and defaults the repair branch to
local `master`. An existing registration keeps its selected branch. Run
`ori project config scst` to inspect it. A new audit uses committed HEAD
in the selected checkout. Use `--ref master` to audit the local base branch
or name a specific topic.

```sh
ori audit plan --project scst --ref refs/heads/nightly/update \
    --prompt 'Check how nightly versions reach regression and RPM jobs.' nightly/conf
```

The plan selects the revision. Before preparing an audit, assessment or
repair workspace, the harness checks the selected history for the same
private paths as `ori check`.
A committed `scst/src/certs/*.priv` entry blocks export even after deletion.
Uncommitted files stay in the user's checkout.

Assessment uses the original audit SHA. A requested repair starts from the
current registered branch, including when the audit used `--ref`. With
prefix `3.11/alice` the default result is `3.11/alice/audit-scst-RUN_ID`.
The journal keeps a locally repaired finding open until a later editor
confirms the resolution on the registered base.

## SCST checks

The worker checks SCS style, Conform messages and changed sources.
It also builds the core, transport modules and userspace in production
configuration. The worker runs `make kunit-build` in a separate checkout.
The guest runs `make kunit-run KUNIT_LABEL=ALL`. SCST selects and loads
its modules. The adapter checks the reported suites against the KTAP
files and checks teardown and kernel diagnostics. Use `ori osak` for
a separate analyzer run. See the [acceptance procedure](SCST_ACCEPTANCE.md)
when maintaining the adapter.

## SCST host

Start with the [host guide](ORI_CHECK.md). Install Bash, a POSIX shell,
ShellCheck, gofmt, Perl, uv and Conform on the host. The checking
account must find these tools on its `PATH`.

For KUnit and compiler exports provide a prepared kernel tree with `Module.symvers`
and `CONFIG_INFINIBAND=y` or `m` for iSER and SRPT. SCST uses `KDIR` or
`/lib/modules/$KVER/build` with the running kernel as the default. Install
GNU Make, GCC, Bash, OpenSSL, libelf development files, kmod with `modinfo`,
Perl with ExtUtils::MakeMaker and Data::Dumper, and GNU coreutils.
The recursive build uses `nproc`. The worker requires support for
`OMP_THREAD_LIMIT` so each component respects the assigned job count.

For SCST KUnit provide KVM, QEMU, `virtme-run`, a matching boot image,
kernel modules and a prepared development tree for the running kernel.
Enable InfiniBand, `CONFIG_KUNIT_DEBUGFS=y` and built-in or modular KUnit.
The kernel must expose `CONFIG_KUNIT_AUTORUN_ENABLED` and allow manual
suite execution. A modular kernel needs a loadable `kunit` module.
The guest boots with `kunit.enable=1 kunit.autorun=0` and needs debugfs,
kmod, `mountpoint`, `mount`, Python and `dmesg`. Set the host's
`guest_cpus` and `guest_mib` before selecting this job.

Install `uv` with access to the pinned Tree-sitter dependencies for
the SCST style command.

### SCST Smatch

Follow the [analyzer setup](ORI_CHECK.md#install-the-analyzers) and provide
a configured kernel build tree with
`CONFIG_KUNIT=y` or `m`. Install SCST's kernel and userspace build dependencies.
On the host, use the same account as `ori check`. Copy the reviewed
`scripts/sparse_smatch/patches/typeof-address-space.patch` from the target
SCST revision alongside the standalone installer and run

```sh
python3 install_analyzers.py smatch-variant --patch typeof-address-space.patch
```

Upstream Smatch can reject the kernel's `container_of()` type assertion in
`include/net/neighbour.h`. The command builds Smatch from upstream master
with the supplied patch. It uses the build tree's `smatch_data` directly,
so no asset installation patch is needed. The default Smatch remains
available to other projects.

The worker selects `~/.local/share/osa-k/variants/<patch-sha256>/smatch`
for SCST probes and execution. A missing matching build stops Smatch.
Only provision trusted patches. Repeat the command after reviewing a
patch change or to refresh the upstream revision. The check itself never
builds tools from a patch sent with a project snapshot.
