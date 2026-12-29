---
name: ori-series-finish
description: Run the full project plan and repair all failures until PASS with zero outstanding issues. Prepare the local series once at the end.
---

# Finish a local series

Run `ori project config . --require check --json`. For an explicit report-only
request, run `ori check --reuse` on the requested input and return the
result without edits, commits or series preparation. Use `--ref REV` for
a commit or omit it to include worktree edits. Preview with `ori check plan`
using the same source selection.
For an explicit rerun, replace `--reuse` with `--fresh` from the first check.

For repairs, pin the topic branch, its current tip and the series base.
Use the values and constraints from [publication](../ori-mr-publish/SKILL.md)
when supplied. Otherwise use the unique merge base with the target branch.
Preserve unrelated edits and respect any pinned SHA or limits on rewriting.
Stop on an ambiguous range or unexpected branch movement.

## Check and repair

1. Run `ori check --reuse --base BASE --ref SHA` on the current committed
   tip. Keep the requested host and resource limits. Use the full project plan
   without adding separate builds, tests or OSA-K scans.
2. Trace failing stages to their logs. Resolve every reported problem,
   including defects already present on the base. Append focused local
   commits using [ori-dev](../ori-dev/SKILL.md). Keep independent fixes
   separate and leave commit ordering and folding until the end.
3. After repairs, use `--fresh` on the new tip.
   Repeat until the full plan passes with zero outstanding issues. Require
   clean lint, no build warnings or errors and no failed or missing required
   tests. Never drop checks, weaken tests or accept INCOMPLETE. If blocked,
   preserve the work and explain the cause and remaining failures.

## Prepare the passing series

Only after PASS, run [ori-series](../ori-series/SKILL.md) once on the same
base and the passing tip. Supply the report directory and scope `check`.
Verify the result locally as described in [report verification](../ori-series/SKILL.md#verify-a-passing-report).
A history rewrite alone needs no new worker run.

Return the base, checked and final SHAs, host, verdict, report directory,
reuse, elapsed time and repairs. Only a verified PASS can proceed to
publication. Never push, publish or merge in this skill.
