"""Reconcile one public review report with the current request and its discussions."""

import re
from dataclasses import dataclass

from ori.mr.model import Identifier, digest
from ori.mr.review.revision import reviewed_as
from ori.mr.threads import completion_marker

STAMP = re.compile(r"<!-- ori-mr-report:([0-9a-f]{64}):([0-9a-f]{64}) -->")
ARCHIVED = "<!-- ori-mr-archived -->"


@dataclass(frozen=True)
class ReportNote:
    id: Identifier
    discussion: str
    text: str
    revision: str
    position: str
    replies: bool


def stamped(scope, iid, text, revision, position):
    fingerprint = digest([scope, iid, text, revision, position])
    return f"{text}\n\n<!-- ori-mr-report:{position}:{fingerprint} -->\n{revision}"


def reports(review, item):
    """Exclude findings, reviews, other authors and manually edited notes."""
    for thread in item["discussions"]:
        if thread["agent_created"] or not thread["notes"]:
            continue
        root, *replies = thread["notes"]
        if (root.get("system") or root.get("position") or "review_state" in root
                or root["author"]["id"] != review.api.user_id):
            continue
        text, _, trailer = root["body"].rpartition("\n\n")
        stamp, _, revision = trailer.partition("\n")
        match = STAMP.fullmatch(stamp)
        if not match:
            continue
        position = match[1]
        if root["body"] == stamped(review.scope, item["iid"], text, revision, position):
            yield ReportNote(root["id"], thread["id"], text, revision, position,
                             any(not n.get("system") for n in replies))


def obsolete(review, item):
    current = completion_marker(reviewed_as(item))
    return [note for note in reports(review, item) if note.revision != current]


def position(item, managed):
    """GitHub lists inline and issue comments separately. Never compare their IDs for age."""
    roots = {note.discussion for note in managed}
    activity = []
    for thread in item["discussions"]:
        if not thread["notes"]:
            continue
        root = thread["notes"][0]
        if thread["id"] in roots or root["body"].endswith(ARCHIVED):
            continue
        ids = [n["id"] for n in thread["notes"] if not n.get("system") and n.get("body")]
        if ids:
            activity.append((thread["id"], ids))
    return digest(sorted(activity))


def write(review, iid, body, previous=None):
    if previous is None:
        note = review.api.post_note(iid, body)
    else:
        note = review.api.edit_note(iid, previous, body)
    if (not note.get("id") or note.get("system") or note["author"]["id"] != review.api.user_id
            or note["body"] != body or previous is not None and note["id"] != previous):
        raise ValueError("could not confirm the review report; refresh the MR")
    return note["id"]


def retire(review, item, old):
    if old and item["pending_publications"]:
        raise ValueError("reconcile pending publications before updating review reports")
    for note in old:
        if note.replies:
            archived = review.messages.superseded(note.text) + "\n\n" + ARCHIVED
            write(review, item["iid"], archived, note.id)
        else:
            review.api.delete_note(item["iid"], note.id)
    return [note.id for note in old]


def refresh(review, reviewed, token):
    item = review.api.discussion_snapshot(reviewed["iid"])
    review.observe_claimed_threads(item, token)
    if (item["pending_publications"] or item["version"] != reviewed["version"]
            or item["threads_at"] != reviewed["threads_at"]):
        raise ValueError("version or agent threads changed before posting; refresh the MR")
    return item


def reconcile(review, reviewed, token, text):
    """Publish first. A retry finds the replacement even after a lost response."""
    item = refresh(review, reviewed, token)
    managed = list(reports(review, item))
    if text is None:
        retire(review, item, managed)
        return None

    iid = item["iid"]
    revision = completion_marker(reviewed_as(item))
    place = position(item, managed)
    current = [n for n in managed if n.revision == revision and n.position == place]
    same = next((n for n in current if n.text == text), None)
    if same:
        keep = same.id
    else:
        previous = next((n.id for n in current if not n.replies), None)
        body = stamped(review.scope, iid, text, revision, place)
        keep = write(review, iid, body, previous)
        if any(n.id != keep for n in managed):
            # Recheck the claim and replies before removing any earlier report.
            item = refresh(review, reviewed, token)
            managed = list(reports(review, item))
            if not any(n.id == keep and n.text == text and n.revision == revision
                       and n.position == place for n in managed):
                raise ValueError("replacement report not visible yet; refresh the MR")
    retire(review, item, [n for n in managed if n.id != keep])
    return keep
