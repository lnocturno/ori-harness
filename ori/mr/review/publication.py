"""Freeze verified review decisions, deliver them and reconcile forge receipts."""

import ori.mr.review.passes as mr_passes
import ori.mr.review.plan as mr_plan
from ori.mr.model import diff_identity
from ori.mr.review import candidates, evidence, history, journal, notes
from ori.mr.review.findings import render_thread
from ori.mr.review.revision import reviewed_as
from ori.mr.state import digest, mr_write
from ori.mr.threads import agent_finding, is_notice, notice_body


def thread_links(item, user_id):
    """Use the same agent findings as the CLI. Closed threads have no link."""
    links = {}
    for thread in item["discussions"]:
        if not agent_finding(thread, user_id):
            continue
        root = thread["notes"][0]
        url = root.get("url") or f"{item['web_url']}#note_{root['id']}"
        links[thread["id"]] = url if thread["status"] == "open" else None
    return links


def notify_unverified(review, reviewed, token, targets, text):
    """Re-read the completed review's discussions before each authorized reply."""
    sent = {}
    for tid in sorted(targets):
        item = notes.refresh(review, reviewed, token)
        thread = next((d for d in item["discussions"] if d["id"] == tid), None)
        if not thread or not thread["agent_created"] or thread["status"] != "open":
            continue
        messages = [n for n in thread["notes"] if not n.get("system")]
        if is_notice(messages[0], messages[-1]):
            continue
        body = notice_body(messages[0], text)
        reply = review.api.reply(item["iid"], tid, body)
        if (not reply.get("id") or reply.get("system") or reply["body"] != body
                or reply["author"]["id"] != review.api.user_id):
            raise ValueError("could not confirm the verification notice, refresh the discussion")
        sent[tid] = reply["id"]
    return sent


def publish_status(review, reviewed, token, passes, since, *, pending=None, automatic=False):
    iid = reviewed["iid"]
    version = reviewed["version"]
    text = review.messages.review_note(
        version, since, passes=passes, pending=pending, automatic=automatic,
        published=review.findings.published_discussions(iid, reviewed_as(reviewed)),
        threads=thread_links(reviewed, review.api.user_id),
    )
    note_id = notes.reconcile(review, reviewed, token, text)
    if not pending:
        with review.db:
            review.state.record_report(iid, reviewed_as(reviewed), note_id)
    return note_id


@mr_write
def confirm(review, iid, token, inspected, candidate, reason, payload):
    """Freeze one independently verified decision before any external write."""
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    passes = plan.get("passes")
    if not passes or plan.get("finished") or candidate not in candidates.pending(passes):
        raise ValueError("expected an undecided candidate in this review")
    assessment = candidates.confirmed(passes, candidate)
    if plan.get("assessor") or candidates.unassessed(passes):
        raise ValueError("finish triage of the outstanding observations")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("explain why the project permits publishing this defect")
    if not isinstance(payload, dict) or not isinstance(payload.get("finding"), dict):
        raise ValueError("expected a structured finding")
    attribution = assessment["attribution"]
    if payload["finding"].get("attribution", attribution) != attribution:
        raise ValueError("attribution conflicts with independent assessment")
    payload = dict(payload, finding=dict(payload["finding"], attribution=attribution))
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
    if review.findings.already_published(iid, reviewed_as(item), pinned):
        raise ValueError("finding already published, link the existing discussion")
    passes["ready"] = dict(candidate=candidate, assessment=assessment["id"],
                           reason=reason, inspected=inspected, models=models,
                           language=review.messages.language,
                           diff=list(diff_identity(refs)), payload=payload, pinned=pinned)
    with review.db:
        journal.save(review.db, plan)
        review.state.save_plan(iid, token, plan)
    return dict(confirmed=candidate, id=candidate)


def recover(review, item, plan, *, replacing=False):
    """Match late forge visibility even after the permission to send was retired."""
    passes = plan.get("passes", {})
    intent = passes.get("awaiting_receipt") or (passes.get("ready") if replacing else None)
    if intent and (marker := intent.get("marker")):
        if receipt := review.findings.receipt(item["iid"], marker):
            record_receipt(review, item, plan, receipt)
            return True
    return False


def record_receipt(review, item, plan, receipt):
    """Apply the receipt to its original revision, even if a push has replaced it."""
    passes = plan["passes"]
    ready = passes.pop("awaiting_receipt", None) or passes.pop("ready")
    key = ready["candidate"]
    passes.setdefault("verifications", {})[key] = ready["reason"]
    decision = dict(status="published", discussion=receipt["discussion"])
    published = review.findings.published_discussions(item["iid"], reviewed_as(plan))
    if receipt["discussion"] not in published:
        raise ValueError("missing publication receipt for this revision")
    passes.setdefault("decisions", {})[key] = decision
    if mr_plan.next_step(plan)["pending_roles"]:
        passes.update(partial=True, note_due=True)
        review.db.execute(
            "UPDATE followups SET note_id=NULL WHERE scope=? AND iid=? AND revision=?",
            (review.scope, item["iid"], digest(reviewed_as(plan))),
        )
    history.sample(review, item["iid"], plan)


