# Native delegation

Use the model and reasoning effort pinned in the task, including on
resume. If unavailable, leave the job waiting and report the blocker.

On `waiting`, reuse an active assignment. Otherwise start one fresh
`delegate_<attempt>` subagent with `fork_turns="none"`, model `task.model`
and reasoning effort `task.effort`. Provide the absolute `task.workspace`
and `task.prompt` paths. Have it read the prompt and work only inside the
workspace. Native agents share the host. Do not restate the request.

For standalone delegation pipe the final response verbatim on stdin to
`ori-delegate submit ID --compact --attempt ATTEMPT --agent AGENT_ID --model ID --effort LEVEL`.
Use the actual agent ID and dispatch settings. Add `--paused` for unfinished
or interrupted work, with the partial result or known stop reason.
Add `--tokens JSON` only for actual counters from that agent. When its
start and finish are known, pass their difference as `--execution-seconds N`.
Omit unknown measurements. Audit jobs use the audit skill's own submission
command.
