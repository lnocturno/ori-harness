"""Verify the final answer and usage of the main Kimi CLI session."""

import json
import re
from collections import Counter

from ori.common.git import CheckError


def response(log, home, model, effort):
    answer = session = None
    with log.open() as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("role") == "assistant" and event.get("content"):
                answer = event["content"]
            if event.get("type") == "session.resume_hint":
                session = event.get("session_id")
    if not answer or not re.fullmatch(r"session_[a-zA-Z0-9_-]+", session or ""):
        raise CheckError(f"missing Kimi response or session in {log}")
    wires = list((home / "sessions").glob(f"*/{session}/agents/main/wire.jsonl"))
    if len(wires) != 1:
        raise CheckError(f"missing or ambiguous Kimi usage evidence for {session}")
    bound = requests = 0
    tokens = Counter()
    with wires[0].open() as stream:
        for line in stream:
            row = json.loads(line)
            if row["type"] == "profile.bind":
                if (row.get("modelAlias"), row.get("thinkingEffort")) != (model, effort):
                    raise CheckError(f"unexpected Kimi model or thinking effort in {session}")
                bound += 1
            if row["type"] == "usage.record":
                if row.get("model") != model:
                    raise CheckError(f"unexpected billed model in {session}")
                requests += 1
                tokens.update(row["usage"])
    if not bound or not requests:
        raise CheckError(f"unverified Kimi model or usage in {session}")
    if isinstance(answer, list):
        answer = "".join(v["text"] for v in answer if v.get("type") == "text")
    return answer, dict(
        session=session, model=model, effort=effort, requests=requests, tokens=dict(tokens)
    )
