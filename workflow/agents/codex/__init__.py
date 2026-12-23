"""Codex settings for local workflows."""

import os


def native_settings(model, effort, *, resolve):
    """Look up the active thread only when a new native job needs its model."""
    if resolve and not model and (thread_id := os.environ.get("CODEX_THREAD_ID")):
        from .state import caller

        model, caller_effort = caller(thread_id)
        if effort is None:
            effort = caller_effort
    return model, "xhigh" if effort is None else effort
