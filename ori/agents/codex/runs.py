"""Read terminal events for a known local Codex thread and its reviewers."""

import json
import sqlite3
from pathlib import Path

from . import state, threads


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
                    if msg.get("error"):
                        end = "systemError"
                    else:
                        end = "turn_aborted" if msg["type"] == "turn_aborted" else "idle"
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
    if "cyber_policy" in results.values():
        return "cyber_policy"
    return next((value for value in results.values() if value != "idle"), "idle")


def turn_model(path, *, completed):
    """Use only the last turn. A runtime reroute supersedes its requested model."""
    turn = model = routed = None
    finished = False
    with Path(path).open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            if b'"turn_context"' not in line and b'"event_msg"' not in line:
                continue
            entry = json.loads(line)
            msg = entry["payload"]
            if entry["type"] == "turn_context":
                if turn and msg.get("turn_id") == turn:
                    model = msg.get("model")
                continue
            if entry["type"] != "event_msg":
                continue
            event = msg["type"]
            if event == "task_started":
                turn, model, routed, finished = msg["turn_id"], None, None, False
            elif turn and msg.get("turn_id", turn) == turn:
                if event == "model_reroute":
                    routed = msg["to_model"]
                elif event == "task_complete" and not msg.get("error"):
                    finished = True
                elif event in ("task_complete", "turn_aborted"):
                    turn = model = routed = None
    if turn and finished == completed:
        return routed or model
    return None


def reviewer_model(agent=None):
    """Only inspect the current chat or a direct child in its local thread tree."""
    owner = threads.current_thread()
    if not owner or (agent is not None and not threads.url(agent)):
        return None
    try:
        with state.reader() as db:
            if agent is not None and not db.execute(
                "SELECT 1 FROM thread_spawn_edges WHERE parent_thread_id=? AND child_thread_id=?",
                (owner, agent),
            ).fetchone():
                return None
            row = db.execute("SELECT rollout_path FROM threads WHERE id=?",
                             (agent or owner,)).fetchone()
        if row:
            return turn_model(row[0], completed=agent is not None)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
        return None
