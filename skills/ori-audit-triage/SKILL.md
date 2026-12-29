---
name: ori-audit-triage
description: Coordinate independent assessment of ORI audit observations after a run or by project, path or ID.
---

# Assess audit observations

Follow a finished audit's `next_triage` once, or run
`ori audit triage run --run AUDIT_ID` for a requested audit.
Keep the selection within that run.

For a separate request select the current project, `--project NAME`, paths
or IDs. Use `--all` only on explicit request. Use `--reassess O-ID ...` only
for a requested second opinion. Preview with `plan`.

Follow the [model and handoff protocol](../ori-audit/handoff.md).
Use one fresh agent per project and source audit, even with the same model.
The agent saves decisions with `ori journal assess`. Submit its short response
unchanged. Follow each waiting group until completion or interruption.

Report counts by decision and priority, remaining work and skipped decisions.
Use `status ID --reports`
for decision details on request. Keep the triage ID for `status` and `resume`.
Leave [repair](../ori-audit-fix/SKILL.md) to a separate request.
