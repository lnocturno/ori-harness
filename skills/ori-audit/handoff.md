# Audit, triage and repair handoff

These steps are for the coordinator. Agents in assigned workspaces follow
their task directly.

For new runs, including `next_triage`, pass verified caller settings when
available as `ORI_CALLER_MODEL` and `ORI_CALLER_EFFORT`. Use the current turn's
runtime metadata. With the Desktop tool, read `thread.model` and
`thread.reasoningEffort` with `read_thread` for `$CODEX_THREAD_ID` and
`includeTurns: false`. Prefer an explicit runtime reroute. Without a
model, the CLI reads the current local Codex thread's metadata. If it cannot
resolve a model, report the blocker and ask for an explicit model. Never guess.

Leave options unset unless the user or a handoff specifies them. The CLI
reads `audit`, `triage` and `fix` from `$XDG_CONFIG_HOME/ori-harness/execution.toml`
(default `~/.config/ori-harness/execution.toml`). Each defaults to `native`
with the calling model. An audit can use both executors with
`--executor native,kimi`. Qualify overrides such as `--model native=ID`
when using both. Choose one executor for triage or repair.

Keep the chosen model and effort on retries. Never switch on failure.
Pass user instructions unchanged via `--prompt -` on literal stdin.

Use one command per run (`ori audit`, `ori audit triage` or `ori audit fix`).
For mixed audits start with a short yield. The CLI emits the native handoff
on stderr before running Kimi in the foreground. Launch the native agent immediately,
keep the CLI session alive and collect its final output.

1. Reuse an active agent for the same attempt. Otherwise call `spawn_agent`
   with `task.dispatch` unchanged. Send only the absolute paths and ask the
   child to read `task.prompt` and work in `task.workspace`. Leave the prompt
   and journal instructions to the child. The repair agent owns the branch
   and commits in the private primary checkout. At the audit deadline ask
   the agent to finish its report with the evidence so far.
2. Use `task.submit` directly. It already contains all fixed arguments.
   Append `--agent` with the child handle returned by `spawn_agent` and pipe
   the complete response verbatim on stdin. Stop on a model or effort
   mismatch. On interruption add `--paused` with the partial response.
   Include `--tokens JSON` and `--execution-seconds N` only when measured.
3. Inspect each submission immediately. On a timed audit, dispatch the next
   waiting native attempt as soon as it appears, even while Kimi is running.
   Use the same run ID and deadline. Kimi continues automatically. A repair
   or triage submission can also start another group. Check `COMMAND status ID` after
   collecting outstanding calls. Use the latest attempt for each executor.
   On interruption or failure, report the run ID, saved work and blocker.
   Use `COMMAND resume ID` only when requested. Preserve the pinned settings.
4. For triage use the returned counts. For audits and repairs
   consult the report paths, including `previous_reports`, as needed.
   Use `COMMAND status ID --reports` for complete records. Surface checkpoint
   diagnostics and pending counts. Report untested changes as such.