@mr_write
def publish_ready(review, iid, token, retry=None):
    """Deliver one confirmed finding, or flush the report after a batch."""
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    passes = plan.get("passes")
    if plan.get("finished"):
        raise ValueError("expected an active code review")
    ready = (passes or {}).get("ready")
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
            receipt = _deliver(review, iid, token, ready["inspected"], payload)
        item = review.api.discussion_snapshot(iid)
        plan, _ = review.observe_claimed_threads(item, token)
        passes = plan["passes"]
        with review.db:
            record_receipt(review, item, plan, receipt)
            review.state.save_plan(iid, token, plan)
        # A later claim can finish the batch even if this worker stops here.
        return dict(receipt, note_due=bool(passes.get("note_due")))

    pending = mr_plan.next_step(plan)["pending_roles"]
    if not pending or not passes.get("note_due"):
        retired = notes.retire(review, item, notes.obsolete(review, item))
        return dict(retired=retired) if retired else {}
    phases = evidence.progress(plan, pending)
    with review.db:
        # Keep the observed models even if the forge loses the acknowledgement.
        history.sample(review, iid, plan)
        review.state.save_plan(iid, token, plan)
    progress = mr_passes.with_rechecks(passes, plan.get("rechecked", {}))
    # A reply can invalidate a saved vote before the progress note is rendered.
    # Project only live coverage without changing the grants or coordinator decisions.
    assigned = mr_passes.assigned_threads(progress)
    stale = {d["id"]: "unverified" for d in item["discussions"]
             if d["agent_created"] and d["status"] == "open" and not d["verdict"]
             and d["id"] in assigned}
    if stale:
        progress = dict(progress, rechecked=progress.get("rechecked", {}) | stale)
    note = publish_status(review, item, token, progress, plan["reviewed_from"], pending=phases,
                          automatic=plan["scheduled"])
    with review.db:
        # Posting renews the claim and can collect a peer's new checkpoints.
        _, plan = review.state.current_claim(iid)
        history.sample(review, iid, plan)
        del plan["passes"]["note_due"]
        review.state.save_plan(iid, token, plan)
    return dict(status_note=note)


def authorize(review, iid, token, plan, refs, pinned, marker, inspected):
    """Bind the marker to the exact approval in the last transaction before sending."""
    passes = plan["passes"]
    ready = passes.get("ready")
    if (not ready or ready["diff"] != list(diff_identity(refs))
            or ready["pinned"] != pinned or ready["inspected"] != inspected):
        raise ValueError("finding or placement changed, verify the decision again")
    assessment = candidates.confirmed(passes, ready["candidate"])
    finding = ready["payload"]["finding"]
    if (assessment["id"] != ready["assessment"]
            or assessment["attribution"] != finding["attribution"]
            or ready["candidate"] not in candidates.pending(passes)):
        raise ValueError("the independent assessment changed")
    if plan.get("assessor") or candidates.unassessed(passes):
        raise ValueError("finish triage of the outstanding observations")
    # Retrying a frozen request still has to satisfy the current project policy.
    review.messages.format_finding(finding)
    if review.messages.language != ready["language"]:
        raise ValueError("review language changed, confirm the finding again")
    ready["marker"] = marker
    journal.save(review.db, plan)
    review.state.save_plan(iid, token, plan)


def _deliver(review, iid, token, inspected, payload):
    item = review.api.pin_revision(iid)
    if not isinstance(payload, dict) or not item["version"]:
        raise ValueError("expected a finding and an available diff version")
    version = item["version"]
    refs = item["diff"]
    with review.db:
        plan = review.renew(item, token)
    if plan["action"] == "follow_up" or plan.get("finished"):
        raise ValueError("new findings require an active code review")
    if "passes" not in plan:
        raise ValueError("select the reviewer assignments with plan-passes")
    retry = set(payload) == {"retry"}
    if retry:
        marker = payload["retry"]
        if not isinstance(marker, str):
            raise ValueError("expected the pending publication marker")
        pinned = review.findings.retry(iid, version, marker)
    else:
        ready = plan["passes"].get("ready")
        pinned = render_thread(
            review.api, review.messages, iid, refs["id"], payload, expected=refs,
            models=ready["models"] if ready else mr_passes.reviewer_models(plan["passes"]),
        )
    # Reconcile a lost response and check all discussions after locating the quote.
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    with review.db:
        if diff_identity(item["diff"]) != diff_identity(refs):
            raise ValueError("diff changed during placement, refresh the request")
        if not retry:
            marker = review.findings.prepare(iid, item, pinned)
            history.labels(review.db, plan["passes"]["sample"], marker, payload["finding"])
        authorize(review, iid, token, plan, refs, pinned, marker, inspected)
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
        for key in ("ready", "awaiting_receipt"):
            if passes.get(key, {}).get("marker") == marker:
                del passes[key]
                journal.save(review.db, plan)
                review.state.save_plan(iid, token, plan)
        return {"discarded": True}
