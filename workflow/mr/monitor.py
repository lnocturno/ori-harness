"""Walk one project's queue and reserve at most one review for the caller."""

import subprocess

from mr.review.session import Review, summarize_checkpoint
from mr.state import mr_write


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

    def inventory(self, read, errors, *, strict=False):
        for mr in self.api.list_open():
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
        result = next(self.inventory(take, errors), None)
        if result is None:
            result = dict(claimed=False, reason="no_work" if not errors else "incomplete_scan",
                          next_action="stop")
        return dict(result, project=self.api.project, errors=errors)
