---
name: ori-delegate
description: Delegate a task verbatim to a native agent, Kimi or a configured CLI and return its full answer. Support status and resume.
---

# Relay one task

Only delegate authorized material. Never forward chat history or credentials.
Leave research, prompt interpretation, execution and verification to the
executor. Do not solve, rewrite, translate or expand the task.
For status, resume or failure use [recovery](references/recovery.md).

## Pass the task

For a complete `$ori-delegate` invocation use `ori delegate run --chat`.
If the invocation names `native` or `kimi`, add the matching `--executor`.

- With `functions.exec`, `read_thread` and `CODEX_THREAD_ID`, use the
  [Desktop transfer](references/desktop.md) to pass the current message.
- In the CLI or without those tools, pipe the entire visible invocation,
  including the skill name, as literal stdin. Preserve whitespace with
  `printf '%s'` and shell quoting. Stop if the text is incomplete, ambiguous
  or accompanied by unsupported content.
- For a supplied task file use `ori delegate run --compact < FILE`.
  For an authorized excerpt pass just the excerpt to `run --compact`.

Never guess missing text. Use `--no-repo` for standalone work. Otherwise use the
current worktree, `--repo PATH` for another worktree or `--project NAME` for the
registered primary checkout. Include the history and submodules of committed
HEAD or the requested `--ref REF`. Use `--mode edit` only for
requested edits. Submodule edits need a task rooted in that repository.

## Select a model

Leave executor, model and effort options unset unless requested. The CLI
reads `delegate` from `$XDG_CONFIG_HOME/ori-harness/execution.toml`
(default `~/.config/ori-harness/execution.toml`). A clean installation uses
`native` with the calling model. Pass the current turn's verified model
and effort as `ORI_CALLER_MODEL` and `ORI_CALLER_EFFORT` when available.
Prefer an explicit runtime reroute over the thread default. With no model
the CLI looks up the current Codex thread locally. If lookup fails, report
the blocker and ask for an explicit model.
Never guess a model or switch executors on failure. For a trusted CLI pass
all three options. On `waiting`, follow [native dispatch](references/native.md).

## Deliver the answer

For standalone tasks relay the entire final `answer` verbatim in chat,
including formatting, code and caveats. Keep logs private. If tool output
is clipped, recover the full text from `result` in chunks without rerunning.
Never substitute an excerpt, summary or file link. Link any `patch` separately.

Only when useful, append a brief, clearly labeled coordinator comment after the
complete answer. Omit commentary for exact-output or machine-readable
requests. For audit handoffs submit the untouched response to the audit CLI.
