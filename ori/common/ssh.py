"""Non-interactive SSH arguments shared by checks and host inspection."""

import shlex

SSH = [
    "ssh",
    "-oBatchMode=yes",
    "-oConnectTimeout=6",
    "-oServerAliveInterval=6",
    "-oServerAliveCountMax=2",
]


def ssh(host, args):
    return [*SSH, "--", host, shlex.join([str(x) for x in args])]
