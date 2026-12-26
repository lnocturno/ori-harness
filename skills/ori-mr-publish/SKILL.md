---
name: ori-mr-publish
description: Finalize and publish a topic as a new or updated GitLab MR or GitHub PR. Draft publication text alone on request.
---

# Open or update a request

Run `ori project show --require publish --json` and read its guide. Use the
returned `report_language` for chat reports about publication. Use the
bound origin and requested target, defaulting to the project's base branch.
Only an explicit publication request authorizes the following workflow.
For wording alone, skip directly to [drafting](#draft-the-text) and stop
after returning the text in chat.

## Finish the local series

1. Run `ori mr publish prepare --json --source BRANCH --target TARGET`. Require PASS.
   Pin the request, both remote tips, merge base and original local SHA. Honor a
   user-pinned SHA. If the range is ambiguous or would discard remote work,
   stop before rewriting. Preserve local edits outside the committed range.
   For an [autonomous fix](../ori-mr-autofix/SKILL.md), require
   the assigned existing IID, source and target names, original remote head,
   expected target tip and prepared local tip. Check the planned base against
   the assignment or its verified parent replay. Stop on any mismatch.
2. For both creation and update, run [ori-series-finish](../ori-series-finish/SKILL.md)
   with that branch, original tip, merge base and any user constraints.
   Require a verified PASS. Keep the checked SHA, final SHA and report directory.
3. Save `ori mr publish prepare --json --source BRANCH --target TARGET --head SHA`
   to a new plan in a private directory outside the checkout. Require PASS.
   Check that both remote tips, base and existing request match step 1.
   Stop on drift. Use this plan's final range and guide for the text.

## Draft the text

For wording alone, use the requested `base..head` or the named branch
(default HEAD) and its merge base with the local target. Clarify an
ambiguous base and stop on an empty diff. Leave the checkout and forge
untouched.

Read the returned project `guide` for the title and description languages,
conventions and audience.
Read the commit messages for motivation and the combined diff for the
resulting behavior. Check surrounding code where it matters. Ground
the drafts in that range and in context supplied by the user.

Write one title and one MR or PR description. Explain what
changed, why it matters and how the change addresses the problem. Aim for
two or three focused paragraphs. Group related patches by effect and give
complex interactions or trade-offs enough space.

For wording alone, return the title and description in separate copyable
blocks with the labels outside. Omit greetings, review requests, per-commit
summaries, template headings and lists of checks from the description. Keep
`ori check` results in the chat report. Do not add a `Validation` section.

## Publish and verify

Honor any text supplied by the user. Save the description verbatim as
`BODY` alongside the plan. Omit chat labels.

Run `ori mr publish submit --json --plan PLAN --report-dir REPORT --title TITLE --description-file BODY`.
Use the original `ori check` report verified for the pinned base and final
SHA, including after a recorded same-tree rewrite. Report both SHAs when
they differ. New requests default to ready. Reuse preserves title, description and draft state.
Use `--draft` or `--ready` only when requested. Keep GitLab squash disabled.

For an autonomous fix, always add `--fix-snapshot FIX_SNAPSHOT` from the
executor's saved inventory. Do not change draft state or retry without
the guard. The command leases even a fast-forward in this mode.

For a non-fast-forward update, require rewrite authority and an existing
request. The original local tip must include the previously published tip.
For an authorized stack replay check this on the pre-rebase tip and verify
the range comparison before using the replayed tip. Add
`--rewrite-from ORIGINAL_REMOTE_SHA`. Never replace that lease with a
refreshed remote value. On movement, stop and reassess the changed range.
Never force a different branch.

After an interrupted create use `ori mr publish verify --json --plan PLAN` with the
original attempt file. Avoid a duplicate create. Require PASS from publication
or readback before reporting a confirmed request. In chat, report the URL,
action, verified SHA, base, draft state, `ori check` result, report path and
any text mismatch. If asked for the published text, return the verified
description verbatim. On reuse, read back the current description if it
differs from the draft.
Distinguish a pushed branch from a confirmed request.
