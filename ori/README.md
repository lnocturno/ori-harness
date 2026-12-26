# Agent workflow helpers

[ori-series-finish](../skills/ori-series-finish/SKILL.md) checks and repairs the topic before preparing it for publication.
[harness_lint](../bin/harness_lint) checks [instructions and local links](../doc/AGENT_WORKFLOW.md#lint-the-harness).
[ori](../bin/ori) validates snapshots, delivers commits, checks reports and
[publishes requests](../doc/AGENT_WORKFLOW.md#inspect-the-publication-sequence).
See the [local
command reference](../doc/AGENT_WORKFLOW.md#local-workflow-commands) for usage.

## Monitor GitLab merge requests and GitHub pull requests

[ori mr](mr/cli.py) shares the [inventory](mr/inventory.py) between personal
status and the monitor. [Review sessions](mr/review/session.py) track
individual assignments, discussions and completion. The [monitor guide](../doc/MR_MONITOR.md) covers the queue, local
journal and monitoring chat. The [repository map](../doc/AGENT_HARNESS.md#local-workflow-and-forges)
shows which files implement these commands.
