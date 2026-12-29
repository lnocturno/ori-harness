---
name: ori-journal-fix
description: Coordinate local repairs of accepted ORI findings by project, run or ID.
---

# Repair journal findings

Use `ori journal fix run` for accepted open findings in the current project.
By default select high and normal priorities plus explicitly named IDs.
Use `--priority high|normal|low` for a single level or `--priority all`
to include all three levels.
Narrow by paths, `--project NAME`, `--run AUDIT_ID` or qualified IDs like `sample:F-42`.
Use `--all` only for an explicit cross-project request. Preview with `plan`.
Include accepted findings from any source. Explain ineligible findings.
Keep [audit assessment](../ori-journal-triage/SKILL.md) and direct decisions
with `ori journal assess` separate from repairs.

Follow the [model and handoff protocol](../ori-audit/handoff.md).
One editor per project checks the clean registered base before editing
and commits changes on the assigned private branch. Honor `--branch NAME`
for one project. If the name is taken at launch, retry `run` with a free
name. For a conflict during delivery, check `ori journal fix status ID`
for `prepared_head` and the workspace. Use
`ori journal fix resume ID --branch FREE_NAME` to deliver those commits.

Read each project's report and delivery result. Give the base, branch,
head, changes, unresolved issues and actual closures from `findings`.
Flag `context_only` IDs, skipped closures, warnings and retained work.
Local fixes stay open until a later run confirms resolution on the base.
Leave review, checks, push and integration to separate requests.
See [journal repairs](../../doc/JOURNAL.md#repair-accepted-findings).
