# Develop ori-harness

Keep the installed checkout on local `main`. Use a separate result branch
for each independent task. Follow the task checkout's `AGENTS.md` and the
source map in `doc/AGENT_HARNESS.md`. Use the [commit conventions](series.md).

The installed commands and skills serve other chats. Keep them pointed at
the main checkout. To exercise a changed command, use its entry point in
the task worktree. Isolate installation, Git bindings and audit state in
a temporary home and clone when testing setup or delivery.

Add focused regression coverage for behavior changes.
Run `ori-check` on the final series during integration. Use `make lint`
and `make test` for explicit standalone checks.
