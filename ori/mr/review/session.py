"""Run one claimed review, including pinned passes and publication."""

import json
import time
import uuid

import ori.mr.review.candidates as mr_candidates
import ori.mr.review.history as history
import ori.mr.review.journal as journal
import ori.mr.review.passes as mr_passes
import ori.mr.review.plan as mr_plan
import ori.mr.review.tasks as tasks
from ori.mr.model import ReviewForge, ReviewMessages, diff_identity, older
from ori.mr.review.findings import FindingJournal, render_thread
from ori.mr.state import ReviewJournal, digest, mr_write
from ori.mr.threads import ThreadJournal, completion_marker, discussion_evidence, missing_reason

CLAIM_SECONDS = 2 * 60 * 60


class StaleReview(ValueError):
    """The requested revision is no longer reviewable."""


def summarize_checkpoint(item):
    """Trim the completed review in this response only. Keep the active plan intact."""
    passes = (item.get("checkpoint") or {}).get("passes")
    if not passes:
        return
    for key in ("carried_candidates", "decisions", "duplicate_snapshots", "paths", "carried_paths",
                "ids"):
        passes.pop(key, None)
    for receipt in passes["results"].values():
        for key in ("coverage", "findings", "thread_verdicts"):
            receipt.pop(key, None)


class Claims:
    """Release a local reservation even when the forge is unavailable."""

    def __init__(self, db, scope):
        self.state = ReviewJournal(db, scope)
        self.db = db
        self.scope = scope

    @mr_write
    def release(self, iid, token):
        """Relinquish ownership but leave the plan and all saved results for the next claim."""
        with self.db:
            result = self.db.execute(
                "UPDATE claims SET token=NULL, expires=0 WHERE scope=? AND iid=? AND token=?",
                (self.scope, iid, token),
            )
            if result.rowcount:
                self.db.execute("DELETE FROM review_access WHERE token=?", (token,))
        if result.rowcount:
            tasks.cleanup(self, iid, token)
        return {"released": bool(result.rowcount)}


