---
name: ori-scst-kernel-update
description: Inspect or refresh the SCST nightly kernel support list and its derived regression and RPM matrices using official upstream and distribution sources.
---

# Refresh the SCST kernel inventory

Run `ori project config . --require dev --json` in the requested clone. Require
`project` to be `scst`. Read its `guide`, the selected revision's `AGENTS.md`
and `CONTRIBUTING.md`. For an inventory or plan, stay read-only and report
candidates. Change the tree only for an update request.

## Pin the input

Inspect local branches, worktrees, remotes and divergence. The usual branch
is `nightly/update`. Honor an explicit branch or base. Resolve the intended
tip from Git and record its full SHA as `start`. If a local branch is absent,
use its confirmed remote tracking tip or an explicit starting revision.
Do not invent a similarly named branch.

For edits follow `$ori-dev` with that starting revision.
Keep the caller's checkout intact. Fetch the requested refs and rebase only
as requested. Preserve branch-only fixes and check patch equivalence for
skipped commits. Delivery fast-forwards an existing free branch. If a rebase
would replace its history, keep the rebased series on a fresh result branch
under the configured prefix and report both tips.

## Establish the changes

Read `nightly/conf/nightly.conf`, `.github/kernel-matrix.conf` and
`scripts/kernel/kernel-matrix` at the pin. `ABT_KERNELS` owns exact versions.
The GitHub configuration selects the regression subset and defines RPM targets.

From the SCST root run the [upstream reader](scripts/upstream_candidates.py).
Set `skill_dir` to the directory containing this skill and `start` to the
commit whose inventory you are refreshing, after any requested rebase.

```sh
python3 "$skill_dir/scripts/upstream_candidates.py" "$start"
```

The reader compares the [release feed](https://www.kernel.org/releases.json)
with kernel.org archive indexes, including final point releases of retired
series. Review differences between feed and archive. Check the actual
tarball or base tarball and patch URLs used by `scripts/kernel/kernel-functions`.
Exclude RCs and linux-next. Report network failures and unconfirmed versions
as incomplete coverage.

For distribution kernels use the [RPM source guide](references/distributions.md).
Preserve distribution, release, baseline, package and UEK generation.
Record retrieval dates, versions and source URLs for the proposed changes.

## Trace a failure exposed by the refresh

Record the SCST commit, kernel package and build mode. Compare the last
working headers with the first failing ones. Check upstream, stable and
distribution history for the commit that changed each affected API.
Follow the kernel compatibility guidance in the selected SCST revision's
`scst/AGENTS.md`.

If only an in-tree patch fails, compare the original condition with the
output of `scripts/kernel/specialize-patch`. For a requested fix, correct
the component responsible and add regression coverage there. Keep a
generator fix and its test under `scripts/kernel/`. Commit fixes before
the inventory update.

For requested boundary checks, compare the active definitions after
preprocessing at both releases. Include patches from the default and
`-n` modes of `scripts/kernel/generate-kernel-patch` and vary unresolved
vendor or ABI markers. Report simulations, builds with real headers and
untested combinations separately.

## Apply and deliver

- Update only confirmed versions in scope. Preserve ordering, options
  (`-4`, `-f`, `-u`, `-p`) and selectors. For a requested new upstream
  series also add its regression selector. Report other new series and
  distribution releases for separate consideration.
- Keep exact versions in `ABT_KERNELS`. Review the combined diff for changes
  to selector resolution, RPM policy or unrelated artifacts. Separate the
  `nightly build:` refresh from any requested product fixes.
- For explicitly requested matrix validation run `bash scripts/kernel/kernel-matrix regression`
  and `bash scripts/kernel/kernel-matrix rpm` on the committed candidate
  with Bash and jq. Check unique resolutions, version changes, unchanged
  distribution identities and the intended set of RPM targets. Run builds,
  tests and other extra checks only as requested.
- Deliver through `ori-dev` once. When `ori check` runs, worker lint checks
  changed sourced configurations and their matrix consumer. Preserve the
  existing ignore policy.
  Report the branch, base, head, changes, sources, unresolved entries and
  checks actually run. Distinguish matrix generation from compilation and CI.
  Leave publication to a separate explicit request.
