"""Read terminal events for a known local Codex thread and its reviewers."""

import json
import sqlite3
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from ori.common.git import CheckError

from . import state, threads


def last_turn(path):
    try:
        stat = Path(path).stat()
    except (OSError, TypeError, ValueError):
        return None
    return read_turn(path, stat.st_ino, stat.st_size, stat.st_mtime_ns)


@lru_cache(maxsize=128)
def read_turn(path, inode, size, modified):
    """Avoid rescanning unchanged workers on every status refresh."""
    start = end = None
    blocked = False
    tokens = {}
    events = (b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"token_count"')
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
                    start, end, tokens = msg, None, {}
                elif msg["type"] == "token_count":
                    info = msg.get("info")
                    if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                        tokens = info["total_token_usage"]
                elif msg["type"] in ("task_complete", "turn_aborted"):
                    if not start or msg["turn_id"] != start["turn_id"]:
                        return None
                    if msg["completed_at"] < start["started_at"]:
                        return None
                    ended = msg["completed_at"]
                    elapsed = ended - start["started_at"]
                    blocked |= (msg.get("error") or {}).get("codex_error_info") == "cyber_policy"
                    if msg.get("error"):
                        end = "system_error"
                    else:
                        end = "turn_aborted" if msg["type"] == "turn_aborted" else "idle"
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    if end:
        fields = ("input_tokens", "cached_input_tokens", "output_tokens")
        return dict(outcome="cyber_policy" if blocked else end, seconds=elapsed, ended=ended,
                    **{k: tokens[k] for k in fields if type(tokens.get(k)) is int})
    if start and type(start.get("started_at")) is int:
        return dict(outcome="running", started=start["started_at"])


def terminal(db, thread):
    """A stopped parent can still have active children. Missing evidence waits."""
    rows = db.execute("""
        WITH RECURSIVE tree(id) AS (
            SELECT ? UNION SELECT e.child_thread_id FROM thread_spawn_edges e
            JOIN tree ON e.parent_thread_id = tree.id
        )
        SELECT tree.id, threads.rollout_path, threads.agent_path
        FROM tree LEFT JOIN threads USING(id)
    """, (thread,))
    results = []
    for tid, path, agent_path in rows:
        result = last_turn(path)
        if not result or result["outcome"] == "running":
            return None
        results.append((None if tid == thread else agent_path or "", result))
    outcomes = [result["outcome"] for _, result in results]
    outcome = ("cyber_policy" if "cyber_policy" in outcomes else
               next((value for value in outcomes if value != "idle"), "idle"))
    return outcome, results


def observed(thread):
    """Read a bound tree between dispatcher rounds without changing its ownership."""
    try:
        with state.reader() as db:
            return terminal(db, thread)
    except (OSError, ValueError, sqlite3.Error):
        return None


def running_children(thread):
    """Only a live turn in a direct child confirms that an assignment started."""
    try:
        with state.reader() as db:
            rows = db.execute("""
                SELECT t.agent_path, t.rollout_path FROM thread_spawn_edges e
                JOIN threads t ON t.id=e.child_thread_id WHERE e.parent_thread_id=?
            """, (thread,))
            return [(name, turn) for name, path in rows if name and
                    (turn := last_turn(path)) and turn["outcome"] == "running"]
    except (OSError, ValueError, sqlite3.Error):
        return []


def turn_evidence(path):
    """Use only the last turn. A runtime reroute supersedes its requested model."""
    turn = model = routed = None
    phase = None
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
                turn, model, routed, phase = msg["turn_id"], None, None, "running"
            elif turn and msg.get("turn_id", turn) == turn:
                if event == "model_reroute":
                    routed = msg["to_model"]
                elif event == "task_complete" and not msg.get("error"):
                    phase = "completed"
                elif event in ("task_complete", "turn_aborted"):
                    phase = "interrupted"
    if turn:
        return phase, routed or model


class InvalidChildSelector(ValueError):
    """No child was selected. A corrected selector can reuse the assignment."""


class ChildUnavailable(CheckError):
    """The issued child cannot yet be verified from local records."""


def dispatched_child(owner, agent, task_name, *, verify=False):
    """Require evidence for a native assessor UUID even when the reader is unavailable."""
    path = "/root/" + task_name
    if verify and agent != path:
        try:
            UUID(agent)
        except ValueError:
            if not agent.startswith("/root/"):
                raise InvalidChildSelector("expected the issued child path or UUID") from None
            raise ValueError("expected the issued child path or UUID") from None

    def unresolved():
        if verify and agent != path:
            raise ChildUnavailable("cannot verify the issued child, retry when available")
        return agent

    if not owner or not agent:
        return unresolved()
    try:
        with state.reader() as db:
            rows = db.execute("""
                SELECT t.id,t.agent_path FROM thread_spawn_edges e
                JOIN threads t ON t.id=e.child_thread_id WHERE e.parent_thread_id=?
                AND (t.id=? OR t.agent_path=? OR t.agent_path=?)
            """, (owner, agent, agent, path)).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return unresolved()
    if not rows:
        return unresolved()
    matches = [(key, name) for key, name in rows if agent in (key, name)]
    if len(matches) != 1 or matches[0][1] != path:
        raise ValueError("reviewer does not match the issued task")
    return matches[0][0]


def _reviewer(owner, agent):
    """Require one exact child under the coordinator that issued the assignment."""
    if not owner:
        return None, None
    try:
        with state.reader() as db:
            if agent is None:
                rows = db.execute("SELECT rollout_path FROM threads WHERE id=?", (owner,))
            else:
                # A path is local to this coordinator and can be reused across attempts.
                rows = db.execute("""
                    SELECT t.rollout_path FROM thread_spawn_edges e
                    JOIN threads t ON t.id=e.child_thread_id
                    WHERE e.parent_thread_id=? AND (t.id=? OR t.agent_path=?)
                """, (owner, agent, agent))
            matches = rows.fetchmany(2)
        if len(matches) == 1:
            path = matches[0][0]
            return path, turn_evidence(path)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None, None


def reviewer_turn(owner, agent):
    return _reviewer(owner, agent)[1]


def reviewer_evidence(agent=None):
    """Use only the current chat or a completed child of this coordinator."""
    return turn_usage(threads.current_thread(), agent)


def turn_usage(owner, agent):
    path, turn = _reviewer(owner, agent)
    if not turn or turn[0] != ("completed" if agent is not None else "running"):
        return {}
    usage = dict(model=turn[1]) if turn[1] else {}
    if agent and (last := last_turn(path)) and last["outcome"] == "idle":
        usage["execution_seconds"] = last["seconds"]
        counts = {k: v for k, v in last.items() if k.endswith("_tokens")}
        if counts:
            usage["tokens"] = counts
    return usage


def reviewer_model(agent=None):
    return reviewer_evidence(agent).get("model")
