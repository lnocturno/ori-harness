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

After all rounds the CLI starts one independent assessor for new observations
that lack decisions. Follow its waiting task in `passes` under the same audit ID.
Use a fresh agent even when the model matches the auditor. Honor `--triage native`,
`--triage kimi` or `--triage none` if requested. Use
[ori-journal-triage](../ori-journal-triage/SKILL.md) for a separate assessment request.

Summarize what was examined, limits, round count and counts by decision and priority.
Link the reports. For incomplete work give the run ID, pending count and
recovery command. For requested details use `ori journal show PROJECT:O-ID`
with the run’s `repository` as `PROJECT` or page through
`ori journal show --run AUDIT_ID --assessment all --page 1`. Reopen or [repair](../ori-journal-fix/SKILL.md)
only on request.
