"""Run one claimed review, from acquisition to checkpoint."""

import json
import time
import uuid

import ori.mr.review.candidates as mr_candidates
import ori.mr.review.evidence as evidence
import ori.mr.review.history as history
import ori.mr.review.journal as journal
import ori.mr.review.notes as notes
import ori.mr.review.passes as mr_passes
import ori.mr.review.plan as mr_plan
import ori.mr.review.planner as planner
import ori.mr.review.publication as publication
import ori.mr.review.revision as revision
import ori.mr.review.tasks as tasks
import ori.mr.review.triage as triage
from ori.agents.codex import runs
from ori.investigation import runner
from ori.mr.model import ReviewForge, ReviewMessages, older
from ori.mr.review.findings import FindingJournal
from ori.mr.state import ReviewJournal, digest, mr_write
from ori.mr.threads import ThreadJournal, discussion_evidence, missing_reason, save_verdict

CLAIM_SECONDS = 2 * 60 * 60


class StaleReview(ValueError):
    """The requested revision is no longer reviewable."""


def carry_review(db, previous, version):
    """Replace coverage while keeping evidence and this revision's public status."""
    saved = {}
    if previous.get("version") == version and not previous.get("finished"):
        passes = previous.get("passes", {})
        if passes.get("ready", {}).get("marker") or passes.get("awaiting_receipt"):
            raise ValueError("reconcile the attempted publication before replacing the review")
        if passes.get("partial") or previous.get("partial"):
            saved["partial"] = True
    if carried := mr_candidates.carry(db, previous):
        saved["carried_candidates"] = carried
    return saved


def repin(passes):
    """Retain coverage but issue fresh grants at the new physical commit."""
    for name in ("file_batch", "thread_batch", "triage_batch"):
        passes[name] = passes.get(name, 1) + 1
    passes.get("thread_brief", {}).pop("intent", None)
    # Placement and publication approval belong to the old forge coordinates.
    ready = passes.pop("ready", {})
    if ready.get("marker"):
        passes["awaiting_receipt"] = {k: ready[k] for k in ("marker", "candidate", "reason")}


def summarize_checkpoint(item):
    """Trim the completed review in this response only. Keep the active plan intact."""
    passes = (item.get("checkpoint") or {}).get("passes")
    if not passes:
        return
    for key in ("carried_candidates", "decisions", "duplicate_snapshots", "paths",
                "verifications", "assignments", "assessments", "assessors", "triage_batch",
                "triage_profile", "brief", "thread_brief", "previous_version"):
        passes.pop(key, None)
    for receipt in passes["results"].values():
        for key in ("coverage", "findings", "ids", "thread_verdicts"):
            receipt.pop(key, None)


class Claims:
    """Release a local reservation even when the forge is unavailable."""

    def __init__(self, db, scope):
        self.state = ReviewJournal(db, scope)
        self.db = db
        self.scope = scope

    def collect(self, iid, plan, **options):
        previous = mr_passes.thread_verdicts(plan.get("passes", {}))
        if journal.collect(self, iid, plan, **options):
            for tid, verdict in mr_passes.thread_verdicts(plan["passes"]).items():
                if previous.get(tid) == verdict:
                    continue
                if tid in plan.get("rechecked", {}) or tid in plan["passes"].get("rechecked", {}):
                    continue
                seen = plan["passes"]["thread_seen"][tid]
                # Disagreement cancels any earlier verdict on this exact snapshot.
                save_verdict(self.state, iid, tid, seen, verdict if "seen_at" in verdict else None,
                             plan["version"]["head"])
            history.sample(self, iid, plan)

    def collect_claim(self, iid, *, owner=None, retire=False):
        """Called inside the per-MR writer lock and the caller's transaction."""
        row = self.db.execute(
            "SELECT token,plan FROM claims WHERE scope=? AND iid=?", (self.scope, iid)
        ).fetchone()
        if not row or not row[0] or (owner is not None and row[0] != owner):
            return None
        token, raw = row
        plan = json.loads(raw)
        if retire and plan.get("assessor"):
            triage.collect(self, iid, token, plan)
            self.state.save_plan(iid, token, plan)
        if plan.get("issued") and not plan.get("finished"):
            self.collect(iid, plan, stop=plan["issued"] if retire else ())
            self.state.save_plan(iid, token, plan)
        return plan

    @mr_write
    def release(self, iid, token, *, ended_roles=()):
        """Drain the assigned outputs even when the forge is unavailable."""
        if not token:
            return {"released": False}
        with self.db:
            plan = self.collect_claim(iid, owner=token, retire=True)
            if plan is None:
                return {"released": False}
            if ended_roles and not plan.get("finished"):
                for role in plan.get("issued", ()):
                    if role in ended_roles and role not in plan["passes"]["results"]:
                        mr_plan.interrupt(plan, role)
                        evidence.observe(plan, role)
                if plan.get("passes"):
                    history.sample(self, iid, plan)
                self.state.save_plan(iid, token, plan)
            self.db.execute(
                "UPDATE claims SET token=NULL, expires=0 WHERE scope=? AND iid=? AND token=?",
                (self.scope, iid, token),
            )
        if errors := plan.get("checkpoint_errors"):
            result = dict(released=True, checkpoint_errors=errors)
            try:
                tasks.retain_errors(self, iid, token, plan)
            except (OSError, ValueError) as exc:
                result["cleanup_warning"] = str(exc)
            return result
        return {"released": True, **tasks.cleanup(self, iid, token)}


