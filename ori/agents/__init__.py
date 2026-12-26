"""Workstation integrations for coding agents."""

from importlib import import_module

CLI_EXECUTORS = {"kimi": "ori.agents.kimi.cli"}
EXECUTORS = ("native", *CLI_EXECUTORS)


def cli_executor(name):
    """Load a registered CLI only when selected. Custom executables use stdin."""
    module = CLI_EXECUTORS.get(name)
    return import_module(module) if module else None
