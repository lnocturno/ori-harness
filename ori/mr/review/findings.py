"""Place reviewer findings and reconcile publication with local ownership."""

import json
import uuid

from ori.agents.codex import has_review_signature
from ori.mr.model import (
    DiffRefs,
    Finding,
    Identifier,
    ReviewForge,
    ReviewMessages,
    diff_identity,
    digest,
)
from ori.mr.review.revision import reviewed_as


def render_thread(
    api: ReviewForge, messages: ReviewMessages, iid: int, diff_id: Identifier,
    payload: dict, *, expected: DiffRefs | None = None, models: list[str] | None = None,
) -> Finding:
    if not isinstance(payload, dict) or set(payload) not in ({"finding"}, {"finding", "anchor"}):
        raise ValueError("expected structured finding and optional quote anchor")
    finding = payload["finding"]
    if models is not None:
        if not isinstance(finding, dict) or "models" in finding:
            raise ValueError("model IDs for publication come from reviewer evidence")
        finding = dict(finding, models=models)
    refs, patches = None, []
    if "anchor" in payload:
        if not isinstance(payload["anchor"], dict):
            raise ValueError("expected a quote anchor")
        refs, patches = api.diff(iid, diff_id)
        if expected is not None and diff_identity(expected) != diff_identity(refs):
            raise ValueError("quote anchor does not match the pinned diff version")
    position, location = api.placement(payload.get("anchor"), refs, patches)
    draft = Finding(body=messages.format_finding(finding, location=location))
    if not draft["body"].strip():
        raise ValueError("expected a nonempty finding")
    if position:
        draft["position"] = position
    return draft


def matches(root, sent):
    return (root["body"].replace("\r\n", "\n") == sent["body"].replace("\r\n", "\n")
            and root.get("position") == sent.get("position"))


class FindingJournal:
    def __init__(self, db, scope, user_id):
        self.db = db
        self.scope = scope
        self.user_id = user_id

    def key(self, iid, version, payload):
        # Later reports can change the footer, never the identity of a posted finding.
        body, separator, footer = payload["body"].rpartition("\n\n")
        if separator and has_review_signature(footer):
            payload = dict(payload, body=body)
        # Paths, side and lines locate the finding on this patch. Physical commit
        # coordinates remain part of the exact delivery, never its identity.
        if position := payload.get("position"):
            payload = dict(payload, position={k: v for k, v in position.items()
                                              if k not in ("head", "base")})
        return self.scope, iid, json.dumps(version, sort_keys=True), digest(payload)

    def already_published(self, iid, version, payload):
        return self.db.execute(
            """SELECT 1 FROM finding_publications WHERE scope=? AND iid=?
               AND revision=? AND identity=? AND discussion IS NOT NULL""",
            self.key(iid, version, payload),
        ).fetchone() is not None

    def prepare(self, iid, item, payload):
        """Deduplicate on the logical patch, but retry only the exact pinned write."""
        key = self.key(iid, reviewed_as(item), payload)
        delivery = dict(version=item["version"], payload=payload)
        marker = f"<!-- ori-mr-finding:{uuid.uuid4().hex} -->"
        return self.db.execute(
            """INSERT INTO finding_publications(scope, iid, revision, identity, payload, marker)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scope, iid, revision, identity)
               DO UPDATE SET discarded=0, payload=CASE WHEN discarded THEN excluded.payload
                                                       ELSE payload END RETURNING marker""",
            (*key, json.dumps(delivery, sort_keys=True), marker),
        ).fetchone()[0]

    def retry(self, iid, version, marker):
        row = self.db.execute(
            """SELECT payload FROM finding_publications
               WHERE scope=? AND iid=? AND marker=? AND discarded=0""",
            (self.scope, iid, marker),
        ).fetchone()
        if not row or (delivery := json.loads(row[0]))["version"] != version:
            raise ValueError("unknown finding marker for this revision")
        return delivery["payload"]

    def confirm(self, iid, marker, discussion, *, sent=None):
        root = next(iter(discussion["notes"]), None)
        if (
            not discussion.get("id") or not root or not root.get("id") or root.get("system")
            or discussion["status"] == "comment" or (sent and not matches(root, sent))
            or root["author"]["id"] != self.user_id
            or marker not in root["body"].splitlines()
        ):
            raise ValueError("could not confirm the marked finding, refresh discussions")
        receipt = (discussion["id"], root["id"])
        self.db.execute(
            "INSERT INTO agent_threads VALUES (?, ?, ?, ?)", (self.scope, iid, *receipt)
        )
        self.db.execute(
            """UPDATE finding_publications SET discussion=?, root_note=?
               WHERE scope=? AND iid=? AND marker=?""",
            (*receipt, self.scope, iid, marker),
        )

    def receipt(self, iid, marker):
        row = self.db.execute(
            """SELECT discussion, root_note FROM finding_publications
               WHERE scope=? AND iid=? AND marker=? AND discussion IS NOT NULL""",
            (self.scope, iid, marker),
        ).fetchone()
        if row:
            return {"iid": iid, "discussion": row[0], "root_note": row[1]}

    def original_root(self, iid, tid, note):
        row = self.db.execute(
            """SELECT payload, marker FROM finding_publications
               WHERE scope=? AND iid=? AND discussion=? AND root_note=?""",
            (self.scope, iid, tid, note["id"]),
        ).fetchone()
        if not row:
            return False
        expected = json.loads(row[0])["payload"]
        expected["body"] += "\n\n" + row[1]
        return matches(note, expected)

    def published_discussions(self, iid, version):
        return {row[0] for row in self.db.execute(
            "SELECT discussion FROM finding_publications WHERE scope=? AND iid=? "
            "AND revision=? AND discussion IS NOT NULL",
            (self.scope, iid, json.dumps(version, sort_keys=True)),
        )}

    def reconcile(self, iid, discussions):
        rows = self.db.execute(
            """SELECT marker, payload, discarded FROM finding_publications
               WHERE scope=? AND iid=? AND discussion IS NULL""",
            (self.scope, iid),
        ).fetchall()
        if not rows:
            return []
        markers = {row[0] for row in rows}
        by_marker = {}
        for discussion in discussions:
            root = next(iter(discussion["notes"]), None)
            if root and not root.get("system") and root["author"]["id"] == self.user_id:
                for line in root["body"].splitlines():
                    if line in markers:
                        if line in by_marker and by_marker[line]["id"] != discussion["id"]:
                            raise ValueError("ambiguous finding marker, inspect discussions")
                        by_marker[line] = discussion
        pending = []
        for marker, raw, discarded in rows:
            delivery = json.loads(raw)
            if marker in by_marker:
                discussion = by_marker[marker]
                if discussion["notes"][0].get("position") != delivery["payload"].get("position"):
                    raise ValueError("marked finding is at a different position")
                # A root edited after publication still belongs to the agent.
                # Only the original text can pass without a fresh verdict.
                self.confirm(iid, marker, discussion)
            elif not discarded:
                pending.append(dict(marker=marker, **delivery))
        return pending

    def discard(self, iid, marker):
        result = self.db.execute(
            """UPDATE finding_publications SET discarded=1
               WHERE scope=? AND iid=? AND marker=? AND discussion IS NULL""",
            (self.scope, iid, marker),
        )
        if not result.rowcount:
            raise ValueError("no unpublished finding with this marker; refresh discussions")
