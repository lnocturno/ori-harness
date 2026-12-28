"""Collect the capabilities needed for the requested host diagnostics."""

import os


def inspect(request):
    from ori.check.capabilities import capabilities, managed_path
    from ori.osak.inventory import inventory

    env = dict(os.environ, PATH=managed_path(), LC_ALL="C")
    caps = capabilities(env, tools=request["tools"], packages=request["packages"],
                        guest=request["guest"], shared=request["shared"])
    if request["scans"]:
        caps["analyzers"] = inventory(env, request["scans"])
    return caps
