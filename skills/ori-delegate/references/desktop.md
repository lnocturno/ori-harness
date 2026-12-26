# Read the current Desktop invocation

Use one `functions.exec` call. Adapt only CLI options and any verified
runtime reroute. Do not retry an ambiguous or truncated turn via stdin.

```js
// @exec: {"max_output_tokens": 64000}
const threadId = (await tools.exec_command({cmd:'printf %s "$CODEX_THREAD_ID"'})).output
const r = await tools.mcp__codex_app__read_thread({threadId,turnLimit:1,itemLimit:100,includeOutputs:false,maxOutputCharsPerItem:20000})
const {thread, turns:[t]} = JSON.parse(r.content[0].text)
if (!threadId || thread.id !== threadId || t.status !== "inProgress") throw Error("No current turn")
const m = t.items.filter(i => i.type === "userMessage")
if (m.length !== 1 || m[0].truncated) throw Error("Ambiguous task")
const data = JSON.stringify(m[0].content).replaceAll("'", "\\u0027")
const quote = v => "'" + (v ?? "").replaceAll("'", "'\\''") + "'"
const caller = [
  thread.model && "ORI_CALLER_MODEL=" + quote(thread.model),
  thread.reasoningEffort && "ORI_CALLER_EFFORT=" + quote(thread.reasoningEffort)
].filter(Boolean).join(" ")
try {
  text(await tools.exec_command({cmd:`printf %s '${data}' | ${caller} ori delegate run --chat`,yield_time_ms:30000,max_output_tokens:64000}))
} catch (error) {
  if (error?.code === "E2BIG" || /\bE2BIG\b|argument list too long|\bos error 7\b/i.test(String(error)))
    throw Error("Delegation failed (E2BIG). The request exceeded the shell command size limit. No task started.")
  throw error
}
```

On E2BIG tell the user in their language that the request exceeded the shell
limit and never reached the executor. Stop without retrying, splitting,
shortening, switching to a file or doing the task yourself.
