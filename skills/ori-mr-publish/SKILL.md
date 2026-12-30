---
name: ori-mr-publish
description: Finalize a branch and open or update a GitLab MR or GitHub PR. Draft a title and description in chat on request.
---

# Open or update a request

Run `ori project config . --require publish --json`. Use the bound origin,
the requested target (default `base_branch`) and `report_language` for chat.

For text only, follow [publication wording](references/wording.md) and
return the draft in chat. Continue below only with explicit authorization
to publish.

## Finish the local series

For autofix, keep `--source BRANCH` set to the request's source name.
Add `--autofix-topic TOPIC` to **both** preparations below. Use the isolated
topic for all checks, repairs and series rewrites. Pin `local_tip` on the
first preparation and require it unchanged on the second. The local source
must be free or absent. Autofix leaves it untouched, so it may differ from
the remote. Always start from the assigned remote head. Report `source_warning`.

1. Run `ori mr publish prepare --json --source BRANCH --target TARGET`.
   Require PASS. Pin the request, both remote tips, merge base and original
   local SHA. Honor a user-pinned SHA. Stop before rewriting an ambiguous
   range or discarding remote work. Preserve unrelated local edits.
   For an [autonomous fix](../ori-mr-autofix/SKILL.md), verify the assigned
   IID, source and target names, original remote head and prepared local
   tip. Both target tip and merge base must equal the expected target SHA,
   including a parent's newly published SHA.
2. Run [ori-series-finish](../ori-series-finish/SKILL.md) with the local
   topic (the source branch for ordinary publication),
   original tip, merge base and user constraints. Require a verified PASS.
   Keep the checked SHA, final SHA and original report directory.
3. Save `ori mr publish prepare --json --source BRANCH --target TARGET --head SHA`
   for the final SHA as a new `PLAN` in a private directory outside the
   checkout. Require PASS and unchanged remote tips, base and request.

## Publish and verify

Start with `ori mr publish submit --json --plan PLAN --report-dir REPORT`.
For an existing request, skip drafting and omit both text arguments
unless the user explicitly asks to refresh the text.

For a new request (`existing` is `null`) or a requested refresh,
[draft the text](references/wording.md) for the final range. Save the
description verbatim as `BODY` alongside the plan and add
`--title TITLE --description-file BODY`.

New requests default to ready. Preserve the current draft state unless
the user requests `--draft` or `--ready`. Keep GitLab squash disabled.

Scheduled autofix uses the snapshot pinned to the current worker and
checks the target against the confirmed parent. For manual autofix, add
`--fix-snapshot FIX_SNAPSHOT` from the saved inventory. Never supply text,
change draft state or retry without the guard.

A non-fast-forward update requires rewrite authority and an existing
request. Verify the original local tip includes the published tip.
For an authorized autofix rebase, check this on the pre-rebase tip and
verify the range comparison. Add `--rewrite-from ORIGINAL_REMOTE_SHA`.
On movement, reassess the range. Never substitute a newer lease or
force a different branch.

Submit once. If interrupted after the attempt file was saved, use
`ori mr publish verify --json --plan PLAN` with that file. Autofix saves
the attempt before pushing, so verify even if Git reports a transport error.
Require PASS from submission or readback before reporting a confirmed
request. Distinguish a pushed branch from a confirmed request.

Publication leaves autofix selection unchanged. Only if the user explicitly
requests autofix, run `ori mr autofix enable IID` on the confirmed request
in the bound project. Report any selection failure separately. Never
repeat publication to change the selection.

Report the URL, action, final SHA, base, draft state, `ori check` result,
report path and checked SHA if different. If asked for the published
text, read it back from the forge and return it verbatim.
