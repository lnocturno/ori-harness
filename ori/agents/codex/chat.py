"""Decode ori-delegate invocations from Codex CLI and Desktop."""

import json
import re

from ori.agents import EXECUTORS
from ori.common.task_tree import require

SELECTORS = "|".join(map(re.escape, EXECUTORS))


def chat_request(data, executor):
    """Accept a complete CLI invocation or the content array from Desktop."""
    if data.lstrip(" \t").startswith(("$ori-delegate", "[$ori-delegate]")):
        text = data
    else:
        text = message_text(json.loads(data))
    # Strip exactly the invocation and its separator. Preserve all task whitespace.
    prefix = re.match(
        r"[ \t]*(?:\$ori-delegate|\[\$ori-delegate\]\([^\r\n)]*\))"
        rf"(?:[ \t]+({SELECTORS})(?=\s|$))?(?:\r?\n|[ \t]|$)",
        text,
    )
    require(prefix, "expected an explicit $ori-delegate invocation")
    require(not prefix[1] or prefix[1] == executor, "delegated executor differs from invocation")
    task = text[prefix.end() :]
    require(
        not re.fullmatch(r"(?:status|resume)(?:\s+.*)?", task.strip(), re.S),
        "use the status or resume command directly",
    )
    return task


def message_text(parts):
    if isinstance(parts, list):
        # Some clients include a skill reference alongside the visible text.
        parts = [
            part
            for part in parts
            if not (
                isinstance(part, dict)
                and part.get("type") == "skill"
                and part.get("name") == "ori-delegate"
            )
        ]
    require(
        isinstance(parts, list)
        and len(parts) == 1
        and isinstance(parts[0], dict)
        and parts[0].get("type") == "text"
        and not parts[0].get("truncated")
        and isinstance(parts[0].get("text"), str),
        "expected one complete text message for delegation",
    )
    return parts[0]["text"]
