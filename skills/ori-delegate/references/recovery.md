# Inspect or resume delegation

Status requests never start work. Use `ori delegate status` for open jobs,
`status --all` for all jobs and `status ID --compact` for one full answer.
If a long response was clipped by a tool, read the saved `result` file in
order. Keep partial results labeled as unfinished. Report a missing file
instead of presenting a saved prefix as the answer.
For requested usage details use `status ID`. Report aggregate `tokens`,
flag `usage_incomplete` and account for coordinator usage separately.

Wait for the running CLI call to finish. Do not start a parallel retry.
For a `running` receipt, `controller=active` means its controller lock was held
at inspection time; `controller=missing` means no controller held it. The latter
can remain after an interrupted writer, but does not prove that an external
executor stopped. For a requested continuation, select the single matching job or clarify
ambiguous choices. Run `ori delegate resume ID --compact` after a pause
or confirmed interruption. The job retains its original model, effort,
task and working files. For `waiting` follow [native dispatch](native.md).

Report errors with the job ID and any known quota reset time. Stop on quota
exhaustion. Never switch providers or silently send a second request.
