# Develop Origin Static Analysis Kit (OSA-K)

Read the checkout's README for the affected command. Keep the installed
`osa-k` link on the main checkout. To exercise a candidate, invoke
`./osa-k` or `python3 -m osa_k` from its worktree. Use a
temporary home for setup tests.

Follow the Python version in the OSA-K README. Host provisioning belongs
in the harness. Consumer projects own their build
operations, policies, models and model tests. Keep driver code independent
of a particular consumer. Check how a driver change affects file selection,
diagnostics, report coverage and exit status.

Follow the [commit conventions](series.md). Add focused regression cases
for behavior changes. When requested, use `./osa-k self-test` to run the
driver suite without a consumer checkout.
`ori-check` runs lint and the autonomous Python suite on one worker.
