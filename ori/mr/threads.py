"""Observe discussions, bind verdicts and reconcile open agent findings."""

import json
import uuid

import ori.mr.review.history as history
import ori.mr.review.passes as mr_passes
import ori.mr.review.plan as mr_plan
from ori.mr.model import ReviewForge
from ori.mr.review.messages import signed_finding
from ori.mr.state import digest


def registered(db, scope, iid):
    return dict(db.execute(
        "SELECT discussion, root_note FROM agent_threads WHERE scope=? AND iid=?", (scope, iid)
    ))


def owns(owned, discussion, user_id):
    root = next(iter(discussion["notes"]), None)
    return bool(root and not root.get("system") and discussion["id"] in owned
                and owned[discussion["id"]] == root["id"] and root["author"]["id"] == user_id)


def agent_finding(thread, user_id):
    """Count signed roots for reporting without granting authority to edit them."""
    if thread.get("agent_created"):
        return True
    root = next(iter(thread["notes"]), None)
    if not root or root.get("system") or root["author"]["id"] != user_id:
        return False
    return thread["signed"] if "signed" in thread else signed_finding(root["body"])


def conversation(notes):
    """Match author feedback across pushes that move anchors or mark lines outdated."""
    return digest([(n["id"], n["author"]["id"], n["body"]) for n in notes if not n.get("system")])


def discussion_evidence(item):
    snapshots = {}
    for thread in item["discussions"]:
        messages = [(n["id"], n["author"]["id"], n["body"]) for n in thread["notes"]
                    if not n.get("system") and n.get("body", "").strip()]
        if messages:
            state = (thread["status"], thread.get("outdated"))
            snapshots[thread["id"]] = digest((state, messages))
    return snapshots


def reply_marker(version, discussion, body, seen_at):
    key = [version, discussion, body, seen_at]
    return f"<!-- ori-mr-reply:{digest(key)} -->"


def completion_marker(version):
    return f"<!-- ori-mr-review:{digest(version)} -->"


def fingerprint(version, status, notes, outdated):
    fields = ("id", "body", "position", "updated_at", "resolved", "resolved_at")
    state = (status, outdated) if outdated is not None else status
    return digest([version, state, [
        [note.get(k) for k in fields] for note in notes
    ]])


def missing_reason(ids):
    return "Missing review threads: " + ", ".join(ids)


def summarize_threads(state, item, user_id):
    iid = item["iid"]
    owned = registered(state.db, state.scope, iid)
    revision = (state.scope, iid, digest(item["version"]))
    row = state.db.execute(
        """SELECT threads, note_id FROM followups
           WHERE scope=? AND iid=? AND revision=?""", revision,
    ).fetchone()
    previous = json.loads(row[0]) if row else {}
    note_id = row[1] if row else None
    if note_id:
        marker = completion_marker(item["version"])
        if not any(
            d["notes"] and d["notes"][0]["id"] == note_id
            and d["notes"][0]["author"]["id"] == user_id
            and marker in d["notes"][0]["body"].splitlines()
            for d in item["discussions"]
        ):
            note_id = None
    threads = dict.fromkeys(owned, "missing")
    pending_resolutions = []
    for discussion in item["discussions"]:
        key = discussion["id"]
        discussion["agent_created"] = owns(owned, discussion, user_id)
        if discussion["agent_created"]:
            status = discussion["status"]
            if "seen_at" not in discussion:
                # An inventory read never records a new observation or issues a verdict.
                seen_at, verdict = "changed", None
                saved = state.db.execute(
                    "SELECT fingerprint, seen_at, verdict FROM thread_reviews "
                    "WHERE scope=? AND iid=? AND discussion=?", (state.scope, iid, key),
                ).fetchone()
                if saved and saved[0] == discussion["fingerprint"]:
                    seen_at = saved[1]
                    verdict = json.loads(saved[2]) if saved[2] else None
            else:
                seen_at = discussion["seen_at"]
                verdict = discussion["verdict"]
            threads[key] = seen_at if status == "open" else status
            discussion["remaining"] = (digest([seen_at, verdict]) if verdict and
                                        verdict["status"] in ("partial", "unchanged") else None)
            verdict = (verdict or {}).get("status")
            if status == "open" and verdict in mr_passes.RESOLVABLE:
                if previous.get(key) == "kept:" + seen_at:
                    threads[key] = previous[key]
                else:
                    pending_resolutions.append(key)
        elif (key not in owned and discussion["status"] == "open"
              and agent_finding(discussion, user_id)):
            # Only opening or closing this root affects the public outcome.
            threads[key] = "signed"
    changed = sorted(key for key in threads.keys() | previous.keys()
                     if threads.get(key) != previous.get(key))
    outstanding = sorted(key for key, state in threads.items() if state != "resolved")
    item.update(
        threads_at=digest(threads),
        changed_agent_threads=changed,
        pending_resolutions=sorted(pending_resolutions),
        outstanding_agent_threads=outstanding,
        missing_agent_threads=sorted(key for key, value in threads.items() if value == "missing"),
        completion_note_id=note_id,
    )
    return threads


