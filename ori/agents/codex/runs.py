"""Read terminal events for a known local Codex thread and its reviewers."""

import json
from pathlib import Path


def last_turn(path):
    start = end = None
    blocked = False
    events = (b'"task_started"', b'"task_complete"', b'"turn_aborted"')
    try:
        with Path(path).open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    return None
                if b'"event_msg"' not in line or not any(key in line for key in events):
                    continue
                event = json.loads(line)
                if event["type"] != "event_msg":
                    continue
                msg = event["payload"]
                if msg["type"] == "task_started":
                    start, end = msg, None
                elif msg["type"] in ("task_complete", "turn_aborted"):
                    if not start or msg["turn_id"] != start["turn_id"]:
                        return None
                    if msg["completed_at"] < start["started_at"]:
                        return None
                    blocked |= (msg.get("error") or {}).get("codex_error_info") == "cyber_policy"
                    end = "failed" if msg.get("error") or msg["type"] == "turn_aborted" else "idle"
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return "cyber_policy" if blocked and end else end


def terminal(db, thread):
    """A stopped parent can still have active children. Missing evidence waits."""
    rows = db.execute("""
        WITH RECURSIVE tree(id) AS (
            SELECT ? UNION SELECT e.child_thread_id FROM thread_spawn_edges e
            JOIN tree ON e.parent_thread_id = tree.id
        )
        SELECT tree.id, threads.rollout_path FROM tree LEFT JOIN threads USING(id)
    """, (thread,))
    results = {tid: last_turn(path) for tid, path in rows}
    if not all(results.values()):
        return None
    return "cyber_policy" if "cyber_policy" in results.values() else results[thread]
