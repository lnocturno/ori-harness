# Audit, triage and repair handoff

These steps are for the coordinator. Agents in assigned workspaces follow
their task directly.

Use the CLI's [execution profiles](../../doc/CONFIGURATION.md#executors).
Leave options unset unless the user or a handoff specifies them.
For several independent assignments list one executor per slot, e.g.
`--executor native,native` or `--executor native,kimi`. Number slots in
command order from `A-1`. Qualify overrides such as `--model A-2=ID`
when using several slots. Choose one executor for triage or repair.

Keep the chosen model and effort on retries. Never switch on failure.
Pass user instructions unchanged via `--prompt -` on literal stdin.

Use one command per run (`ori audit`, `ori journal triage` or `ori journal fix`).
For mixed audits start with a short yield. The CLI emits the native handoff
on stderr before running Kimi in the foreground. Launch the native agent immediately,
keep the CLI session alive and collect its final output.

1. For each waiting entry in `passes`, reuse an active agent for the same attempt. Otherwise call `spawn_agent`
   with `task.dispatch` unchanged. Send only the absolute paths and ask the
   child to read `task.prompt` and work in `task.workspace`. Leave the prompt
   and journal instructions to the child. The repair agent owns the branch
   and commits in the private primary checkout. At the audit deadline ask
   only agents with `role == "auditor"` to finish their reports with the evidence so far.
2. Use `task.submit` directly. It pins both the assignment and the attempt.
   Append `--agent` with the child handle returned by `spawn_agent` and pipe
   the complete response verbatim on stdin. Stop on a model or effort
   mismatch. On interruption add `--paused` with the partial response.
   Include `--tokens JSON` and `--execution-seconds N` only when measured.
3. Inspect each submission immediately. On a timed audit, dispatch the next
   waiting native attempt as soon as it appears, even while Kimi is running.
   Keep the same run ID. The deadline applies only to auditors. Kimi continues
   automatically. Once all auditors finish, check the new assessor slot indicated
   by `triage.slot`. Allow the assessor to finish every decision. Submit its answer
   under the same audit ID. A standalone repair
   or triage submission can also start another group. Check `COMMAND status ID` after
   collecting outstanding calls. Use the latest attempt for each slot.
   On interruption or failure, report the run ID, saved work and blocker.
   Use `COMMAND resume ID` only when requested. Preserve the pinned settings.
4. For triage use the returned counts. For audits and repairs
   consult the report paths, including `previous_reports`, as needed.
   Use `COMMAND status ID --reports` for complete records. Surface checkpoint
   diagnostics and pending counts. Report untested changes as such.