class ThreadJournal:
    def __init__(self, journal, api: ReviewForge, findings):
        self.journal = journal
        self.scope = journal.scope
        self.db = journal.db
        self.api = api
        self.findings = findings

    def observe_thread(self, item, tid, status, notes, *, outdated=None):
        version = item["version"]

        messages = [note for note in notes if not note.get("system")]
        current = fingerprint(version, status, messages, outdated)
        key = (self.scope, item["iid"], tid)
        row = self.db.execute(
            "SELECT fingerprint, seen_at, verdict FROM thread_reviews "
            "WHERE scope=? AND iid=? AND discussion=?", key,
        ).fetchone()
        if not row or row[0] != current:
            seen_at = uuid.uuid4().hex
            verdict = None
            if (row and row[2] and messages
                    and row[0] == fingerprint(version, status, messages[:-1], outdated)):
                # Carry a decision only over the single reply sent for that snapshot.
                # A fresh read also covers a successful write whose response was lost.
                last = messages[-1]
                body, sep, marker = last["body"].rpartition("\n\n")
                if (sep and last["author"]["id"] == self.api.user_id
                        and marker == reply_marker(version, tid, body, row[1])):
                    verdict = json.loads(row[2])
                    if "seen_at" in verdict:
                        verdict["seen_at"] = seen_at
            # Only the very first open root can be covered by publication.
            # Returning to identical text after an observed change still needs review.
            initial_root = (row is None and status == "open" and len(messages) == 1
                            and self.findings.original_root(item["iid"], tid, messages[0]))
            self.db.execute("INSERT OR REPLACE INTO thread_reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (*key, current, seen_at, json.dumps(verdict) if verdict else None,
                             initial_root))
            return seen_at, verdict
        return row[1], json.loads(row[2]) if row[2] else None

    def thread_status(self, item):
        iid = item["iid"]
        item["pending_publications"] = self.findings.reconcile(iid, item["discussions"])
        item["discussion_at"] = digest(item["discussions"])
        owned = registered(self.db, self.scope, iid)
        for discussion in item["discussions"]:
            if owns(owned, discussion, self.api.user_id):
                discussion["seen_at"], discussion["verdict"] = self.observe_thread(
                    item, discussion["id"], discussion["status"], discussion["notes"],
                    outdated=discussion.get("outdated"),
                )
        threads = summarize_threads(self.journal, item, self.api.user_id)
        for key in item["missing_agent_threads"]:
            self.observe_thread(item, key, "missing", [])
        return threads

    def new_assignments(self, item, plan):
        """Assign registered open roots, excluding our own unchanged publication."""
        published = self.findings.published_discussions(item["iid"], item["version"])
        initial = self.initial_roots(item["iid"])
        fresh = published & initial
        return sorted(d["id"] for d in item["discussions"]
                      if d["agent_created"] and d["status"] == "open"
                      and d["id"] not in fresh
                      and (plan["action"] != "follow_up"
                           or d["id"] in item["changed_agent_threads"] and d["verdict"] is None))

    @staticmethod
    def pin_assignments(item, passes):
        seen = passes.setdefault("thread_seen", {})
        for d in item["discussions"]:
            if d["id"] in passes["thread_ids"]:
                seen[d["id"]] = d["seen_at"]

    def refresh_assignments(self, item, plan):
        """Spend retries only on snapshots that still have a budget."""
        passes = plan["passes"]
        open_ids = set(self.new_assignments(item, plan))
        seen = passes.get("thread_seen", {})
        changed = {d["id"] for d in item["discussions"] if d["id"] in open_ids
                   and d["verdict"] is None and d["seen_at"] != seen.get(d["id"])}
        slots = {s for s in passes["required"] if mr_plan.role_of(s) == "threads"}
        if not changed and slots and slots <= passes["results"].keys():
            return

        previous = set(passes.get("thread_ids", ()))
        targets = (previous & open_ids) - mr_plan.exhausted_threads(passes)
        if not changed and targets == previous:
            return
        # A different discussion snapshot needs new immutable assignments for all replicas.
        passes["thread_batch"] = passes.get("thread_batch", 1) + 1
        if verdicts := mr_passes.thread_verdicts(passes):
            for tid, verdict in verdicts.items():
                if tid not in changed:
                    passes.setdefault("rechecked", {})[tid] = verdict["status"]
            targets.clear()
        for slot in slots:
            if prior := passes["results"].pop(slot, None):
                passes.setdefault("in_progress", {})[slot] = prior
            for key in ("issued_at", "recorded_at"):
                passes.get(key, {}).pop(slot, None)
            if changed:
                passes.get("interruptions", {}).pop(slot, None)
        if "threads" not in passes["required"]:
            passes["required"].append("threads")
        for tid in changed:
            plan.get("rechecked", {}).pop(tid, None)
            passes.get("rechecked", {}).pop(tid, None)
            passes.get("thread_failures", {}).pop(tid, None)
        passes["thread_ids"] = sorted(targets | changed)
        self.pin_assignments(item, passes)

    def initial_roots(self, iid):
        return {row[0] for row in self.db.execute(
            "SELECT discussion FROM thread_reviews WHERE scope=? AND iid=? AND initial_root=1",
            (self.scope, iid),
        )}

    def threads_to_recheck(self, item, plan):
        passes = plan.get("passes") or {}
        receipt = passes and mr_passes.thread_verdicts(passes)
        if plan["action"] == "follow_up":
            assigned = set(item["changed_agent_threads"])
        else:
            assigned = set(passes.get("closed_thread_ids", ()))
            published = self.findings.published_discussions(item["iid"], item["version"])
            initial = self.initial_roots(item["iid"])
            assigned.update(published - initial)
            if receipt:
                assigned.update(passes["thread_ids"])
            if passes and ("threads" not in passes["required"] or receipt):
                # A lost publication response can leave a prior version's thread
                # unregistered until after the threads assignment is frozen.
                assigned.update(d["id"] for d in item["discussions"] if d["id"] not in published)
            # Even a tree-identical amend can require the coordinator to recheck findings.
            if passes and "threads" not in passes["required"]:
                last = self.journal.checkpoint(item["iid"])
                if last:
                    key = digest(last["version"])
                    row = self.db.execute("SELECT threads FROM followups "
                                          "WHERE scope=? AND iid=? AND revision=?",
                                          (self.scope, item["iid"], key)).fetchone()
                    if row:
                        assigned.update(json.loads(row[0]))
        # A late reply must not inherit the exhausted snapshot's exemption.
        exhausted = mr_plan.exhausted_threads(passes)
        assigned.difference_update(exhausted)
        seen = passes.get("thread_seen", {})
        assigned.update(d["id"] for d in item["discussions"]
                        if d["id"] in seen and d.get("seen_at") != seen[d["id"]])
        if not receipt:
            # The assigned reviewers still own the check while they can report or retry.
            assigned.difference_update(set(passes.get("thread_ids", ())) - exhausted)
        return sorted(d["id"] for d in item["discussions"] if d["id"] in assigned
                      and d["agent_created"] and d["status"] == "open" and d["verdict"] is None)

    def save_verdict(self, iid, tid, seen_at, verdict):
        saved = self.db.execute("UPDATE thread_reviews SET verdict=? WHERE scope=? AND iid=? "
                                "AND discussion=? AND seen_at=?",
                                (json.dumps(verdict), self.scope, iid, tid, seen_at))
        if saved.rowcount:
            history.verdict(self.db, self.scope, iid, tid, verdict["status"])

    def update(self, item, discussion_id, body, verdict, seen_at):
        iid = item["iid"]
        thread = next((d for d in item["discussions"] if d["id"] == discussion_id), None)
        if not thread or not thread["agent_created"]:
            raise ValueError("expected a registered agent thread")
        if isinstance(body, str) and body.strip() and seen_at:
            marker = reply_marker(item["version"], discussion_id, body, seen_at)
            for note in thread["notes"][1:]:
                if (not note.get("system") and note["author"]["id"] == self.api.user_id
                        and note["body"] == body + "\n\n" + marker):
                    return {"reply": note["id"]}
        if thread["status"] != "open":
            raise ValueError("expected an open registered agent thread")
        if seen_at is not None and body is None:
            if thread["seen_at"] != seen_at:
                raise ValueError("discussion changed; inspect it again")
            mr_passes.validate_thread_verdicts({discussion_id: verdict}, [discussion_id])
            if verdict.get("seen_at", seen_at) != seen_at:
                raise ValueError("verdict belongs to another discussion snapshot")
            with self.db:
                self.save_verdict(iid, discussion_id, seen_at, verdict)
            return {"discussion": discussion_id, "verdict": verdict}
        if body is None:
            if (thread["verdict"] or {}).get("status") not in mr_passes.RESOLVABLE:
                raise ValueError("resolution requires a current fixed or withdrawn verdict")
        elif not isinstance(body, str) or not body.strip():
            raise ValueError("expected a nonempty reply")
        elif not seen_at:
            raise ValueError("a reply requires the inspected discussion snapshot")
        elif seen_at != thread["seen_at"]:
            raise ValueError("discussion changed; inspect it again before replying")
        if body is not None:
            marked = body + "\n\n" + marker
            note = self.api.reply(iid, discussion_id, marked)
            if (not note.get("id") or note.get("system")
                    or note["author"]["id"] != self.api.user_id
                    or note["body"] != marked):
                raise ValueError("could not confirm the reply, refresh the discussion")
            return {"reply": note["id"]}
        result = self.api.resolve(iid, discussion_id)
        if (result["id"] != discussion_id or result["status"] != "resolved"
                or not result["notes"] or result["notes"][0]["id"] != thread["notes"][0]["id"]
                or result["notes"][0]["author"]["id"] != self.api.user_id):
            raise ValueError("the forge did not confirm the resolution; refresh the discussion")
        with self.db:
            self.observe_thread(item, discussion_id, "resolved", result["notes"],
                                outdated=result.get("outdated"))
        return {"resolved": discussion_id}
