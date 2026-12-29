"""Publish one review report per revision."""

from ori.mr.state import digest
from ori.mr.threads import completion_marker


def publish_status(review, reviewed, token, passes, since, *, pending=()):
    iid = reviewed["iid"]
    version = reviewed["version"]
    marker = completion_marker(version)
    body = review.messages.review_note(
        version, since, passes=passes, pending=pending,
        published=len(review.findings.published_discussions(iid, version)),
        outstanding=len(reviewed["outstanding_agent_threads"]),
    )
    body += "\n\n" + marker
    # Reconcile the forge first, including after a write with a lost response.
    item = review.api.discussion_snapshot(iid)
    review.observe_claimed_threads(item, token)
    if (
        item["pending_publications"]
        or item["version"] != version
        or item["threads_at"] != reviewed["threads_at"]
    ):
        raise ValueError("version or agent threads changed before posting; refresh the MR")
    existing = next(
        (
            d["notes"][0]
            for d in item["discussions"]
            if d["notes"]
            and d["notes"][0]["author"]["id"] == review.api.user_id
            and marker in d["notes"][0]["body"].splitlines()
        ),
        None,
    )
    if not existing:
        note = review.api.post_note(iid, body)
    elif existing["body"] == body:
        note = existing
    else:
        note = review.api.edit_note(iid, existing["id"], body)
    if (not note.get("id") or note.get("system")
            or note["author"]["id"] != review.api.user_id or note["body"] != body
            or (existing and note["id"] != existing["id"])):
        raise ValueError("could not confirm the completion note; refresh the MR")
    if pending:
        return note["id"]
    with review.db:
        review.db.execute(
            """UPDATE followups SET note_id=?
               WHERE scope=? AND iid=? AND revision=?""",
            (note["id"], review.scope, iid, digest(version)),
        )
        return note["id"]
