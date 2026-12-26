"""Non-interactive SSH arguments shared by checks and host inspection."""

import shlex


def options(connect_timeout):
    return [
        "ssh", "-oBatchMode=yes", f"-oConnectTimeout={connect_timeout}",
        "-oServerAliveInterval=6", "-oServerAliveCountMax=2",
    ]


SSH = options(6)


def ssh(host, args, *, connect_timeout=6):
    return [*options(connect_timeout), "--", host, shlex.join([str(x) for x in args])]
