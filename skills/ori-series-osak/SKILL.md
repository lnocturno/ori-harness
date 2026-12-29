---
name: ori-series-osak
description: Resolve all active OSA-K findings until PASS with zero active findings. Prepare the local series once at the end. Use report-only mode on explicit request.
---

# Resolve OSA-K findings and finish the series

For a committed series, pin the local branch, input SHA and supplied
series base or unique merge base with the target branch. Stop on an
ambiguous range or unexpected branch movement.

Run `ori osak --reuse` in the bound worktree. Keep the requested host
and resource limits. Use `--ref SHA` for a pinned commit, tag or branch. Omit it
to include local changes. Preview with `ori osak plan` using the same source
and analyzer selection.

The default covers every enabled analyzer. For a narrower request, pass
the exact names together, for example `--only csa,clang-tidy`. Keep that
selection throughout. Use `--fresh` for explicit reruns.

Read `report.txt` and trace active findings to the
[native reports](../../doc/ORI_CHECK.md#keep-detailed-analyzer-logs).
Use `report findings` for the full list when the summary shows only examples.
For an explicit report-only request, return the findings and verdict
without edits, commits or series preparation.

## Repair and recheck

1. Respect user constraints and preserve unrelated edits. Use [ori-dev](../ori-dev/SKILL.md)
   for isolated repairs. For a dirty snapshot, [recover the input](../../doc/ORI_CHECK.md#verify-or-recover-a-snapshot)
   for diagnosis. Commit only intended changes on the original clean base.
   Never deliver a temporary snapshot or use its PASS for a committed series.
2. Resolve every active finding, including those already on the base branch.
   Prefer a code fix. For a confirmed false positive, choose the narrowest
   supported exception and document the invariant that makes the code valid.
   See `vendor/osa-k/doc/EXCEPTIONS.md` in the harness checkout. Never disable
   checks or narrow coverage.
3. Append focused local commits without reorganizing history. After fixes
   or exceptions, run `ori osak --fresh --ref SHA` on the new tip with the
   same selection, host and resource limits. Repeat until PASS with zero active
   findings. Treat INCOMPLETE as unverified. If blocked, keep the work and
   explain the cause and remaining findings.

## Prepare the passing series

Only after PASS, run [ori-series](../ori-series/SKILL.md) once on the
committed topic from its pinned base. Supply the passing tip, report
directory, scope `osak` and any `--only` selection. Follow the local
[report verification](../ori-series/SKILL.md#verify-a-passing-report).
A history rewrite alone needs no new scan. For a standalone snapshot or
an input with no topic commits, report the analysis without rewriting it.

Return the base, checked and final SHAs, selection, host, verdict,
report path and final active count. Count findings fixed and newly ignored
separately and explain each new exception. Distinguish reuse from fresh
runs and include elapsed time and the longest stage for a fresh run.
Stop locally. Never run `ori check`, publish or merge in this skill.
