# ORI command packages

Run [bin/ori](../bin/ori) from a checkout or use `ori` after
[setup](../doc/INSTALLATION.md). The [dispatcher](cli.py) selects one
package. Each package registers its own arguments and handlers.

| Group | Responsibility |
| --- | --- |
| [project](project/cli.py) | Inspect registered projects, bind clones and diagnose local prerequisites. |
| [branch](branch/cli.py) | Deliver or integrate a topic. |
| [snapshot](snapshot/cli.py) | Verify or restore a worktree. |
| [check](check/cli.py) | Plan or run the full project checks. |
| [osak](osak/cli.py) | Select and run standalone OSA-K scans. |
| [storage](storage/cli.py) | Summarize local disk usage by project and locate managed stores. |
| [report](report/cli.py) | Verify saved evidence against a revision. |
| [gui](gui/cli.py) | Serve MR status, project and worker diagnostics and local reports on loopback with optional HTTPS phone access. |
| [host](host/cli.py) | Inspect configured SSH hosts, availability and load. |
| [mr](mr/cli.py) | Review, monitor and publish requests. |
| [journal](journal/cli.py) | Manage observations, assess them independently and repair accepted findings. |
| [audit](audit/cli.py) | Investigate a snapshot and assess new observations. |
| [delegate](delegate/cli.py) | Run a private agent job. |

[investigation](investigation/runner.py) pins assignments and recovers executor
attempts for `ori audit`, `ori journal fix` and `ori journal triage`.
[common](common/) holds shared Git, SSH and command support.
[ui](ui/) provides workstation tables, terminal links, colors and status symbols.
[agents](agents/) contains executor and chat integrations.
[Worker packaging](check/bundle.py) selects the runtime and project
adapter independently of the installed command tree.

See the [command reference](../doc/AGENT_WORKFLOW.md#local-workflow-commands)
and the [repository map](../doc/AGENT_HARNESS.md#local-workflow-and-forges).
