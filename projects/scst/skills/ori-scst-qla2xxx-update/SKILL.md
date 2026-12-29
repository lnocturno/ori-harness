---
name: ori-scst-qla2xxx-update
description: Plan or import a pinned Linux qla2xxx release into SCST's qla2x00t-32gbit driver with the SCST tracker. Keep upstream patches, merge resolutions and SCST adaptations distinct.
---

# Update the SCST QLogic driver

Run `ori project config . --require dev --json` and require `project` to be
`scst`. Read the returned guide and the selected tree's `AGENTS.md`,
`qla2x00t-32gbit/AGENTS.md`, `CONTRIBUTING.md` and
`doc/QLA2XXX-UPSTREAM.md`. Use that revision's `scripts/kernel/qla2xxx.py`
for history, export and tree comparison. Keep planning and inspection
read-only. An import request covers local commits and branch delivery.
Publication, live modules, HBA operations and fabric access require
separate authorization.

## Pin the update

- Inspect worktrees, refs and divergence. The usual SCST branch is
  `qla2x00t-32gbit`. Honor an explicit target and starting revision.
  Follow `$ori-dev` for a detached task and local
  delivery. Keep the original checkout untouched. Rebase only on request.
  Deliver a rewritten series to a free new branch under the configured
  prefix if it cannot fast-forward the original.
- Use a complete local Linux repository. Resolve the requested release tag
  to a commit and compare its peeled SHA with the official Torvalds
  repository. Keep the mirror's checkout and generated files intact.
- Record the initial SCST SHA (`start`), Linux target SHA (`to`), numeric
  release (`version`) and exclusive upstream base SHA (`since`). Establish
  the base from the last fully reviewed update. A provenance marker can
  be a selective import. Investigate reverted or unresolved markers and
  compare the previous baseline before claiming coverage.
- Keep manifests, decisions, reports and logs in a durable directory
  outside both source trees. On resume keep `since` and `to`, pin the
  current SCST tip and use a fresh output directory. Revalidate recorded
  SCST commit IDs after any history change.

From the selected SCST root, set `linux` to the Linux repository. Inspect
these committed snapshots before editing. The tracker's `audit` command
compares source trees locally and does not start an ORI audit.

```sh
tracker=scripts/kernel/qla2xxx.py
python3 "$tracker" history --linux "$linux" --scst-ref "$start" --since "$since" --to "$to" --json
python3 "$tracker" diff --linux "$linux" --scst-ref "$start" --to "$to" --json
python3 "$tracker" audit --linux "$linux" --scst-ref "$start" --to "$to" \
    --kernel-version "$version" --blame --json
```

## Import a reviewed series

For an import, set `bundle` to a new directory under the external record.
Pass `--decisions FILE` to `history` and `export` when resuming reviewed
exceptions. Use the tracker guide's decision format.

```sh
python3 "$tracker" export --linux "$linux" --scst-ref "$start" \
    --since "$since" --to "$to" --output "$bundle"
```

1. Walk `manifest.json` in dependency order. Review mixed-path changes,
   outside dependencies, reverts, trace events and merges, including
   candidates omitted from `series`. Inspect the actual merge resolution
   at its position in history. Examine every parent for an octopus merge.
2. Apply each ordinary import separately with `git am "$patch"`. Exported
   paths are already mapped to SCST. Preserve author, date, trailers,
   the `qla2x00t-32gbit:` prefix and full upstream marker. Resolve conflicts
   against the complete upstream change and the current SCST callers.
   Stage only the import before `git am --continue`.
3. Keep minimal context relocation in the import. Put SCST behavior, target
   integration and any required feature handling in subsequent patches.
   Preserve existing local changes when transplanting by hand. Keep each
   merge resolution separate with its upstream reference. An intermediate
   import can depend on the following adaptation to build.
4. Record `skip` with evidence for an inapplicable change or `resolved`
   with the reachable SCST SHA and rationale for an equivalent change.
   Avoid empty imports. Check the effect of later reverts.

## Account for the final tree

Repeat `history` with the same upstream interval, reviewed decisions and
final committed `--scst-ref`. Repeat `diff` and `audit` at that SHA. Compare
the original and final deltas, inspecting raw and residual hunks and files
present on only one side. Review unknown conditions without inventing
defines. Trace actual behavior through callers and history. Token equality,
version projection and a clean patch application cannot establish equivalence.

Check both qla2xxx and `qla2x00-target/` for changes to IOCB layouts, DMA,
queue wraparound, interrupts, completion ownership, reset and teardown.
Inspect actual readers of interface magic and both sides of shared callback
contracts. Keep this import confined to the selected driver. Check feature
availability against the maintained kernel inventory.

When checks are requested, use `ori check` for the final range. Inspect
worker lint diagnostics without relaxing ignore rules. Run additional
checks only on explicit request.
For tracker tests follow the pinned guide. For a requested build use
separate build state per kernel and include the SCST core and both QLogic
modules. Record the exact SHA and configuration for each result. Keep
fixes separate from imports and reassess the corrected tip.

Report the branch, starting and delivered SHAs, Linux interval, imports,
adaptations, merge decisions, remaining differences, record location and
actual validation. Leave the reviewed boundary unchanged while entries or
material differences remain unexplained.
