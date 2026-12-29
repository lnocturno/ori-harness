---
name: ori-audit
description: Coordinate a read-only Git project audit from the user's question. Inspect findings and reports.
---

# Static ORI audit

Use the [model and handoff protocol](handoff.md). Run
`ori audit run --prompt - [PATH ...]` with the user's exact question.
Ask what to assess if it is missing. Supply only paths the user selected.
Related sources remain available. Keep the audit read-only.

Use the current worktree, `--repo PATH` for another worktree or `--project NAME`
for the registered primary checkout. Audit committed HEAD unless the user
selects a revision with `--ref REF`. Use `plan` to preview, `--blind` to hide known findings
and `--time 1h` for a requested hour. Keep following timed rounds under the
same ID and deadline. See the [workflow](../../doc/AUDIT.md).

After all executors finish, follow the final `next_triage` command once
using [ori-audit-triage](../ori-audit-triage/SKILL.md). Honor `--triage native`,
`--triage kimi` or `--triage none` if requested. Never initiate assessment between rounds,
on interruption, on a status query or without the handoff.

Summarize what was examined, limits, round count and counts by decision and priority.
Link the reports. For incomplete work give the run ID, pending count and
recovery command. For requested details use `ori journal show PROJECT:O-ID`
with the run’s `repository` as `PROJECT` or page through
`ori journal show --run AUDIT_ID --assessment all --page 1`. Reopen or [repair](../ori-audit-fix/SKILL.md)
only on request.
