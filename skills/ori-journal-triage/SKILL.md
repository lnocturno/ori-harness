---
name: ori-journal-triage
description: Coordinate independent assessment of ORI audit observations after a run or by project, path or ID.
---

# Assess audit observations

Use `ori journal triage run --run AUDIT_ID` for deferred observations.
For other selections use the current project, `--project NAME`, paths
or IDs. Use `--all` only on explicit request. Preview with `plan`.
Only observations without decisions are selected. For a requested second
opinion use `--reassess O-ID ...`, including for a prior `pending` verdict.

If assessment is already part of a running audit, use its `ori audit status ID`
and `ori audit resume ID` when requested.

Follow the [model and handoff protocol](../ori-audit/handoff.md).
Use one fresh agent per project and source audit, even with the same model.
The agent saves decisions with `ori journal assess`. Submit its short response
unchanged. Follow each waiting group until completion or interruption.

Report counts by decision and priority, remaining work and skipped decisions.
Use `status ID --reports`
for decision details on request. Keep the triage ID for `status` and `resume`.
Leave [repair](../ori-journal-fix/SKILL.md) to a separate request.
