"""Combine remote facts and local review receipts without advancing the review."""

import time

from ori.mr.review.messages import signed_finding
from ori.mr.review.plan import classify
from ori.mr.review.revision import reviewed_as
from ori.mr.threads import (
    completion_marker,
    conversation,
    fingerprint,
    substantive,
    summarize_threads,
)


def compact(item):
    """Keep only summary fields, excluding bodies, patches, job details and errors."""
    row = {k: item[k] for k in ("iid", "author", "draft", "title", "web_url", "state",
                               "version", "diff", "order", "target_tip") if k in item}
    for key in ("ci", "synthetic_ci"):
        checks = item.get(key)
        if checks and checks.get("commit"):
            row[key] = {k: checks[k] for k in ("commit", "state", "url", "current", "parents")
                        if k in checks}
        else:
            row[key] = None
    if "reviewed_as" in item:
        row["reviewed_as"] = item["reviewed_as"]
    marker = completion_marker(reviewed_as(item))
    row["discussions"] = []
    for discussion in item["discussions"]:
        if not discussion["notes"]:
            continue
        root = discussion["notes"][0]
        completed = marker in root["body"].splitlines()
        if discussion["status"] == "comment" and not completed:
            continue
        notes = substantive(discussion["notes"])
        status = discussion["status"]
        row["discussions"].append(dict(
            id=discussion["id"], status=status, signed=signed_finding(root["body"]),
            mixed=any(n["author"]["id"] != root["author"]["id"] for n in notes),
            conversation=conversation(notes),
            fingerprint=fingerprint(item, status, notes, discussion.get("outdated")),
            notes=[dict(id=root["id"], author=root["author"], system=root.get("system"),
                        body=marker if completed else "", created_at=root.get("created_at"))],
        ))
    return row


def assess_requests(state, data, *, review_existing=False):
    """Read each request once before applying separate review and author policies."""
    for item in data["requests"]:
        if "error" not in item:
            assess(state, item, data, review_existing=review_existing)


def assess(state, item, data, *, review_existing, include_own=True):
    """Combine the last remote observation with current local ownership and progress."""
    user_id = data["user_id"]
    summarize_threads(state, item, user_id)
    if item["version"]:
        item["pending_publications"] = bool(state.db.execute(
            "SELECT 1 FROM finding_publications WHERE scope=? AND iid=? "
            "AND discussion IS NULL AND discarded=0", (state.scope, item["iid"]),
        ).fetchone())
    now = time.time()
    item.update(classify(
        item, state.checkpoint(item["iid"]), state.current_claim(item["iid"]),
        review_existing=review_existing, include_own=include_own, user_id=user_id, now=now,
    ))
    missing = set(item.get("missing_agent_threads", ()))
    # Direct author checks use live discussions, outside the inventory.
    unseen = "observed_at" in data and not missing.issubset(item.get("missing_at_scan", ()))
    # An older snapshot cannot confirm a missing discussion or completion note.
    if (item["reason"] in ("threads_changed", "completion_pending", "missing_threads")
            and (unseen or data.get("observed_at", now) < item["checkpoint"]["reviewed_at"])):
        item.update(reason="syncing", action=None, review_needed=False)
    item["threads_syncing"] = unseen or item["reason"] == "syncing"
    if item["threads_syncing"]:
        # Even a resumable follow-up must not infer errors from an older inventory.
        item["missing_agent_threads"] = []
