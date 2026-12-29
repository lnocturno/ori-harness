"""Resolve workstation execution profiles before issuing new assignments."""

import os
import tomllib
from pathlib import Path

from ori.agents import EXECUTORS
from ori.common.git import CheckError

DEFAULT = dict(executor="native", model="gpt-6.3-astra", effort="xhigh")
WORKFLOWS = {"delegate", "audit", "triage", "fix", "review", "autofix"}


def load():
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = home / "ori-harness/execution.toml"
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        config = {}
    unknown = config.keys() - WORKFLOWS - {"default"}
    if unknown:
        raise CheckError(f"{path}: unknown profiles {sorted(unknown)}")
    for name, options in config.items():
        if (not isinstance(options, dict) or options.keys() - DEFAULT.keys()
                or not all(isinstance(v, str) and v.strip() for v in options.values())):
            raise CheckError(f"{path}: use a [{name}] table with executor, model or effort")
        executors = ("native",) if name in {"default", "review", "autofix"} else EXECUTORS
        if options.get("executor", "native") not in executors:
            raise CheckError(f"{path}: [{name}] requires executor {' or '.join(executors)}")

    config["default"] = DEFAULT | config.get("default", {})
    for name in WORKFLOWS:
        options = config.get(name, {})
        # Each CLI adapter resolves its own model and effort independently of Codex.
        if options.get("executor", "native") == "native":
            config[name] = config["default"] | options
    return config
