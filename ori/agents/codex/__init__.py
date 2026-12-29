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


def agent_options(profile):
    """Start an independent child with the assignment's selected model."""
    return dict(fork_turns="none", model=profile["model"], reasoning_effort=profile["effort"])
