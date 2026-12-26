"""Read the same review range and check inventory consistency on both platforms."""

import subprocess

from ori.mr.model import CI, MergeCI, Snapshot, revision


def describe_request(data, branch_tip, diff_refs, merge_base):
    """Apply the same revision checks to live reads and independent inventory jobs."""
    item = {key: data[key] for key in (
        "iid", "draft", "state", "title", "description", "author", "web_url",
    )}
    for key in ("labels", "milestone"):
        if data.get(key):
            item[key] = data[key]
    item.update(version=None, ci=None)
    if not data["source_repository"] or not data["head"]:
        return item
    if data["state"] == "open":
        item["target_tip"] = branch_tip(data["target_branch"])
        if not item["target_tip"]:
            raise ValueError("target branch has no commit")
    refs, order = diff_refs()
    if not refs or not refs["base"] or refs["head"] != data["head"]:
        return item
    # A closed request can outlive its branch. Preserve its historical endpoints.
    tip = item.get("target_tip")
    if tip and tip != refs.get("start") and merge_base(tip, data["head"]) != refs["base"]:
        return item
    version = revision(data, refs["base"])
    item.update(version=version, diff={"id": version["id"], **refs})
    if order is not None:
        item["order"] = order
    return item


def attach_ci(item, report, merge, parents_of, merge_checks):
    """Keep head checks and evidence for a specific pair of merge parents separate."""
    head = (item["version"] or {}).get("head")
    if report:
        item["ci"] = CI(**report, current=bool(head and report["commit"] == head))
    if not head or not merge or merge == head or item["state"] != "open":
        return

    result = MergeCI(commit=merge, current=False, state="unknown", url=None)
    item["synthetic_ci"] = result
    try:
        result["parents"] = parents_of(merge)
        if result["parents"] != [item["target_tip"], head]:
            result["error"] = "unexpected parents"
            return
        checks = merge_checks(merge)
        if checks["commit"] != merge:
            raise ValueError("checks refer to another merge commit")
        result.update(checks)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        result["error"] = str(error)


class ReviewSnapshots:
    """Adapters supply request metadata, native diff coordinates and Git object IDs."""

    def merge_base(self, target_tip, head):
        # Only commit pairs are immutable. Never cache branch names or request metadata.
        pair = target_tip, head
        if pair not in self.merge_bases:
            self.merge_bases[pair] = self.compare(target_tip, head)
        return self.merge_bases[pair]

    def observe_request(self, iid):
        data, raw = self.read(iid)
        item = describe_request(data, self.branch_tip, lambda: self.diff_refs(data, raw),
                                self.merge_base)
        return item, raw

    def load_ci(self, item, raw, *, summary):
        head = (item["version"] or {}).get("head")
        report, merge = self.ci_evidence(raw, head, summary=summary)
        attach_ci(item, report, merge, self.parents_of, lambda sha: self.merge_checks(raw, sha))

    def pin_revision(self, iid) -> Snapshot:
        """Check the live target and patch identity without loading threads or CI jobs."""
        item, raw = self.observe_request(iid)
        self.load_ci(item, raw, summary=True)
        return item

    def _discussions(self, item):
        iid = item["iid"]
        notes = self.discussions(iid)
        after, raw = self.observe_request(iid)
        if after != dict(item, ci=None):
            raise ValueError("request changed during inventory, refresh the snapshot")
        after["discussions"] = notes
        return after, raw

    def discussion_snapshot(self, iid) -> Snapshot:
        """Verify both ends of a discussion read before acting on a thread."""
        return self._discussions(self.pin_revision(iid))[0]

    def review_snapshot(self, iid, *, pin=None) -> Snapshot:
        """Include CI evidence only for a reviewer reading the full context."""
        if pin is not None and pin["iid"] != iid:
            raise ValueError("pin belongs to another request")
        item, raw = self._discussions(pin or self.pin_revision(iid))
        self.load_ci(item, raw, summary=False)
        return item
