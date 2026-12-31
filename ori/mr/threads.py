"""Observe discussions, bind verdicts and reconcile open agent findings."""

import json
import uuid

import ori.mr.review.history as history
import ori.mr.review.passes as mr_passes
import ori.mr.review.plan as mr_plan
from ori.mr.model import ReviewForge
from ori.mr.review.messages import signed_finding
from ori.mr.review.revision import reviewed_as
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


def notice_body(root, text):
    stamp = digest([root["id"], root["author"]["id"], text])
    return f"{text}\n\n<!-- ori-mr-unverified:{stamp} -->"


def is_notice(root, note):
    body = note.get("body") or ""
    text, _, marker = body.rpartition("\n\n")
    return (marker.startswith("<!-- ori-mr-unverified:") and note["id"] != root["id"]
            and note["author"]["id"] == root["author"]["id"]
            and body == notice_body(root, text))


def substantive(notes):
    """Keep terminal notices out of review evidence and author feedback."""
    return [n for n in notes if not n.get("system") and not is_notice(notes[0], n)]


def conversation(notes):
    """Match author feedback across pushes that move anchors or mark lines outdated."""
    return digest([(n["id"], n["author"]["id"], n["body"]) for n in substantive(notes)])


def discussion_evidence(item):
    snapshots = {}
    for thread in item["discussions"]:
        messages = [(n["id"], n["author"]["id"], n["body"])
                    for n in substantive(thread["notes"]) if n.get("body", "").strip()]
        if messages:
            state = (thread["status"], thread.get("outdated"))
            snapshots[thread["id"]] = digest((state, messages))
    return snapshots


def reply_marker(version, discussion, body, seen_at):
    key = [version, discussion, body, seen_at]
    return f"<!-- ori-mr-reply:{digest(key)} -->"


def completion_marker(version):
    return f"<!-- ori-mr-review:{digest(version)} -->"


def fingerprint(item, status, notes, outdated):
    fields = ("id", "author", "body", "updated_at", "resolved", "resolved_at")
    content = digest([reviewed_as(item), status, [
        [note.get(k) for k in fields] for note in notes
    ]])
    anchor = digest([outdated, [note.get("position") for note in notes]])
    return ".".join((content, digest(item["version"]), anchor))


def same_snapshot(saved, current):
    """Ignore anchor movement only across equivalent physical revisions."""
    if saved == current:
        return True
    try:
        content, pin, _ = saved.split(".")
        latest, actual, _ = current.split(".")
    except ValueError:
        return False
    return content == latest and pin != actual


def missing_reason(ids):
    return "Missing review threads: " + ", ".join(ids)


