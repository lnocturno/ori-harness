"""Codex settings for local workflows."""

import os
from pathlib import Path

REVIEWER = "agents/ori_personal_reviewer.toml"
ROLES = frozenset({REVIEWER})
REVIEW_LABEL = "LLM Codex"
REVIEW_SIGNATURE = "— " + REVIEW_LABEL


def has_review_signature(line):
    label, separator, models = line.partition(" · ")
    return line == REVIEW_SIGNATURE or (
        label.endswith(REVIEW_LABEL) and bool(separator) and models.startswith("`")
        and models.endswith("`") and not line.startswith(">")
    )


def personal_roles(root):
    """Pair each role in the checkout with its Codex installation path."""
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    for role in ROLES:
        yield root / role, home / role


def native_settings(model, effort, *, resolve):
    """Look up the active thread only when a new native job needs its model."""
    if resolve and not model and (thread_id := os.environ.get("CODEX_THREAD_ID")):
        from .state import caller

        model, caller_effort = caller(thread_id)
        if effort is None:
            effort = caller_effort
    return model, "xhigh" if effort is None else effort


def native_dispatch(attempt, model, effort):
    """Prepare spawn_agent arguments for a fresh child with the pinned settings."""
    return dict(
        task_name=f"delegate_{attempt}", fork_turns="none", model=model, reasoning_effort=effort
    )
