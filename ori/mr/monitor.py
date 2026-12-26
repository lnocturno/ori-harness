"""Walk one project's queue and reserve at most one review for the caller."""

import subprocess

from ori.mr.inventory import age
from ori.mr.observations import assess
from ori.mr.review.session import Review, summarize_checkpoint
from ori.mr.state import mr_write


def queue_status(state, data):
    """Report current leases and progress without observing or reserving any threads."""
    rows = []
    errors = []
    for item in data["requests"]:
        if item["draft"]:
            continue
        if "error" in item:
            errors.append({k: item[k] for k in ("iid", "reference", "error")})
            continue
        assess(state, item, data["user_id"], review_existing=True)
        version = item["version"] or {}
        rows.append(dict(
            iid=item["iid"], reference=item["reference"], version=version.get("id"),
            target_branch=version.get("target_branch"), reason=item["reason"],
            action=item["action"], assignment=item["assignment"],
            claim_expires_at=item["claim_expires_at"],
        ))
    return dict(project=data["project"], account=data["user_id"], merge_requests=rows,
                errors=errors, **age(data))


class Monitor:
    def __init__(self, review: Review):
        self.review = review
        self.api = review.api
        self.state = review.state
        self.db = review.db
        self.scope = review.scope

    @mr_write
    def scan_item(self, iid, summary, review_existing, include_own, *, take=False, worker=None):
        item = self.api.pin_revision(iid) if summary else self.api.review_snapshot(iid)
        if item["state"] != "open" or item["draft"]:
            return None
        if summary:
            status = self.review.describe(item.copy(), review_existing, include_own=include_own)
            if status["reason"] == "reviewed" or (take and status["review_needed"]):
                item = self.api.review_snapshot(iid, pin=item)
                if item["state"] != "open" or item["draft"] or not item["version"]:
                    return None
            elif take:
                return None
        self.review.observe(item)
        if take:
            # Keep the MR lock from the snapshot through the claim. Recheck
            # the queue filters and thread observations inside acquire().
            result = self.review.acquire(item, context=True, worker=worker,
                                         review_existing=review_existing, include_own=include_own)
            return result if result["claimed"] else None
        return self.review.describe(item, review_existing, include_own=include_own)

    def inventory(self, read, errors, *, strict=False, requests=None):
        for mr in self.api.list_open() if requests is None else requests:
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
                        if self.state.save(item, "baseline"):
                            self.review.describe(item, review_existing, include_own=include_own)
        if summary:
            for item in items:
                item.pop("discussions", None)
                summarize_checkpoint(item)
        return {
            "project": self.api.project,
            "initial_scan": initial,
            "merge_requests": items,
            "errors": errors,
        }

    def take_next(self, *, review_existing=False, include_own=False, worker=None,
                  skip_iids=(), cache=None):
        """Claim at most one MR, leaving the rest available to other chats."""
        requests = None
        if cache:
            data = cache.load(everyone=True, worker=self.api)
            if data is None:
                return dict(project=self.api.project, claimed=False, reason="busy",
                            next_action="stop", errors=[])
            requests = data["requests"]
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

        def candidate(item):
            if item.get("error") or not item.get("version"):
                return True
            assess(self.state, item, self.api.user_id, review_existing=review_existing,
                   include_own=include_own)
            return item["review_needed"]

        # Cached facts only select candidates. scan_item pins and checks again under lock.
        if requests is not None:
            requests = filter(candidate, requests)
        result = next(self.inventory(take, errors, requests=requests), None)
        if result is None:
            result = dict(claimed=False, reason="no_work" if not errors else "incomplete_scan",
                          next_action="stop")
        return dict(result, project=self.api.project, errors=errors)
