# Review OSA-K pull requests

OSA-K runs static analyzers on C projects and Linux kernel modules.
Developers use its reports to compare diagnostics and verify which
inputs the analyzers actually examined. A quiet report can also mean
that an analyzer stopped early or missed a file. GitHub hosts reviews
and GitLab mirrors the project.

## Engineering considerations

Trace relevant behavior through the public CLI, project discovery,
worker probes, selection and native reports. Distinguish regressions from
relevant pre-existing defects in the touched code. Keep unrelated concerns private.
