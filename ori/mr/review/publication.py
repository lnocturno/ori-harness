"""Freeze verified review decisions, deliver them and reconcile forge receipts."""

import ori.mr.review.passes as mr_passes
import ori.mr.review.plan as mr_plan
from ori.mr.model import diff_identity
from ori.mr.review import candidates, evidence, history, journal
from ori.mr.review.findings import render_thread
from ori.mr.state import digest, mr_write
from ori.mr.threads import completion_marker, discussion_evidence


def thread_links(item):
    """Use only owned roots. A closed thread has no outstanding link."""
    links = {}
    for thread in item["discussions"]:
        if not thread["agent_created"]:
            continue
        root = thread["notes"][0]
        url = root.get("url") or f"{item['web_url']}#note_{root['id']}"
        links[thread["id"]] = url if thread["status"] == "open" else None
    return links


def own_comments(review, item):
    # A reply can turn a standalone report into an open or resolved discussion.
    for discussion in item["discussions"]:
        if discussion["notes"] and not discussion["agent_created"]:
            root = discussion["notes"][0]
            if not root.get("system") and root["author"]["id"] == review.api.user_id:
                yield root


def progress_marker(review, iid, body):
    fingerprint = digest([review.scope, iid, body])
    return f"<!-- ori-mr-progress:{fingerprint} -->"


def obsolete_progress(review, item):
    """Only untouched, owned progress reports for a different revision qualify."""
    current = completion_marker(item["version"])
    for note in own_comments(review, item):
        body, _, marker = note["body"].rpartition("\n")
        if (marker.startswith("<!-- ori-mr-progress:") and not body.endswith(current)
                and marker == progress_marker(review, item["iid"], body)):
            yield note, body


def write_note(review, iid, body, existing):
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
    return note


def retire_progress(review, item):
    retired = []
    for note, body in obsolete_progress(review, item):
        if item["pending_publications"]:
            raise ValueError("reconcile pending publications before updating review reports")
        replacement = review.messages.superseded(body)
        write_note(review, item["iid"], replacement, note)
        retired.append(note["id"])
    return retired


def publish_status(review, reviewed, token, passes, since, *, pending=None, automatic=False):
    iid = reviewed["iid"]
    version = reviewed["version"]
    marker = completion_marker(version)
    body = review.messages.review_note(
        version, since, passes=passes, pending=pending, automatic=automatic,
        published=review.findings.published_discussions(iid, version),
        threads=thread_links(reviewed),
    )
    body += "\n\n" + marker
    if pending:
        body += "\n" + progress_marker(review, iid, body)
    # Reconcile the forge first, including after a write with a lost response.
    item = review.api.discussion_snapshot(iid)
    review.observe_claimed_threads(item, token)
    if (
        item["pending_publications"]
        or item["version"] != version
        or item["threads_at"] != reviewed["threads_at"]
    ):
        raise ValueError("version or agent threads changed before posting; refresh the MR")
    if retire_progress(review, item):
        # The old note changed the discussion snapshot. Check the claim again.
        item = review.api.discussion_snapshot(iid)
        review.observe_claimed_threads(item, token)
        if item["pending_publications"] or item["threads_at"] != reviewed["threads_at"]:
            raise ValueError("agent threads changed before posting; refresh the MR")
    existing = next((note for note in own_comments(review, item)
                     if marker in note["body"].splitlines()), None)
    note = write_note(review, iid, body, existing)
    if pending:
        return note["id"]
    with review.db:
        review.db.execute(
            """UPDATE followups SET note_id=?
               WHERE scope=? AND iid=? AND revision=?""",
            (note["id"], review.scope, iid, digest(version)),
        )
        return note["id"]


@mr_write
def confirm(review, iid, token, inspected, candidate, reason, payload):
    """Freeze one independently verified decision before any external write."""
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    passes = plan.get("passes")
    if not passes or plan.get("finished") or candidate not in candidates.pending(passes):
        raise ValueError("expected an undecided candidate in this review")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("explain independent verification against the pinned code")
    if (item["discussion_at"] != inspected or item["pending_publications"]
            or review.threads.threads_to_recheck(item, plan)):
        raise ValueError("reconcile the current discussions first")
    ready = passes.get("ready")
    if ready and (ready["candidate"] != candidate or ready.get("marker")):
        raise ValueError("settle the existing publication first")
    refs = item["diff"]
    models = evidence.finding_models(passes, candidate)
    pinned = render_thread(review.api, review.messages, iid, refs["id"], payload, expected=refs,
                           models=models)
    if review.findings.already_published(iid, item["version"], pinned):
        raise ValueError("finding already published, link the existing discussion")
    passes["ready"] = dict(candidate=candidate, reason=reason, inspected=inspected,
                           models=models, diff=list(diff_identity(refs)),
                           payload=payload, pinned=pinned)
    with review.db:
        journal.save(review.db, review.scope, iid, plan)
        review.state.save_plan(iid, token, plan)
    return dict(confirmed=candidate, id=passes["ids"][candidate])


def record_receipt(review, item, plan, receipt):
    """Apply the receipt to its original revision, even if a push has replaced it."""
    passes = plan["passes"]
    ready = passes.pop("ready")
    key = ready["candidate"]
    passes.setdefault("verifications", {})[key] = ready["reason"]
    decision = dict(status="published", discussion=receipt["discussion"])
    published = review.findings.published_discussions(item["iid"], plan["version"])
    candidates.decide(passes, {key: decision}, discussion_evidence(item), published)
    if mr_plan.next_step(plan)["pending_roles"]:
        passes.update(partial=True, note_due=True)
        review.db.execute(
            "UPDATE followups SET note_id=NULL WHERE scope=? AND iid=? AND revision=?",
            (review.scope, item["iid"], digest(plan["version"])),
        )
    journal.sample(review, item["iid"], plan)