class Review(Claims):
    def __init__(self, api: ReviewForge, db, messages: ReviewMessages, *, kernel_review=True):
        super().__init__(db, api.scope)
        self.kernel_review = kernel_review
        self.api = api
        self.messages = messages
        self.findings = FindingJournal(db, self.scope, api.user_id)
        self.threads = ThreadJournal(self.state, api, self.findings)

    def journal(self, iid):
        return dict(entries=journal.entries(self.db, self.scope, iid))

    def check_scope(self, scope):
        if scope == "kernel" and not self.kernel_review:
            raise ValueError("kernel review is disabled for this project, use standard scope")

    def describe(self, item, review_existing=False, *, include_own=True):
        """Classify a snapshot without replaying its observations into the journal."""
        iid = item["iid"]
        claim = self.state.current_claim(iid)
        return self.classify(item, claim, review_existing, include_own)

    def classify(self, item, claim, review_existing, include_own):
        item.update(mr_plan.classify(
            item, self.state.checkpoint(item["iid"]), claim, review_existing=review_existing,
            include_own=include_own, user_id=self.api.user_id, now=time.time(),
        ))
        return item

    def observe(self, item):
        # Commit complete observations even if a later operation is rejected.
        if item["version"] is not None and "discussions" in item:
            with self.db:
                return self.threads.thread_status(item)

    def require_ready(self, item, version_id):
        if (
            item["state"] != "open"
            or item["draft"]
            or not item["version"]
            or str(item["version"]["id"]) != str(version_id)
        ):
            ref = self.api.reference(item["iid"])
            raise StaleReview(f"{ref} is not ready at version {version_id}, scan again")

    @mr_write
    def start(self, iid, version_id=None, *, again=False, worker=None,
              include_own=True, review_existing=True):
        """Return one observed snapshot and acquire only a current, eligible MR."""
        item = self.api.review_snapshot(iid)
        if version_id is not None:
            self.require_ready(item, version_id)
        self.observe(item)
        version = item["version"]
        if item["draft"] or item["state"] != "open" or not version:
            result = dict(claimed=False, reason=self.describe(item)["reason"])
        else:
            result = self.acquire(item, again=again, context=True, worker=worker,
                                  include_own=include_own, review_existing=review_existing)
        if not result["claimed"]:
            return {**self.context(item), **result, "next_action": "stop"}
        return result

    @mr_write
    def claim(self, iid, version_id, again=False, *, repeat=False, token=None, worker=None):
        item = self.api.review_snapshot(iid)
        self.require_ready(item, version_id)
        self.observe(item)
        return self.acquire(item, again, repeat=repeat, token=token, worker=worker)

    def acquire(self, item, again=False, *, repeat=False, token=None, context=False,
                worker=None, review_existing=True, include_own=True):
        iid = item["iid"]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            claim = self.state.current_claim(iid)
            status = self.classify(item, claim, review_existing, include_own)
            last = status["checkpoint"]
            if last and older(item, last):
                raise ValueError(f"{self.api.reference(iid)} already has a newer checkpoint")
            saved = claim[1] if claim else {}
            if saved and older(item, saved):
                raise ValueError(f"{self.api.reference(iid)} already has a newer claim")
            owner = {}
            if token is not None:
                owner = self.renew(item, token)
            elif status["claim_expires_at"] is not None:
                return {"claimed": False, "reason": status["reason"]}

            if repeat:
                if not mr_plan.can_review_incrementally(last, item):
                    raise ValueError(
                        f"{self.api.reference(iid)} needs an earlier completed review "
                        "on the same target and source branches and repositories"
                    )
                action = "incremental_review"
            elif again:
                action = "full_review"
            elif not status["review_needed"]:
                return {"claimed": False, "reason": status["reason"]}
            else:
                action = status["action"]
            since = None
            if action == "incremental_review":
                since = last["version"]["head"]
            elif action == "follow_up":
                since = last["reviewed_from"]
            now = int(time.time())
            plan = dict(
                action=action,
                reviewed_from=since,
                version=item["version"],
                worker=worker or owner.get("worker"),
                started_at=owner.get("started_at", now),
            )
            if "order" in item:
                plan["order"] = item["order"]
            mr_candidates.refresh_duplicates(saved.get("passes"), discussion_evidence(item))
            resume = not again and (status["reason"] == "unfinished" or token)
            if resume and saved.get("action") == action and "passes" in saved:
                plan["passes"] = saved["passes"]
                if status["reason"] == "unfinished" and "brief" in saved:
                    plan["brief"] = saved["brief"]
                history.sample(self, iid, plan)
            elif carried := mr_candidates.carry(saved):
                plan["carried_candidates"] = carried
            # A restored plan may predate the current project configuration.
            self.check_scope(plan.get("passes", {}).get("scope"))
            self.db.execute("DELETE FROM review_access WHERE scope=? AND iid=?", (self.scope, iid))
            token = token or uuid.uuid4().hex
            self.db.execute(
                """INSERT OR REPLACE INTO claims(scope, iid, token, expires, plan)
                   VALUES (?, ?, ?, ?, ?)""",
                (self.scope, iid, token, now + CLAIM_SECONDS, json.dumps(plan)),
            )
            if context:
                # The pre-claim snapshot can describe a released assignment.
                item.pop("assignment", None)
                item.update(review_plan=plan, prior_reason=item.pop("reason"), review_needed=True,
                            claim_expires_at=now + CLAIM_SECONDS)
                self.context(item, token)
        result = {"claimed": True, "token": token, "action": action}
        if action == "incremental_review":
            result["previous_version"] = last["version"]
        return {**item, **result} if context else result

    def renew(self, item, token):
        version_id = (item["version"] or {}).get("id")
        if version_id is None:
            raise ValueError("the current diff version is unavailable")
        self.require_ready(item, version_id)
        now = int(time.time())
        result = self.db.execute(
            """UPDATE claims SET expires=?
               WHERE scope=? AND iid=? AND token=? AND expires>? RETURNING plan""",
            (now + CLAIM_SECONDS, self.scope, item["iid"], token, now),
        )
        row = result.fetchone()
        if not row:
            ref = self.api.reference(item["iid"])
            raise ValueError(f"{ref} review claim lost or version changed, scan again")
        plan = json.loads(row[0])
        if plan["version"] != item["version"] or older(item, plan):
            raise ValueError("review version changed, release and claim again")
        if older(plan, item):
            plan["order"] = item["order"]
            self.state.save_plan(item["iid"], token, plan)
        return plan

    @mr_write
    def promote_full(self, iid, token):
        item = self.api.discussion_snapshot(iid)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            if plan["action"] == "follow_up":
                raise ValueError("use an explicit full review to repeat a completed revision")
            if plan["action"] != "full_review":
                mr_candidates.refresh_duplicates(plan.get("passes"), discussion_evidence(item))
                if carried := mr_candidates.carry(plan):
                    plan["carried_candidates"] = carried
                plan.pop("passes", None)
                plan.pop("issued", None)
                plan.pop("assignment_ids", None)
                plan.pop("stopped", None)
            plan.update(action="full_review", reviewed_from=None)
            self.db.execute(
                "UPDATE claims SET plan=? WHERE scope=? AND iid=? AND token=?",
                (json.dumps(plan), self.scope, iid, token),
            )
        return {"action": plan["action"]}

    @mr_write
    def interrupt(self, iid, token, role):
        with self.db:
            plan = self.renew(self.api.pin_revision(iid), token)
            mr_plan.interrupt(plan, role)
            self.db.execute("DELETE FROM review_access WHERE token=? AND role=?", (token, role))
            self.state.save_plan(iid, token, plan)
        return mr_plan.next_step(plan)

    @mr_write
    def review_passes(
        self, iid, token, *, scope=None, role=None, agent=None, models=None,
        coverage=None, findings=None, thread_verdicts=None, ids=None,
    ):
        self.check_scope(scope)
        item = (self.api.discussion_snapshot(iid) if scope is not None or role == "threads"
                else self.api.pin_revision(iid))
        plan, threads = self.observe_claimed_threads(item, token)
        with self.db:
            if plan.get("finished"):
                raise ValueError("review already completed")
            passes = plan.get("passes")
            if passes:
                self.check_scope(passes["scope"])
            if scope is not None and passes is None:
                last = self.state.checkpoint(iid)
                thread_ids = sorted(d["id"] for d in item["discussions"]
                                    if d["agent_created"] and d["status"] == "open")
                changes = []
                if plan["action"] == "full_review" and scope != "empty":
                    v = plan["version"]
                    changes = mr_passes.changed_files(
                        self.api.repo, v["base"], v["head"]
                    )
                required = mr_passes.assignments(
                    plan["action"],
                    scope,
                    item["version"],
                    last["version"] if last else None,
                    self.api.repo, thread_ids=thread_ids, changes=changes,
                )
                passes = dict(scope=scope, required=required, results={},
                              planned_at=int(time.time()))
                if plan["action"] == "full_review":
                    passes["paths"] = [new for _, new in changes]
                else:
                    inventory = mr_passes.incremental_inventory(
                        self.api.repo, last, plan["version"]
                    )
                    if not required and inventory["carried_paths"]:
                        raise ValueError("use standard scope to review outstanding paths")
                    passes.update(inventory)
                if "carried_candidates" in plan:
                    passes["carried_candidates"] = plan.pop("carried_candidates")
                passes["closed_thread_ids"] = sorted(tid for tid, status in threads.items()
                                                     if status in {"resolved", "missing"})
                if "threads" in required:
                    passes["thread_ids"] = thread_ids
                plan["passes"] = passes
            elif passes is None or (scope is not None and scope != passes["scope"]):
                raise ValueError("select the review scope once with plan-passes")
            if role is not None:
                first_result = role not in passes["results"]
                if role in plan.get("stopped", ()):
                    raise ValueError("this reviewer stopped, acquire a new claim to retry")
                if ids is not None:
                    if role not in plan.get("issued", {}):
                        raise ValueError("prepare this round with ori mr review tasks first")
                    findings = journal.report_findings(plan, role, ids)
                mr_passes.record(passes, role, agent, models=models, coverage=coverage,
                                 findings=findings, thread_verdicts=thread_verdicts,
                                 interrupted=next(iter(mr_plan.waived(plan)), None))
                passes.get("in_progress", {}).pop(role, None)
                self.db.execute("DELETE FROM review_access WHERE token=? AND role=?", (token, role))
                if first_result:
                    passes.setdefault("recorded_at", {})[role] = int(time.time())
                if role == "threads" and first_result:
                    for tid, verdict in (thread_verdicts or {}).items():
                        if "seen_at" in verdict:
                            self.threads.save_verdict(iid, tid, verdict["seen_at"], verdict)
                        else:
                            # A missing discussion has no inspected snapshot to bind.
                            self.db.execute("UPDATE thread_reviews SET verdict=NULL "
                                            "WHERE scope=? AND iid=? AND discussion=?",
                                            (self.scope, iid, tid))
            history.sample(self, iid, plan)
            self.state.save_plan(iid, token, plan)
            extra = {}
            if role == "threads":
                # Re-read verdicts after binding them to the observed discussion IDs.
                self.threads.thread_status(item)
                extra["recheck_threads"] = self.threads.threads_to_recheck(item, plan)
        if role is None:
            extra.update({key: passes[key] for key in
                          ("scope", "required", "paths", "thread_ids", "carried_paths",
                           "carried_candidates") if key in passes})
        if role is None and passes.get("required"):
            extra["assigned_paths"] = passes.get("assigned_paths") or tasks.paths_for(passes, {})
        return {**extra, **mr_plan.next_step(plan),
                "pending_candidates": mr_candidates.pending(passes),
                **mr_passes.coverage_summary(passes)}

    @mr_write
    def decide(self, iid, token, decisions):
        item = self.api.discussion_snapshot(iid)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            passes = plan.get("passes")
            if plan.get("finished") or not passes:
                raise ValueError("expected an unfinished reviewer assignment")
            published = self.findings.published_discussions(iid, item["version"])
            mr_candidates.decide(passes, decisions, discussion_evidence(item), published)
            history.sample(self, iid, plan)
            self.state.save_plan(iid, token, plan)
        return {"pending_candidates": mr_candidates.pending(passes)}

    @mr_write
    def show(self, iid, token=None):
        item = (self.api.review_snapshot(iid) if token is None
                else self.api.discussion_snapshot(iid))
        if token is not None:
            item["review_plan"], _ = self.observe_claimed_threads(item, token)
        else:
            self.observe(item)
        self.describe(item)
        with self.db:
            return self.context(item, token)

    def context(self, item, token=None):
        iid = item["iid"]
        if token is not None:
            self.check_scope(item["review_plan"].get("passes", {}).get("scope"))
            item.update(mr_plan.next_step(item["review_plan"]))
            if (
                item["review_plan"]["action"] == "incremental_review"
                and mr_plan.can_review_incrementally(item["checkpoint"], item)
            ):
                summarize_checkpoint(item)
            snapshots = discussion_evidence(item)
            for thread in item["discussions"]:
                if thread["id"] in snapshots:
                    thread["discussion_at"] = snapshots[thread["id"]]
            item["recheck_threads"] = self.threads.threads_to_recheck(item, item["review_plan"])
            if passes := item["review_plan"].get("passes"):
                if not item["review_plan"].get("finished") and mr_candidates.refresh_duplicates(
                    passes, snapshots
                ):
                    journal.save(self.db, self.scope, iid, item["review_plan"])
                    self.state.save_plan(iid, token, item["review_plan"])
                item["pending_candidates"] = mr_candidates.pending(passes)
        record = item.get("review_plan", {})
        if not record or record["action"] == "follow_up":
            record = item.get("checkpoint") or {}
        if record and record["version"] == item["version"]:
            item.update(mr_passes.coverage_summary(record.get("passes")))
        return item

    def observe_claimed_threads(self, item, token):
        # The per-MR lock spans both transactions. Keep the new discussion
        # receipts even if the requested operation rejects this snapshot.
        with self.db:
            plan = self.renew(item, token)
            return plan, self.threads.thread_status(item) if "discussions" in item else None

    @mr_write
    def complete(self, iid, version_id, token=None, threads_at=None, *, keep_open=()):
        item = self.api.discussion_snapshot(iid)
        self.require_ready(item, version_id)
        if not token or threads_at is None:
            raise ValueError(
                "completion requires the current review claim token and inspected threads"
            )
        plan, threads = self.observe_claimed_threads(item, token)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            since = plan["reviewed_from"]
            if item["pending_publications"]:
                raise ValueError("unconfirmed finding publications; inspect them with show")
            recheck = self.threads.threads_to_recheck(item, plan)
            if recheck:
                raise ValueError("agent threads changed or lack a current verdict; recheck: "
                                 + ", ".join(recheck))
            if threads_at != item["threads_at"]:
                raise ValueError("agent threads changed; inspect them with show and retry")
            pending = set(item["pending_resolutions"])
            kept = set(keep_open)
            if kept - pending:
                raise ValueError("--keep-open requires a pending fixed or withdrawn thread")
            if pending - kept:
                raise ValueError("resolve fixed threads and withdrawn findings, "
                                 "or explicitly keep them open: "
                                 + ", ".join(sorted(pending - kept)))
            # Acknowledgement expires with this discussion snapshot, including on a new push.
            for tid in pending:
                threads[tid] = "kept:" + threads[tid]
            key = (self.scope, iid, digest(item["version"]))
            self.db.execute(
                """INSERT INTO followups(scope, iid, revision, threads) VALUES (?, ?, ?, ?)
                   ON CONFLICT(scope, iid, revision) DO UPDATE SET threads=excluded.threads""",
                (*key, json.dumps(threads)),
            )
            mr_passes.require_results(plan)
            passes = plan.get("passes")
            mr_candidates.refresh_duplicates(passes, discussion_evidence(item))
            if passes and (pending := mr_candidates.pending(passes)):
                raise ValueError("pending candidate decisions: " + ", ".join(pending))
            if plan["action"] == "follow_up":
                passes = self.state.checkpoint(iid)["passes"]
            elif not plan.get("finished"):
                history.sample(self, iid, plan, complete=True)
            if plan["action"] != "follow_up" and item["completion_note_id"]:
                # A repeat replaces the coverage even at the same revision. Keep
                # publication pending until the visible summary matches this pass.
                self.db.execute(
                    "UPDATE followups SET note_id=NULL WHERE scope=? AND iid=? AND revision=?",
                    key,
                )
                item["completion_note_id"] = None
            if not self.state.save(item, "reviewed", since, passes):
                raise ValueError(f"{self.api.reference(iid)} already has a newer checkpoint")
            # The code review is durable even if the status-note request is interrupted.
            self.db.execute(
                "UPDATE claims SET plan=json_set(plan, '$.finished', 1) WHERE scope=? AND iid=?",
                (self.scope, iid),
            )
        note_id = item["completion_note_id"]
        if not note_id and not item["outstanding_agent_threads"]:
            note_id = self.publish_completion(item, token, since, passes)
        with self.db:
            self.db.execute("DELETE FROM review_access WHERE token=?", (token,))
            own = plan.get("passes")
            files = mr_passes.coverage_for(own)
            published = {d["discussion"] for d in (own or {}).get("decisions", {}).values()
                         if d["status"] == "published"}
            summary = dict(action=plan["action"], completed_at=int(time.time()),
                           completeness=mr_passes.completeness(passes),
                           published=len(published),
                           resolved=len(set(plan.get("resolved", []))))
            if files:
                summary.update(reviewed=files["reviewed"], total=files["total"])
            if item["missing_agent_threads"]:
                summary["retry_reason"] = missing_reason(item["missing_agent_threads"])
            self.state.finish_claim(iid, token, plan, threads_at, summary)
        tasks.cleanup(self, iid, token)
        return {
            "iid": iid,
            "reviewed": item["version"],
            "completeness": summary["completeness"],
            **mr_passes.coverage_summary(passes),
            "completion_note_id": note_id,
            "outstanding_agent_threads": item["outstanding_agent_threads"],
            "missing_agent_threads": item["missing_agent_threads"],
            **({"status": "INCOMPLETE", "reason": summary["retry_reason"]}
               if "retry_reason" in summary else {}),
        }

    def publish_completion(self, reviewed, token, since, passes):
        iid = reviewed["iid"]
        version = reviewed["version"]
        marker = completion_marker(version)
        body = self.messages.completion_note(version, since, passes=passes) + "\n\n" + marker
        # Reconcile the forge first, including after a write with a lost response.
        item = self.api.discussion_snapshot(iid)
        self.observe_claimed_threads(item, token)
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
                and d["notes"][0]["author"]["id"] == self.api.user_id
                and marker in d["notes"][0]["body"].splitlines()
            ),
            None,
        )
        if not existing:
            note = self.api.post_note(iid, body)
        elif existing["body"] == body:
            note = existing
        else:
            note = self.api.edit_note(iid, existing["id"], body)
        if (not note.get("id") or note.get("system")
                or note["author"]["id"] != self.api.user_id or note["body"] != body
                or (existing and note["id"] != existing["id"])):
            raise ValueError("could not confirm the completion note; refresh the MR")
        with self.db:
            self.db.execute(
                """UPDATE followups SET note_id=?
                   WHERE scope=? AND iid=? AND revision=?""",
                (note["id"], self.scope, iid, digest(version)),
            )
            return note["id"]

    @mr_write
    def publish_thread(self, iid, token, inspected, payload):
        item = self.api.pin_revision(iid)
        if not isinstance(payload, dict) or not item["version"]:
            raise ValueError("expected a finding and an available diff version")
        version = item["version"]
        refs = item["diff"]
        with self.db:
            plan = self.renew(item, token)
        if plan["action"] == "follow_up" or plan.get("finished"):
            raise ValueError("new findings require an active code review")
        mr_passes.require_results(plan)
        retry = set(payload) == {"retry"}
        if retry:
            marker = payload["retry"]
            if not isinstance(marker, str):
                raise ValueError("expected the pending publication marker")
            pinned = self.findings.retry(iid, version, marker)
        else:
            pinned = render_thread(
                self.api, self.messages, iid, refs["id"], payload, expected=refs,
                models=mr_passes.reviewer_models(plan["passes"]),
            )
        # Reconcile a lost response and check all discussions after locating the quote.
        item = self.api.discussion_snapshot(iid)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            if diff_identity(item["diff"]) != diff_identity(refs):
                raise ValueError("diff changed during placement, refresh the request")
            if not retry:
                marker = self.findings.prepare(iid, version, pinned)
                history.labels(self.db, plan["passes"]["sample"], marker, payload["finding"])
            receipt = self.findings.receipt(iid, marker)
            if receipt:
                return receipt
            if any(not retry or pending["marker"] != marker
                   for pending in item["pending_publications"]):
                raise ValueError("delivery is uncertain, reconcile the pending intent first")
            if item["discussion_at"] != inspected or self.threads.threads_to_recheck(item, plan):
                raise ValueError("refresh discussions and recheck outstanding threads")
        # Commit the intent before the request, without holding a database write lock.
        marked = {**pinned, "body": pinned["body"] + "\n\n" + marker}
        result = self.api.create_thread(iid, refs, marked)
        with self.db:
            self.findings.confirm(iid, marker, result, sent=marked)
            self.threads.observe_thread(item, result["id"], result["status"], result["notes"],
                                        outdated=result.get("outdated"))
            return self.findings.receipt(iid, marker)

    @mr_write
    def update_thread(self, iid, token, discussion_id, body=None, *, model=None, verdict=None,
                      seen_at=None):
        item = self.api.discussion_snapshot(iid)
        plan, _ = self.observe_claimed_threads(item, token)
        if body is not None:
            body = self.messages.format_reply(body, model=model)
        result = self.threads.update(item, discussion_id, body, verdict, seen_at)
        if "resolved" in result:
            with self.db:
                plan.setdefault("resolved", []).append(discussion_id)
                self.state.save_plan(iid, token, plan)
        return result

    @mr_write
    def discard_publication(self, iid, token, marker):
        item = self.api.discussion_snapshot(iid)
        self.observe_claimed_threads(item, token)
        with self.db:
            receipt = self.findings.receipt(iid, marker)
            if receipt:
                return receipt
            self.findings.discard(iid, marker)
            return {"discarded": True}
