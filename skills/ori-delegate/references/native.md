# Native delegation

On `waiting`, reuse the active agent for this attempt. Otherwise call
`spawn_agent` with `task.dispatch` unchanged. Add only a message to read
`task.prompt` and work in `task.workspace`, using both absolute paths.
Native agents share the host. Never restate the request. If the pinned
settings are unavailable or the runtime reports a different model or
effort, leave the job waiting and report the blocker.

Use `task.submit` as an argument list. Append `--agent AGENT_ID` with the
actual child ID and pipe its complete final response verbatim on stdin.
For interrupted work add `--paused` and supply the partial response or known stop reason.
Add `--tokens JSON` and `--execution-seconds N` only for measured counters
and measured agent lifetime. Omit unknown measurements.
