---
name: ori-dev
description: Develop and commit a patch in an isolated worktree of a bound project and deliver a local topic branch.
---

# Develop a patch

Run `ori project config . --require dev --json` before editing. Read its guide and
applicable AGENTS.md files. Follow the [shared principles](../../doc/HARNESS.md).
Use the returned repository and requested branch or a free branch under
the configured prefix. For an existing target record its tip and verify it
is free in every worktree. Never switch another checkout to free a branch.

Resolve the requested starting commit, existing topic tip or current local
branch. Work in a separate `git worktree add --detach PATH START`. Disable
inherited sparse checkout there. Resume unfinished work with its original
base. Keep caller edits intact. Commit coherent changes and focused coverage
according to project guidance. Append follow-ups unless rewriting is requested.

Develop and deliver without running linters, builds or tests. Keep writing
the coverage the project calls for. Treat an explicit request to run checks
as a separate step after development.

From the original checkout run
`ori branch deliver --json --worktree PATH --branch TARGET --base START --head SHA`.
Append `--previous ORIGINAL_TIP` for an existing branch. Delivery verifies
the committed worktree and moves the branch locally. If the target advanced,
reconcile in the task worktree. Retain the worktree on failure. Report the
local branch, range and any checks performed. Push only on explicit request.