def summarize_threads(state, item, user_id):
    iid = item["iid"]
    owned = registered(state.db, state.scope, iid)
    for discussion in item["discussions"]:
        discussion["agent_created"] = owns(owned, discussion, user_id)
    if not item["version"]:
        # Root ownership is independent of the pending diff. Verdicts are not.
        present = {d["id"] for d in item["discussions"] if d["agent_created"]}
        item["missing_agent_threads"] = sorted(owned.keys() - present)
        return
    revision = (state.scope, iid, digest(reviewed_as(item)))
    row = state.db.execute(
        """SELECT threads, note_id FROM followups
           WHERE scope=? AND iid=? AND revision=?""", revision,
    ).fetchone()
    previous = json.loads(row[0]) if row else {}
    note_id = row[1] if row else None
    if note_id:
        marker = completion_marker(reviewed_as(item))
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
        if discussion["agent_created"]:
            status = discussion["status"]
            if "seen_at" not in discussion:
                # An inventory read never records a new observation or issues a verdict.
                seen_at, verdict = "changed", None
                saved = state.db.execute(
                    "SELECT fingerprint, seen_at, verdict FROM thread_reviews "
                    "WHERE scope=? AND iid=? AND discussion=?", (state.scope, iid, key),
                ).fetchone()
                if saved and same_snapshot(saved[0], discussion["fingerprint"]):
                    seen_at = saved[1]
                    verdict = json.loads(saved[2]) if saved[2] else None
                # A confirmed reply can carry the verdict to a new snapshot.
                discussion["has_verdict"] = verdict is not None
            else:
                seen_at = discussion["seen_at"]
                verdict = discussion["verdict"]
            threads[key] = seen_at if status == "open" else status
            # A reused verdict counts for coverage. Only a review of the author's
            # output can reopen already handled feedback on that head.
            fresh = verdict and verdict.pop("checked_head", None) == item["version"]["head"]
            discussion["remaining"] = (digest([seen_at, verdict]) if fresh and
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


def save_verdict(journal, iid, tid, seen_at, verdict, head):
    if verdict:
        verdict = dict(verdict, checked_head=head)
    saved = journal.db.execute("UPDATE thread_reviews SET verdict=? WHERE scope=? AND iid=? "
                               "AND discussion=? AND seen_at=?",
                               (json.dumps(verdict) if verdict else None,
                                journal.scope, iid, tid, seen_at))
    if saved.rowcount:
        status = verdict["status"] if verdict else "unverified"
        history.verdict(journal.db, journal.scope, iid, tid, status)


class ThreadJournal:
    def __init__(self, journal, api: ReviewForge, findings):
        self.journal = journal
        self.scope = journal.scope
        self.db = journal.db
        self.api = api
        self.findings = findings

    def observe_thread(self, item, tid, status, notes, *, outdated=None):
        messages = substantive(notes)
        current = fingerprint(item, status, messages, outdated)
        key = (self.scope, item["iid"], tid)
        row = self.db.execute(
            "SELECT fingerprint, seen_at, verdict FROM thread_reviews "
            "WHERE scope=? AND iid=? AND discussion=?", key,
        ).fetchone()
        if not row or not same_snapshot(row[0], current):
            seen_at = uuid.uuid4().hex
            verdict = None
            if (row and row[2] and messages
                    and same_snapshot(row[0], fingerprint(item, status, messages[:-1], outdated))):
                # Carry a decision only over the single reply sent for that snapshot.
                # A fresh read also covers a successful write whose response was lost.
                last = messages[-1]
                body, sep, marker = last["body"].rpartition("\n\n")
                if (sep and last["author"]["id"] == self.api.user_id
                        and marker == reply_marker(reviewed_as(item), tid, body, row[1])):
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
        if row[0] != current:
            self.db.execute(
                "UPDATE thread_reviews SET fingerprint=? WHERE scope=? AND iid=? AND discussion=?",
                (current, *key),
            )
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

    def candidates(self, item):
        """Own open roots except unchanged findings just published on this revision."""
        published = self.findings.published_discussions(item["iid"], reviewed_as(item))
        fresh = published & self.initial_roots(item["iid"])
        return {d["id"]: d for d in item["discussions"]
                if d["agent_created"] and d["status"] == "open" and d["id"] not in fresh}

    def follow_up(self, item, budget, previous):
        """A real reply starts a new round only if a changed thread has credit."""
        eligible = self.candidates(item)
        changed = {tid for tid in item["changed_agent_threads"]
                   if tid in eligible and eligible[tid]["verdict"] is None}
        if not changed:
            return None
        triggers = changed - mr_plan.exhausted_threads(budget)
        extra = eligible.keys() - changed if triggers else set()
        previous = previous or dict(required=[], results={})
        slots = [s for s in previous["required"] if mr_plan.role_of(s) == "threads"]
        assignments = previous.get("assignments", {})
        checks = dict(scope="threads", required=slots or ["threads"], paths=[], results={},
                      assignments={s: assignments[s] for s in slots},
                      thread_ids=sorted(triggers) + sorted(changed - triggers | extra),
                      passive_threads=sorted(extra))
        # A reply on a peer cannot turn a missing independent vote into consensus.
        settled = mr_passes.thread_verdicts(previous).keys() | previous.get("rechecked", {}).keys()
        partial = extra - settled
        for slot, votes in mr_plan.thread_reports(previous).items():
            saved = {tid: row for tid, row in votes.items()
                     if tid in partial and row.get("seen_at") == eligible[tid]["seen_at"]}
            if saved:
                checks.setdefault("in_progress", {})[slot] = dict(
                    slot=slot, role="threads", agent=None, ids=[], findings=[],
                    thread_verdicts=saved,
                )
        return checks

    @staticmethod
    def pin_assignments(item, passes):
        seen = passes.setdefault("thread_seen", {})
        for d in item["discussions"]:
            if d["id"] in passes["thread_ids"]:
                seen[d["id"]] = d["seen_at"]

    def refresh_assignments(self, item, plan, *, retry=False):
        """Distinguish a new round from recovery of a partially saved batch."""
        passes = plan["passes"]
        eligible = self.candidates(item)
        if not eligible and "thread_ids" not in passes:
            return
        passes.update(mr_passes.with_rechecks(passes, plan.get("rechecked", {})))
        passes.update(mr_passes.with_closures(passes, item))
        seen = passes.get("thread_seen", {})
        changed = {tid for tid, d in eligible.items()
                   if d["verdict"] is None and d["seen_at"] != seen.get(tid)
                   and (plan["action"] != "follow_up" or tid in item["changed_agent_threads"])}
        for tid in changed:
            plan.get("rechecked", {}).pop(tid, None)
            passes.get("rechecked", {}).pop(tid, None)

        reports = mr_passes.thread_verdicts(passes)
        # Split votes have no common snapshot and require a coordinator decision.
        settled = {tid: row["status"] for tid, row in reports.items() if "seen_at" in row}
        settled.update(passes.get("rechecked", {}))
        split = {tid for tid, row in reports.items() if "seen_at" not in row}
        conflicts = split - passes.get("rechecked", {}).keys() - changed
        assigned = mr_passes.assigned_threads(passes)
        gaps = {tid for tid in (assigned & eligible.keys()) - conflicts
                if settled.get(tid, "unverified") == "unverified"}
        extra = set(passes.get("passive_threads", ())) | (gaps & settled.keys())
        passes["passive_threads"] = sorted((extra & gaps) - changed) if not retry else []
        targets = changed | gaps
        triggers = mr_plan.thread_triggers(plan, targets)
        files = mr_plan.file_retry(plan)
        # Reclaiming a partially reported assignment must preserve each replica's votes.
        recovering = any(mr_plan.role_of(s) == "threads" and s not in passes["results"]
                         for s in passes["required"])
        fresh = retry or bool(changed & triggers) or (files and not recovering)
        if fresh and (triggers or files):
            targets = eligible.keys() - conflicts
            passes["passive_threads"] = sorted(targets - triggers)
        elif not triggers and not files:
            targets = changed
        ids = sorted(triggers) + sorted(targets - triggers)
        if not targets and not changed:
            if "thread_ids" in passes:
                passes["thread_ids"] = []
            if not any(mr_plan.role_of(s) == "threads" for s in passes.get("issued_at", {})):
                # The trigger closed before dispatch. Keep the existing live receipts.
                for tid in extra & eligible.keys():
                    if plan["action"] == "follow_up":
                        seen.pop(tid, None)
                    elif seen.get(tid) == eligible[tid]["seen_at"] and eligible[tid]["verdict"]:
                        passes.setdefault("rechecked", {})[tid] = eligible[tid]["verdict"]["status"]
            return
        if (not changed and not fresh and ids == passes.get("thread_ids")
                and not targets.intersection(settled)):
            return
        self.assign_round(item, plan, ids, changed, settled)

    def assign_round(self, item, plan, ids, changed, settled):
        """Keep independent votes when a new scope needs fresh immutable grants."""
        passes = plan["passes"]
        targets = set(ids)
        passes["thread_batch"] = passes.get("thread_batch", 1) + 1
        for tid, status in settled.items():
            if tid not in targets and tid not in changed:
                passes.setdefault("rechecked", {})[tid] = status
        for tid in targets:
            passes.get("rechecked", {}).pop(tid, None)
            plan.get("rechecked", {}).pop(tid, None)
        keep = set(passes.get("thread_seen", ())) - changed - settled.keys()
        for slot in passes["required"]:
            if mr_plan.role_of(slot) != "threads":
                continue
            prior = passes["results"].get(slot) or passes.get("in_progress", {}).get(slot)
            if prior:
                votes = prior.get("thread_verdicts", {})
                prior["thread_verdicts"] = {tid: row for tid, row in votes.items()
                                            if tid in keep}
                if targets <= prior["thread_verdicts"].keys():
                    continue
                passes["results"].pop(slot, None)
                passes.setdefault("in_progress", {})[slot] = prior
            for key in ("issued_at", "recorded_at"):
                passes.get(key, {}).pop(slot, None)
        if "threads" not in passes["required"]:
            passes["required"].append("threads")
        passes["thread_ids"] = ids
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
            assigned.update(tid for tid, row in receipt.items() if "seen_at" not in row)
        elif passes:
            # A lost publication response can leave an older root unregistered
            # until the final read, even when Threads ran out of retries.
            assigned = set(self.candidates(item))
        else:
            published = self.findings.published_discussions(item["iid"], reviewed_as(item))
            assigned = published - self.initial_roots(item["iid"])
        # Missing votes belong to the reviewers. Disagreement and late replies need
        # independent reconciliation even if an earlier snapshot ran out of retries.
        seen = passes.get("thread_seen", {})
        pending = seen.keys() - set(receipt or ()) - passes.get("rechecked", {}).keys()
        assigned.difference_update(pending)
        pending &= mr_plan.thread_triggers(plan, passes.get("thread_ids", ()))
        assigned.update(d["id"] for d in item["discussions"]
                        if d["id"] in seen and d["id"] not in pending
                        and d.get("seen_at") != seen[d["id"]])
        return sorted(d["id"] for d in item["discussions"] if d["id"] in assigned
                      and d["agent_created"] and d["status"] == "open" and d["verdict"] is None)

    def update(self, item, discussion_id, body, verdict, seen_at):
        iid = item["iid"]
        thread = next((d for d in item["discussions"] if d["id"] == discussion_id), None)
        if not thread or not thread["agent_created"]:
            raise ValueError("expected a registered agent thread")
        if isinstance(body, str) and body.strip() and seen_at:
            marker = reply_marker(reviewed_as(item), discussion_id, body, seen_at)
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
                save_verdict(self.journal, iid, discussion_id, seen_at, verdict,
                             item["version"]["head"])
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
