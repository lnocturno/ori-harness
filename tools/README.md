# ORI validation tools

[ori check](../ori/check/cli.py) runs lint and the project's declared jobs on one SSH host. Use [ori osak](../ori/osak/cli.py) for source scans.
The [pinned OSA-K submodule](../CONTRIBUTING.md#update-the-pinned-osa-k)
provides the analyzer CLI. [install_analyzers.py](install_analyzers.py)
installs all seven native analyzers on Fedora checking hosts.

## Install on the workstation

Use the [installation commands](../doc/ORI_CHECK.md#install-on-the-workstation)
from the harness root. For a checking host, follow [host preparation](../doc/ORI_CHECK.md#prepare-the-hosts).

## Work on the tools

See the [source map](../doc/AGENT_HARNESS.md#remote-validation) for the controller,
worker and packaging code. Run the [local checks](../CONTRIBUTING.md#check-a-change) before testing a change on a worker.