@mr_write
def publish_ready(review, iid, token, retry=None):
    """Deliver one confirmed finding, or flush the report after a batch."""
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    passes = plan.get("passes")
    if not passes or plan.get("finished"):
        if not retry and not plan.get("finished") and (retired := retire_progress(review, item)):
            return dict(superseded=retired)
        raise ValueError("expected an active code review")
    ready = passes.get("ready")
    if retry and (not ready or ready.get("marker") != retry):
        raise ValueError("expected this decision's pending marker")
    if ready:
        marker = ready.get("marker")
        receipt = review.findings.receipt(iid, marker) if marker else None
        if not receipt:
            if marker and retry != marker:
                raise ValueError("delivery is uncertain, reconcile the pending intent first")
            if (ready["diff"] != list(diff_identity(item["diff"]))
                    or ready["inspected"] != item["discussion_at"]):
                raise ValueError("review snapshot changed, verify the decision again")
            payload = {"retry": marker} if marker else ready["payload"]
            receipt = deliver(review, iid, token, ready["inspected"], payload, ready=ready)
        item = review.api.discussion_snapshot(iid)
        plan, _ = review.observe_claimed_threads(item, token)
        passes = plan["passes"]
        with review.db:
            record_receipt(review, item, plan, receipt)
            review.state.save_plan(iid, token, plan)
        # A later claim can finish the batch even if this worker stops here.
        return dict(receipt, note_due=bool(passes.get("note_due")))

    pending = mr_plan.next_step(plan)["pending_roles"]
    if not passes.get("note_due") or not pending:
        retired = retire_progress(review, item)
        return dict(superseded=retired) if retired else {}
    phases = evidence.progress(plan, pending)
    note = publish_status(review, item, token, passes, plan["reviewed_from"], pending=phases,
                          automatic=plan["scheduled"])
    with review.db:
        journal.sample(review, iid, plan)
        del passes["note_due"]
        review.state.save_plan(iid, token, plan)
    return dict(status_note=note)


def deliver(review, iid, token, inspected, payload, *, ready=None):
    item = review.api.pin_revision(iid)
    if not isinstance(payload, dict) or not item["version"]:
        raise ValueError("expected a finding and an available diff version")
    version = item["version"]
    refs = item["diff"]
    with review.db:
        plan = review.renew(item, token)
    if plan["action"] == "follow_up" or plan.get("finished"):
        raise ValueError("new findings require an active code review")
    if ready is None:
        mr_passes.require_results(plan)
    elif (plan["passes"].get("ready") != ready
          or ready["diff"] != list(diff_identity(refs))):
        raise ValueError("the confirmed revision or finding changed")
    retry = set(payload) == {"retry"}
    if retry:
        marker = payload["retry"]
        if not isinstance(marker, str):
            raise ValueError("expected the pending publication marker")
        pinned = review.findings.retry(iid, version, marker)
    else:
        pinned = render_thread(
            review.api, review.messages, iid, refs["id"], payload, expected=refs,
            models=ready["models"] if ready else mr_passes.reviewer_models(plan["passes"]),
        )
    if ready and ready["pinned"] != pinned:
        raise ValueError("finding or placement changed, verify the decision again")
    # Reconcile a lost response and check all discussions after locating the quote.
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    with review.db:
        if diff_identity(item["diff"]) != diff_identity(refs):
            raise ValueError("diff changed during placement, refresh the request")
        if not retry:
            marker = review.findings.prepare(iid, version, pinned)
            history.labels(review.db, plan["passes"]["sample"], marker, payload["finding"])
        if ready:
            plan["passes"]["ready"]["marker"] = marker
            journal.save(review.db, review.scope, iid, plan)
            review.state.save_plan(iid, token, plan)
        receipt = review.findings.receipt(iid, marker)
        if receipt:
            return receipt
        if any(not retry or pending["marker"] != marker
               for pending in item["pending_publications"]):
            raise ValueError("delivery is uncertain, reconcile the pending intent first")
        if item["discussion_at"] != inspected or review.threads.threads_to_recheck(item, plan):
            raise ValueError("refresh discussions and recheck outstanding threads")
    # Commit the intent before the request, without holding a database write lock.
    marked = {**pinned, "body": pinned["body"] + "\n\n" + marker}
    result = review.api.create_thread(iid, refs, marked)
    with review.db:
        review.findings.confirm(iid, marker, result, sent=marked)
        review.threads.observe_thread(item, result["id"], result["status"], result["notes"],
                                      outdated=result.get("outdated"))
        return review.findings.receipt(iid, marker)


@mr_write
def discard(review, iid, token, marker):
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    with review.db:
        receipt = review.findings.receipt(iid, marker)
        if receipt:
            return receipt
        review.findings.discard(iid, marker)
        review.db.execute("UPDATE review_decisions SET marker=NULL WHERE marker=?", (marker,))
        passes = plan.get("passes", {})
        if passes.get("ready", {}).get("marker") == marker:
            del passes["ready"]
            journal.save(review.db, review.scope, iid, plan)
            review.state.save_plan(iid, token, plan)
        return {"discarded": True}