class Review(Claims):
    def __init__(self, api: ReviewForge, db, messages: ReviewMessages, *, kernel_review=True,
                 profile=None):
        super().__init__(db, api.scope)
        self.profile = profile
        self.kernel_review = kernel_review
        self.api = api
        self.messages = messages
        self.findings = FindingJournal(db, self.scope, api.user_id)
        self.threads = ThreadJournal(self.state, api, self.findings)

    @mr_write
    def journal(self, iid):
        with self.db:
            plan = self.collect_claim(iid)
            result = dict(entries=journal.entries(self.db, self.scope, iid))
            if plan and plan.get("checkpoint_errors"):
                result["checkpoint_errors"] = plan["checkpoint_errors"]
            return result

    def check_scope(self, scope):
        if scope == "kernel" and not self.kernel_review:
            raise ValueError("kernel review is disabled for this project, use standard scope")

    def describe(self, item, review_existing=False, *, include_own=True):
        """Classify a snapshot without replaying its observations into the journal."""
        iid = item["iid"]
        if "discussions" not in item:
            revision.identify(item, self.api.repo, self.state.progress(iid))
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
            revision.identify(item, self.api.repo, self.state.progress(item["iid"]))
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
    def retry(self, iid):
        """Queue a fresh budget without taking a worker lease or changing the forge."""
        item = self.api.discussion_snapshot(iid)
        self.observe(item)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            claim = self.state.current_claim(iid)
            if claim and (claim[0] > time.time() or not claim[1].get("finished")):
                raise ValueError("review already active or pending")
            last = self.state.checkpoint(iid)
            if not last or last.get("kind") != "reviewed" or not last.get("passes"):
                raise ValueError("retry requires a previous review")
            if not item["version"] or older(item, last):
                raise ValueError("the current revision is not available")
            self.require_ready(item, item["version"]["id"])
            budget = mr_plan.budget_for(last, claim)
            reset = mr_plan.reset_budget(budget, time.time())
            same = revision.same_patch(last, item)
            incremental = mr_plan.can_review_incrementally(last, item)
            since = last["version"]["head"] if incremental else None
            if same:
                since = last["reviewed_from"]
            plan = dict(action="incremental_review" if since else "full_review",
                        version=item["version"], plan_id=uuid.uuid4().hex,
                        request_url=item["web_url"].rstrip("/"), worker=None,
                        started_at=int(time.time()), reviewed_from=since, budget=reset)
            if "reviewed_as" in item:
                plan["reviewed_as"] = item["reviewed_as"]
            if "order" in item:
                plan["order"] = item["order"]
            if "brief" in last["passes"]:
                plan["brief"] = last["passes"].pop("brief")
                if last["version"] != item["version"]:
                    plan["brief"].pop("intent", None)
            if same:
                passes = mr_passes.with_closures(last["passes"], item)
                self.check_scope(passes["scope"])
                if last["version"] != item["version"]:
                    repin(passes)
                mr_passes.retry_files(passes)
                plan["passes"] = passes
                self.threads.refresh_assignments(item, plan, retry=True)
            step = mr_plan.next_step(plan)
            if same and not step["pending_roles"]:
                if not budget.get("files") and not budget.get("threads"):
                    raise ValueError("no partial checks or interruptions on this revision")
                self.db.execute(
                    "UPDATE checkpoints SET version=json_set(version,'$.budget',json(?)) "
                    "WHERE scope=? AND iid=?", (json.dumps(reset), self.scope, iid),
                )
                return dict(iid=iid, version=item["version"], queued=False, roles=[], reset=True)
            self.db.execute(
                "INSERT OR REPLACE INTO claims(scope,iid,token,expires,plan) VALUES(?,?,NULL,0,?)",
                (self.scope, iid, json.dumps(plan)),
            )
        return dict(iid=iid, version=item["version"], queued=True, reset=True,
                    next_action=step["next_action"], roles=step["pending_roles"])

    @mr_write
    def start(self, iid, version_id=None, *, again=False, worker=None, scheduled=False,
              include_own=True, review_existing=True, reserved_plan=None):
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
                                  scheduled=scheduled, include_own=include_own,
                                  review_existing=review_existing, reserved_plan=reserved_plan)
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
                worker=None, scheduled=False, review_existing=True, include_own=True,
                reserved_plan=None):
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

            # A manual replacement can keep the same revision and have no
            # reviewer settings yet. Only the reserved plan may use this worker.
            unfinished = saved.get("plan_id") if status["reason"] == "unfinished" else None
            if scheduled and worker and reserved_plan != unfinished:
                return {"claimed": False, "reason": "review plan changed"}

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
                previous = last["version"]
                if unfinished:
                    previous = saved.get("passes", {}).get("previous_version", previous)
                since = previous["head"]
            elif action == "follow_up":
                since = last["reviewed_from"]
            now = int(time.time())
            plan = dict(
                action=action,
                budget=mr_plan.budget_for(last, claim),
                plan_id=unfinished if unfinished and not again else uuid.uuid4().hex,
                request_url=item["web_url"].rstrip("/"),
                reviewed_from=since,
                version=item["version"],
                worker=worker or owner.get("worker"),
                scheduled=scheduled or owner.get("scheduled", False),
                started_at=owner.get("started_at", now),
            )
            if "order" in item:
                plan["order"] = item["order"]
            if "reviewed_as" in item:
                plan["reviewed_as"] = item["reviewed_as"]
            saved = self.collect_claim(iid, retire=True) or saved
            if token:
                tasks.retain_errors(self, iid, token, saved)
            if not saved.get("finished"):
                warnings = list(saved.get("recovery_warnings", ()))
                for role, errors in saved.get("checkpoint_errors", {}).items():
                    path = (saved["triage_checkpoint"] if role == "triage"
                            else saved["issued"][role]["assignment"])
                    warnings.append(dict(role=role, assignment=path, errors=errors))
                if warnings:
                    plan["recovery_warnings"] = warnings
            mr_candidates.refresh_duplicates(saved.get("passes"), discussion_evidence(item))
            resume = not again and (status["reason"] == "unfinished" or token)
            continuing = resume and saved.get("action") == action
            publication.recover(self, item, saved,
                                replacing=not continuing or saved["version"] != plan["version"])
            if not again and saved and not saved.get("finished"):
                if "brief" in saved:
                    plan["brief"] = saved["brief"]
                    if saved["version"] != plan["version"]:
                        plan["brief"].pop("intent", None)
                if resume and "profile" in saved:
                    if scheduled and self.profile and saved["profile"] != self.profile:
                        return {"claimed": False, "reason": "review profile changed"}
                    plan["profile"] = saved["profile"]
            if self.profile:
                plan.setdefault("profile", self.profile)
            if continuing and "rechecked" in saved:
                plan["rechecked"] = saved["rechecked"]
            if continuing and "passes" in saved:
                plan["passes"] = saved["passes"]
                if saved["version"] != plan["version"]:
                    repin(plan["passes"])
                self.threads.refresh_assignments(item, plan)
                history.sample(self, iid, plan)
            else:
                plan.update(carry_review(self.db, saved, item["version"]))
            if action == "follow_up" and "passes" not in plan:
                if checks := self.threads.follow_up(item, plan["budget"], last["passes"]):
                    plan["passes"] = dict(checks, planned_at=now)
                    self.threads.pin_assignments(item, plan["passes"])
                    history.sample(self, iid, plan)
            if plan.get("passes"):
                planner.assign_threads(self, plan)
            # A restored plan may predate the current project configuration.
            self.check_scope(plan.get("passes", {}).get("scope"))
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
            result["previous_version"] = previous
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
        if "reviewed_as" in plan:
            item["reviewed_as"] = plan["reviewed_as"]
        if older(plan, item):
            plan["order"] = item["order"]
        # The request lock spans both transactions. Publish the new deadline
        # only after it is durable, even if a later operation is rejected.
        self.db.commit()
        if plan.get("assessor"):
            triage.renew(plan["assessor"], now + CLAIM_SECONDS)
        self.collect(item["iid"], plan, expires=now + CLAIM_SECONDS)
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
                if plan.get("assessor"):
                    triage.collect(self, iid, token, plan)
                mr_candidates.refresh_duplicates(plan.get("passes"), discussion_evidence(item))
                self.collect(iid, plan, stop=plan.get("issued", ()))
                tasks.retain_errors(self, iid, token, plan)
                plan.update(carry_review(self.db, plan, item["version"]))
                plan.pop("passes", None)
                plan.pop("issued", None)
                plan.pop("receipts", None)
                plan.pop("checkpoint_errors", None)
                plan.pop("stopped", None)
                plan.pop("file_interrupted", None)
                plan.pop("threads_counted", None)
            plan.update(action="full_review", reviewed_from=None)
            self.db.execute(
                "UPDATE claims SET plan=? WHERE scope=? AND iid=? AND token=?",
                (json.dumps(plan), self.scope, iid, token),
            )
        return {"action": plan["action"]}

    @mr_write
    def interrupt(self, iid, token, attempt):
        with self.db:
            plan = self.renew(self.api.pin_revision(iid), token)
            if plan.get("assessor", {}).get("attempt") == attempt:
                triage.collect(self, iid, token, plan)
            else:
                role = planner.issued(plan, attempt)["slot"]
                self.collect(iid, plan, stop=(role,))
                mr_plan.interrupt(plan, role)
                evidence.observe(plan, role)
                history.sample(self, iid, plan)
            self.state.save_plan(iid, token, plan)
        return mr_plan.next_step(plan)

    @mr_write
    def review_passes(
        self, iid, token, *, scope=None, extras=(), attempt=None, agent=None,
        models=None, coverage=None, ids=None, usage=None,
    ):
        self.check_scope(scope)
        if (scope is None) == (attempt is None):
            raise ValueError("specify a review scope or an issued attempt")
        slot = None
        if attempt is not None:
            current = self.state.current_claim(iid)
            task = planner.issued(current[1] if current else {}, attempt)
            slot = task["slot"]
            if task["executor"] != "native" and not (usage or {}).get("session"):
                raise ValueError("run this CLI reviewer with tasks --run")
        threads_pass = slot and task["role"] == "threads"
        item = (self.api.discussion_snapshot(iid) if scope is not None or threads_pass
                else self.api.pin_revision(iid))
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            if plan.get("finished"):
                raise ValueError("review already completed")
            passes = plan.get("passes")
            if passes:
                self.check_scope(passes["scope"])
            if scope is not None and passes is None:
                passes = plan["passes"] = planner.create(self, iid, item, plan, scope, extras)
            elif extras:
                raise ValueError("select extra reviewers only when planning a new review")
            elif passes is None or (scope is not None and scope != passes["scope"]):
                raise ValueError("select the review scope once with plan-passes")
            if slot is not None:
                first_result = slot not in passes["results"]
                if slot in plan.get("stopped", ()):
                    raise ValueError("this reviewer stopped, acquire a new claim to retry")
                if task["executor"] == "native" and plan.get("coordinator"):
                    agent = runs.dispatched_child(plan["coordinator"], agent.strip(),
                                                  task["dispatch"]["task_name"])
                findings = journal.report_findings(plan, slot, ids)
                thread_verdicts = None
                if threads_pass:
                    thread_verdicts = mr_plan.thread_reports(passes).get(slot, {})
                mr_passes.record(passes, slot, agent, models=models, coverage=coverage,
                                 findings=findings, thread_verdicts=thread_verdicts)
                if first_result:
                    self.accept(plan, slot, usage, coverage)
                evidence.observe(plan, slot, models)
            history.sample(self, iid, plan)
            self.state.save_plan(iid, token, plan)
            extra = {}
            if threads_pass:
                # Re-read verdicts after binding them to the observed discussion IDs.
                self.threads.thread_status(item)
                extra["recheck_threads"] = self.threads.threads_to_recheck(item, plan)
        if slot is None:
            extra.update({key: passes[key] for key in
                          ("scope", "required", "assignments", "paths", "thread_ids",
                           "carried_candidates") if key in passes})
        if slot is None and passes.get("required"):
            extra["assigned_paths"] = passes.get("assigned_paths") or tasks.paths_for(passes, {})
        return {**extra, **mr_plan.next_step(plan),
                "pending_candidates": mr_candidates.pending(passes),
                **mr_passes.coverage_summary(passes)}

    def accept(self, plan, slot, usage, coverage):
        passes = plan["passes"]
        result = passes["results"][slot]
        task = plan["issued"][slot]
        journal.seal(plan, slot)
        prior = passes.get("in_progress", {}).pop(slot, {})
        result["ids"] = prior.get("ids", [])
        usage = dict(usage or {}, agent=result["agent"], models=result.get("models", []))
        indices = sorted(set(plan.get("receipts", {}).get(slot, {}).values()))
        response = dict(result, ids=[result["ids"][i] for i in indices],
                        findings=[result["findings"][i] for i in indices])
        # Credit only work performed in this attempt, even on a partial retry.
        if coverage is not None:
            response["coverage"] = coverage
        else:
            votes = result["thread_verdicts"]
            response["thread_verdicts"] = {tid: votes[tid] for tid in task["threads"]}
        runner.finish(self.db, task["attempt"], time.time(), report=result,
                      response=response, usage=usage)
        passes.setdefault("recorded_at", {})[slot] = int(time.time())
        if passes.get("partial"):
            passes["note_due"] = bool(mr_plan.next_step(plan)["pending_roles"])

    @mr_write
    def decide(self, iid, token, decisions):
        item = self.api.discussion_snapshot(iid)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            passes = plan.get("passes")
            if plan.get("finished") or not passes:
                raise ValueError("expected an unfinished reviewer assignment")
            ready = passes.get("ready") or passes.get("awaiting_receipt")
            if ready and isinstance(decisions, dict) and ready["candidate"] in decisions:
                if ready.get("marker"):
                    raise ValueError("reconcile the attempted publication first")
                del passes["ready"]
            mr_candidates.decide(passes, decisions, discussion_evidence(item))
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
            with self.db:
                self.collect_claim(iid)
            self.observe(item)
        self.describe(item)
        with self.db:
            return self.context(item, token)

    def context(self, item, token=None):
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
            item["publication_due"] = bool(notes.obsolete(self, item))
            if passes := item["review_plan"].get("passes"):
                item["pending_candidates"] = mr_candidates.pending(passes)
                # A stopped batch may already have decisions that can be acted on.
                current = mr_passes.thread_verdicts(passes)
                for tid in passes.get("rechecked", {}):
                    current[tid] = dict(seen_at=passes["thread_seen"][tid])
                current.update(item["review_plan"].get("rechecked", {}))
                item["reviewed_threads"] = {
                    d["id"]: d["verdict"]["status"] for d in item["discussions"]
                    if d["agent_created"] and d["status"] == "open" and d.get("verdict")
                    and current.get(d["id"], {}).get("seen_at") == d["seen_at"]
                }
                item["publication_due"] |= bool(passes.get("ready") or passes.get("note_due"))
        record = item.get("review_plan", {})
        if not record or record["action"] == "follow_up":
            record = item.get("checkpoint") or {}
        if record and revision.same_patch(record, item):
            item.update(mr_passes.coverage_summary(record.get("passes")))
        return item

    def observe_claimed_threads(self, item, token):
        # The per-MR lock spans both transactions. Keep the new discussion
        # receipts even if the requested operation rejects this snapshot.
        with self.db:
            plan = self.renew(item, token)
            if "discussions" not in item:
                return plan, None
            if not plan.get("finished") and mr_candidates.refresh_duplicates(
                plan.get("passes"), discussion_evidence(item)
            ):
                history.sample(self, item["iid"], plan)
                self.state.save_plan(item["iid"], token, plan)
            threads = self.threads.thread_status(item)
            if publication.recover(self, item, plan):
                self.state.save_plan(item["iid"], token, plan)
            return plan, threads

    @mr_write
    def complete(self, iid, version_id, token=None, threads_at=None, *, keep_open=(),
                 notify_unverified=False):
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
            # Readback includes the acknowledgement we are about to commit.
            item["threads_at"] = digest(threads)
            key = (self.scope, iid, digest(revision.reviewed_as(item)))
            self.db.execute(
                """INSERT INTO followups(scope, iid, revision, threads) VALUES (?, ?, ?, ?)
                   ON CONFLICT(scope, iid, revision)
                   DO UPDATE SET threads=excluded.threads, note_id=NULL""",
                (*key, json.dumps(threads)),
            )
            mr_passes.require_results(plan)
            passes = plan.get("passes")
            if plan.get("assessor"):
                raise ValueError("finish the active triage assignment")
            if passes and (pending := mr_candidates.pending(passes)):
                raise ValueError("pending candidate decisions: " + ", ".join(pending))
            if passes and not plan.get("finished"):
                history.sample(self, iid, plan, complete=True)
            if plan["action"] == "follow_up":
                checkpoint = self.state.checkpoint(iid)
                previous = checkpoint["passes"]
                if checkpoint["version"] != plan["version"]:
                    repin(previous)
                    previous.get("brief", {}).pop("intent", None)
                if passes and passes.get("issued_at") and "brief" in plan:
                    previous["thread_brief"] = plan["brief"]
                passes = mr_passes.follow_up(previous, passes)
            elif "brief" in plan:
                passes["brief"] = plan["brief"]
            passes = mr_passes.with_rechecks(passes, plan.get("rechecked", {}))
            passes = mr_passes.with_closures(passes, item)
            if not self.state.save(item, "reviewed", since, passes, budget=plan["budget"]):
                raise ValueError(f"{self.api.reference(iid)} already has a newer checkpoint")
            # A lost status reply can leave this finished claim to expire.
            tasks.retain_errors(self, iid, token, plan)
            # The code review is durable even if the status-note request is interrupted.
            self.db.execute(
                "UPDATE claims SET plan=json_set(plan, '$.finished', 1) WHERE scope=? AND iid=?",
                (self.scope, iid),
            )
        note_id = None
        notices = {}
        if notify_unverified:
            gaps = mr_passes.unverified_threads(passes)
            targets = mr_plan.terminal_threads(item, plan["budget"], gaps)
            if targets:
                text = self.messages.verification_notice(model=runs.reviewer_model())
                notices = publication.notify_unverified(self, item, token, targets, text)
        if not item["missing_agent_threads"]:
            note_id = publication.publish_status(self, item, token, passes, since)
        with self.db:
            own = plan.get("passes")
            files = mr_passes.coverage_for(own)
            published = {d["discussion"] for d in (own or {}).get("decisions", {}).values()
                         if d["status"] == "published"}
            summary = dict(action=plan["action"], completed_at=int(time.time()),
                           completeness=mr_passes.completeness(passes),
                           published=len(published),
                           resolved=len(set(plan.get("resolved", []))))
            if not item["missing_agent_threads"]:
                summary["outcome"] = mr_plan.outcome(
                    partial=summary["completeness"] == "partial",
                    opened=bool(item["outstanding_agent_threads"]),
                )
            if files:
                summary.update(reviewed=files["reviewed"], total=files["total"])
            if item["missing_agent_threads"]:
                summary["retry_reason"] = missing_reason(item["missing_agent_threads"])
            self.state.finish_claim(iid, token, plan, item["threads_at"], summary)
        return {
            **tasks.cleanup(self, iid, token),
            "iid": iid,
            "reviewed": item["version"],
            "completeness": summary["completeness"],
            "outcome": summary.get("outcome"),
            **mr_passes.coverage_summary(passes),
            "completion_note_id": note_id,
            "verification_notices": notices,
            "outstanding_agent_threads": item["outstanding_agent_threads"],
            "missing_agent_threads": item["missing_agent_threads"],
            **({"status": "INCOMPLETE", "reason": summary["retry_reason"]}
               if "retry_reason" in summary else {}),
        }

    @mr_write
    def update_thread(self, iid, token, discussion_id, body=None, *, model=None, verdict=None,
                      seen_at=None):
        item = self.api.discussion_snapshot(iid)
        plan, _ = self.observe_claimed_threads(item, token)
        if body is not None:
            body = self.messages.format_reply(body, model=model)
        result = self.threads.update(item, discussion_id, body, verdict, seen_at)
        with self.db:
            if "resolved" in result:
                plan.setdefault("resolved", []).append(discussion_id)
            elif "verdict" in result:
                plan.setdefault("rechecked", {})[discussion_id] = dict(
                    status=result["verdict"]["status"], seen_at=seen_at,
                )
            else:
                return result
            self.state.save_plan(iid, token, plan)
        return result
