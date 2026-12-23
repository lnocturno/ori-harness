"""Coordinate the review queue, pinned passes and publication."""

import json
import subprocess
import time
import uuid

import mr_candidates
import mr_passes
import mr_plan
from mr_contract import ReviewForge, ReviewMessages, older
from mr_findings import FindingJournal, render_thread
from mr_journal import ReviewJournal, digest, mr_write
from mr_threads import ThreadJournal, completion_marker, discussion_evidence

CLAIM_SECONDS = 2 * 60 * 60


def dispatch(plan, *, recording=False):
    """Only hand off the cause index when the second round is dispatchable."""
    step = mr_plan.next_step(plan, recording=recording)
    if step["ready_roles"] == ["series"]:
        step["series_brief"] = mr_passes.series_brief(plan["passes"])
    return step


def summarize_checkpoint(item):
    """Trim the completed review in this response only. Keep the active plan intact."""
    passes = (item.get("checkpoint") or {}).get("passes")
    if not passes:
        return
    for key in ("carried_candidates", "decisions", "duplicate_snapshots", "paths", "carried_paths"):
        passes.pop(key, None)
    for receipt in passes["results"].values():
        for key in ("coverage", "findings", "thread_verdicts"):
            receipt.pop(key, None)


class Monitor(ReviewJournal):
    def __init__(self, api: ReviewForge, db, messages: ReviewMessages, *, kernel_review=True):
        super().__init__(db, api.scope)
        self.kernel_review = kernel_review
        self.api = api
        self.messages = messages
        self.findings = FindingJournal(db, self.scope, api.user_id)
        self.threads = ThreadJournal(self, api, self.findings)

    def check_scope(self, scope):
        if scope == "kernel" and not self.kernel_review:
            raise ValueError("kernel review is disabled for this project, use standard scope")

    def describe(self, item, review_existing=False, *, include_own=True):
        """Classify a snapshot without replaying its observations into the journal."""
        iid = item["iid"]
        claim = self.current_claim(iid)
        return self.classify(item, claim, review_existing, include_own)

    def classify(self, item, claim, review_existing, include_own):
        iid = item["iid"]
        last = self.checkpoint(iid)
        version = item["version"]
        stop = self.db.execute(
            "SELECT plan FROM policy_stops WHERE scope=? AND iid=? AND revision=? AND blocked=1",
            (self.scope, iid, digest(version)),
        ).fetchone()
        if stop:
            item["policy_stop"] = json.loads(stop[0])
        item.update(mr_plan.classify(
            item, last, claim, bool(stop), review_existing=review_existing,
            include_own=include_own, user_id=self.api.user_id, now=time.time(),
        ))
        return item

    def observe(self, item):
        # Commit complete observations even if a later operation is rejected.
        if item["version"] is not None and "discussions" in item:
            with self.db:
                return self.threads.thread_status(item)

    @mr_write
    def scan_item(self, iid, summary, review_existing, include_own, *, take=False, worker=None):
        item = self.api.snapshot(iid, discussions=not summary)
        if item["state"] != "open" or item["draft"]:
            return None
        if summary:
            status = self.describe(item.copy(), review_existing, include_own=include_own)
            if status["reason"] == "reviewed" or (take and status["review_needed"]):
                item = self.api.with_discussions(item)
                if item["state"] != "open" or item["draft"] or not item["version"]:
                    return None
            elif take:
                return None
        self.observe(item)
        if take:
            # Keep the MR lock from the snapshot through the claim. Recheck
            # the queue filters and thread observations inside acquire().
            result = self.acquire(item, context=True, worker=worker,
                                  review_existing=review_existing, include_own=include_own)
            return result if result["claimed"] else None
        return self.describe(item, review_existing, include_own=include_own)

    def inventory(self, read, errors, *, strict=False):
        for mr in self.api.opened():
            if mr["draft"]:
                continue
            iid = mr["iid"]
            try:
                item = read(iid)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                if strict:
                    raise
                errors.append(dict(iid=iid, reference=self.api.reference(iid), error=str(exc)))
                continue
            if item is not None:
                yield item

    def status(self):
        """Observe the full queue without establishing a baseline or taking a lease."""
        def read(iid):
            return self.scan_item(iid, summary=False, review_existing=True, include_own=True)

        errors = []
        rows = []
        for item in self.inventory(read, errors):
            rows.append(dict(
                iid=item["iid"], reference=self.api.reference(item["iid"]),
                version=(item["version"] or {}).get("id"),
                target_branch=(item["version"] or {}).get("target_branch"),
                reason=item["reason"],
                action=item["action"], assignment=item["assignment"],
                claim_expires_at=item["claim_expires_at"],
            ))
        return dict(project=self.api.project, merge_requests=rows, errors=errors)

    def initialized(self):
        return self.db.execute(
            "SELECT 1 FROM initialized WHERE scope=?", (self.scope,)
        ).fetchone() is not None

    def scan(self, summary=False, review_existing=False, *, include_own=False):
        errors = []
        items = list(self.inventory(
            lambda iid: self.scan_item(iid, summary, review_existing, include_own),
            errors, strict=not self.initialized(),
        ))

        # Establish the starting point only after reading the entire inventory.
        with self.db:
            initial = (
                self.db.execute(
                    "INSERT OR IGNORE INTO initialized VALUES (?)", (self.scope,)
                ).rowcount
                == 1
            )
            if initial:
                for item in items:
                    if item["version"] and (
                        include_own or item["author"]["id"] != self.api.user_id
                    ):
                        if self.save(item, "baseline"):
                            self.describe(item, review_existing, include_own=include_own)
        if summary:
            for item in items:
                item.pop("discussions", None)
                item.pop("policy_stop", None)
                summarize_checkpoint(item)
        return {
            "project": self.api.project,
            "initial_scan": initial,
            "merge_requests": items,
            "errors": errors,
            "pending_policy_notices": self.pending_notices(),
        }

    def pending_notices(self):
        return [
            {"iid": iid, "revision": revision}
            for iid, revision in self.db.execute(
                "SELECT iid, revision FROM policy_stops "
                "WHERE scope=? AND notified=0 ORDER BY iid, revision",
                (self.scope,),
            )
        ]

    def take_next(self, *, review_existing=False, include_own=False, worker=None, skip_iids=()):
        """Claim at most one MR, leaving the rest available to other chats."""
        if not self.initialized():
            # Only the first poll needs a complete inventory before any claim.
            self.scan(summary=True, review_existing=review_existing, include_own=include_own)

        def take(iid):
            if iid in skip_iids:
                return None
            # Another chat can be waiting for the forge under this MR's file lock.
            return self.scan_item(iid, True, review_existing, include_own, take=True,
                                  worker=worker, skip_locked=True)

        errors = []
        notices = self.pending_notices()
        result = next(self.inventory(take, errors), None)
        if result is None:
            result = dict(claimed=False, reason="no_work" if not errors else "incomplete_scan",
                          next_action="stop")
        return dict(result, project=self.api.project, errors=errors, pending_policy_notices=notices)

    def require_ready(self, item, version_id):
        if (
            item["state"] != "open"
            or item["draft"]
            or not item["version"]
            or str(item["version"]["id"]) != str(version_id)
        ):
            ref = self.api.reference(item["iid"])
            raise ValueError(f"{ref} is not ready at version {version_id}, scan again")

    @mr_write
    def start(self, iid, version_id=None, *, again=False, worker=None):
        """Return one observed snapshot and acquire only a current, eligible MR."""
        item = self.api.snapshot(iid)
        if version_id is not None:
            self.require_ready(item, version_id)
        self.observe(item)
        version = item["version"]
        if item["draft"] or item["state"] != "open" or not version:
            result = dict(claimed=False, reason=self.describe(item)["reason"])
        else:
            result = self.acquire(item, again=again, context=True, worker=worker)
        if not result["claimed"]:
            return {**self.context(item), **result, "next_action": "stop"}
        return result

    @mr_write
    def claim(self, iid, version_id, again=False, *, repeat=False, token=None, worker=None):
        item = self.api.snapshot(iid)
        self.require_ready(item, version_id)
        self.observe(item)
        return self.acquire(item, again, repeat=repeat, token=token, worker=worker)

    def acquire(self, item, again=False, *, repeat=False, token=None, context=False,
                worker=None, review_existing=True, include_own=True):
        iid = item["iid"]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            claim = self.current_claim(iid)
            status = self.classify(item, claim, review_existing, include_own)
            last = status["checkpoint"]
            if last and older(item, last):
                raise ValueError(f"{self.api.reference(iid)} already has a newer checkpoint")
            saved = claim[1] if claim else {}
            if saved and older(item, saved):
                raise ValueError(f"{self.api.reference(iid)} already has a newer claim")
            stopped = status.get("policy_stop")
            manual_retry = again and status["reason"] == "cyber_policy"
            owner = {}
            if token is not None:
                owner = self.renew(item, token)
            elif status["claim_expires_at"] is not None and not manual_retry:
                return {"claimed": False, "reason": status["reason"]}

            if manual_retry:
                action = stopped["action"]
                if action == "incremental_review" and (
                    not last or last["version"]["head"] != stopped["reviewed_from"]
                ):
                    raise ValueError("the checkpoint for the stopped incremental review changed")
            elif stopped:
                return {"claimed": False, "reason": "cyber_policy"}
            elif repeat:
                if not mr_plan.can_review_incrementally(last, item):
                    raise ValueError(
                        f"{self.api.reference(iid)} needs an earlier completed review "
                        "on the same target and source branches and repositories"
                    )
                action = "incremental_review"
            elif again:
                action = "full_review"
            elif status["reason"] == "blocked_missing_threads":
                return {
                    "claimed": False,
                    "reason": "blocked_missing_threads",
                    "missing_agent_threads": item["missing_agent_threads"],
                }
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
            if manual_retry:
                plan["previously_blocked_roles"] = stopped["blocked_roles"]
                plan["passes"] = stopped["passes"]
                mr_candidates.refresh_duplicates(plan["passes"], discussion_evidence(item))
            else:
                mr_candidates.refresh_duplicates(saved.get("passes"), discussion_evidence(item))
                resume = not again and (status["reason"] == "unfinished" or token)
                if resume and saved.get("action") == action and "passes" in saved:
                    plan["passes"] = saved["passes"]
                elif carried := mr_candidates.carry(saved):
                    plan["carried_candidates"] = carried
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
        if manual_retry:
            result["previously_blocked_roles"] = stopped["blocked_roles"]
        if action == "incremental_review":
            result["previous_version"] = last["version"]
        return {**item, **result} if context else result

    def renew(self, item, token, *, allow_stopped=False):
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
        if plan.get("blocked_roles") and not allow_stopped:
            raise ValueError("review stopped by cyber_policy")
        if older(plan, item):
            plan["order"] = item["order"]
            self.save_plan(item["iid"], token, plan)
        return plan

    @mr_write
    def promote_full(self, iid, token):
        item = self.api.snapshot(iid, ci=False)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            if plan["action"] == "follow_up":
                raise ValueError("use an explicit full review to repeat a completed revision")
            if plan["action"] != "full_review":
                mr_candidates.refresh_duplicates(plan.get("passes"), discussion_evidence(item))
                if carried := mr_candidates.carry(plan):
                    plan["carried_candidates"] = carried
                plan.pop("passes", None)
            plan.update(action="full_review", reviewed_from=None)
            self.db.execute(
                "UPDATE claims SET plan=? WHERE scope=? AND iid=? AND token=?",
                (json.dumps(plan), self.scope, iid, token),
            )
        return {"action": plan["action"]}

    @mr_write
    def review_passes(
        self, iid, token, *, scope=None, role=None, agent=None, models=None,
        coverage=None, findings=None, thread_verdicts=None,
    ):
        self.check_scope(scope)
        item = self.api.snapshot(iid, discussions=scope is not None or role == "threads",
                                 ci=False)
        plan, threads = self.observe_claimed_threads(item, token, allow_stopped=True)
        with self.db:
            if plan.get("finished"):
                raise ValueError("review already completed")
            passes = plan.get("passes")
            if passes:
                self.check_scope(passes["scope"])
            if scope is not None and passes is None:
                last = self.checkpoint(iid)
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
                passes = dict(scope=scope, required=required, results={})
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
                if role in plan.get("blocked_roles", ()):
                    raise ValueError("this reviewer stopped without a result")
                first_result = role not in passes["results"]
                mr_passes.record(passes, role, agent, models=models, coverage=coverage,
                                 findings=findings, thread_verdicts=thread_verdicts)
                if role == "threads" and first_result:
                    for tid, verdict in (thread_verdicts or {}).items():
                        if "seen_at" in verdict:
                            self.threads.save_verdict(iid, tid, verdict["seen_at"], verdict)
                        else:
                            # A missing discussion has no inspected snapshot to bind.
                            self.db.execute("UPDATE thread_reviews SET verdict=NULL "
                                            "WHERE scope=? AND iid=? AND discussion=?",
                                            (self.scope, iid, tid))
            self.save_plan(iid, token, plan)
            extra = {}
            if role == "threads":
                # Re-read verdicts after binding them to the observed discussion IDs.
                self.threads.thread_status(item)
                extra["recheck_threads"] = self.threads.threads_to_recheck(item, plan)
        if role is None:
            extra.update({key: passes[key] for key in
                          ("scope", "required", "paths", "thread_ids", "carried_paths",
                           "carried_candidates") if key in passes})
        return {**extra, **dispatch(plan, recording=role is not None),
                "pending_candidates": mr_candidates.pending(passes),
                **mr_passes.coverage_summary(passes)}

    @mr_write
    def decide(self, iid, token, decisions):
        item = self.api.snapshot(iid, ci=False)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            passes = plan.get("passes")
            if plan.get("finished") or not passes:
                raise ValueError("expected an unfinished reviewer assignment")
            published = self.findings.published_discussions(iid, item["version"])
            mr_candidates.decide(passes, decisions, discussion_evidence(item), published)
            self.save_plan(iid, token, plan)
        return {"pending_candidates": mr_candidates.pending(passes)}

    @mr_write
    def block_policy(self, iid, token, roles):
        """Stop dispatch immediately while the owner collects results from existing siblings."""
        item = self.api.snapshot(iid, discussions=False)
        with self.db:
            plan = self.renew(item, token, allow_stopped=True)
            passes = plan.get("passes")
            if plan.get("finished") or not passes or not roles:
                raise ValueError("expected an unfinished reviewer assignment")
            roles = set(roles)
            pending = set(passes["required"]) - passes["results"].keys()
            if not roles <= pending:
                raise ValueError("blocked roles must be pending assignments")
            first_stop = not plan.get("blocked_roles")
            plan["blocked_roles"] = sorted(roles.union(plan.get("blocked_roles", ())))
            revision = digest(plan["version"])
            self.db.execute(
                """INSERT INTO policy_stops(scope, iid, revision, plan) VALUES (?, ?, ?, ?)
                   ON CONFLICT(scope, iid, revision) DO UPDATE SET plan=excluded.plan, blocked=1,
                       notified=CASE WHEN ? THEN 0 ELSE notified END""",
                (self.scope, iid, revision, json.dumps(plan), first_stop),
            )
            self.db.execute(
                "UPDATE claims SET plan=? WHERE scope=? AND iid=? AND token=?",
                (json.dumps(plan), self.scope, iid, token),
            )
        return {"reason": "cyber_policy", "iid": iid, "revision": revision}

    def take_policy_notice(self, iid, revision):
        with self.db:
            row = self.db.execute(
                """UPDATE policy_stops SET notified=1
                   WHERE scope=? AND iid=? AND revision=? AND notified=0 RETURNING plan""",
                (self.scope, iid, revision),
            ).fetchone()
        if not row:
            return {"notify": False}
        plan = json.loads(row[0])
        return {
            "notify": True,
            "reason": "cyber_policy",
            "iid": iid,
            "version": plan["version"],
            "blocked_roles": plan["blocked_roles"],
            "completed_roles": sorted(plan["passes"]["results"]),
        }

    @mr_write
    def show(self, iid, token=None):
        item = self.api.snapshot(iid, ci=token is None)
        if token is not None:
            item["review_plan"], _ = self.observe_claimed_threads(item, token, allow_stopped=True)
        else:
            self.observe(item)
        self.describe(item)
        with self.db:
            return self.context(item, token)

    def context(self, item, token=None):
        iid = item["iid"]
        if token is not None:
            self.check_scope(item["review_plan"].get("passes", {}).get("scope"))
            item.update(dispatch(item["review_plan"]))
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
                    self.save_plan(iid, token, item["review_plan"])
                item["pending_candidates"] = mr_candidates.pending(passes)
        record = item.get("review_plan", {})
        if not record or record["action"] == "follow_up":
            record = item.get("checkpoint") or {}
        if record and record["version"] == item["version"]:
            item.update(mr_passes.coverage_summary(record.get("passes")))
        return item

    def observe_claimed_threads(self, item, token, *, allow_stopped=False):
        # The per-MR lock spans both transactions. Keep the new discussion
        # receipts even if the requested operation rejects this snapshot.
        with self.db:
            plan = self.renew(item, token, allow_stopped=allow_stopped)
            return plan, self.threads.thread_status(item) if "discussions" in item else None

    @mr_write
    def complete(self, iid, version_id, token=None, threads_at=None, *, keep_open=()):
        item = self.api.snapshot(iid, ci=False)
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
                raise ValueError("--keep-open requires a pending fixed thread")
            if pending - kept:
                raise ValueError("resolve fixed threads or explicitly keep them open: "
                                 + ", ".join(sorted(pending - kept)))
            # Acknowledgement expires with this discussion snapshot, including on a new push.
            for tid in pending:
                threads[tid] = "kept:" + threads[tid]
            self.db.execute(
                "DELETE FROM reported_missing_threads WHERE scope=? AND iid=?", (self.scope, iid)
            )
            self.db.executemany(
                "INSERT INTO reported_missing_threads VALUES (?, ?, ?)",
                ((self.scope, iid, tid) for tid in item["missing_agent_threads"]),
            )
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
                passes = self.checkpoint(iid)["passes"]
            if plan["action"] != "follow_up" and item["completion_note_id"]:
                # A repeat replaces the coverage even at the same revision. Keep
                # publication pending until the visible summary matches this pass.
                self.db.execute(
                    "UPDATE followups SET note_id=NULL WHERE scope=? AND iid=? AND revision=?",
                    key,
                )
                item["completion_note_id"] = None
            if not self.save(item, "reviewed", since, passes):
                raise ValueError(f"{self.api.reference(iid)} already has a newer checkpoint")
            self.db.execute(
                """UPDATE policy_stops SET blocked=0, notified=1
                   WHERE scope=? AND iid=? AND revision=?""",
                key,
            )
            # The code review is durable even if the status-note request is interrupted.
            self.db.execute(
                "UPDATE claims SET plan=json_set(plan, '$.finished', 1) WHERE scope=? AND iid=?",
                (self.scope, iid),
            )
        note_id = item["completion_note_id"]
        if not note_id and not item["outstanding_agent_threads"]:
            note_id = self.publish_completion(item, token, since, passes)
        with self.db:
            self.db.execute(
                "DELETE FROM claims WHERE scope=? AND iid=? AND token=?", (self.scope, iid, token)
            )
        return {
            "iid": iid,
            "reviewed": item["version"],
            **mr_passes.coverage_summary(passes),
            "completion_note_id": note_id,
            "outstanding_agent_threads": item["outstanding_agent_threads"],
            "missing_agent_threads": item["missing_agent_threads"],
            "newly_missing_agent_threads": item["newly_missing_agent_threads"],
        }

    def publish_completion(self, reviewed, token, since, passes):
        iid = reviewed["iid"]
        version = reviewed["version"]
        marker = completion_marker(version)
        body = self.messages.completion_note(version, since, passes=passes) + "\n\n" + marker
        # Reconcile the forge first, including after a write with a lost response.
        item = self.api.snapshot(iid, ci=False)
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
        item = self.api.snapshot(iid, discussions=False)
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
        item = self.api.snapshot(iid, ci=False)
        plan, _ = self.observe_claimed_threads(item, token)
        with self.db:
            if item["diff"] != refs:
                raise ValueError("diff changed during placement, refresh the request")
            if not retry:
                marker = self.findings.prepare(iid, version, pinned)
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
        item = self.api.snapshot(iid, ci=False)
        self.observe_claimed_threads(item, token)
        if body is not None:
            body = self.messages.format_reply(body, model=model)
        return self.threads.update(item, discussion_id, body, verdict, seen_at)

    @mr_write
    def discard_publication(self, iid, token, marker):
        item = self.api.snapshot(iid, ci=False)
        self.observe_claimed_threads(item, token)
        with self.db:
            receipt = self.findings.receipt(iid, marker)
            if receipt:
                return receipt
            self.findings.discard(iid, marker)
            return {"discarded": True}
