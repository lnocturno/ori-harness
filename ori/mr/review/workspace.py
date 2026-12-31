"""Read the issued review snapshot and stage evidence without accessing MR state."""

import json

from ori.investigation import journal as private
from ori.mr.model import digest
from ori.mr.review import passes


def checkpoints(folder, threads):
    """Validate private files against the controller's issued discussion snapshots."""
    def validate(key, item):
        if key.startswith("V-"):
            tid = item.get("thread")
            if not isinstance(tid, str) or key != "V-" + digest(tid):
                raise ValueError("unexpected discussion receipt")
            validate_verdict(threads, tid, item.get("verdict"))
            return
        prefix = f"C-{folder.name}-"
        if not key.startswith(prefix) or not key.removeprefix(prefix).isdigit():
            raise ValueError("unexpected review receipt")
        passes.validate_findings([item])

    rows, errors = private.checkpoints(folder, validate)
    verdicts = {}
    for key in list(rows):
        if key.startswith("V-"):
            item = rows.pop(key)
            verdicts[item["thread"]] = item["verdict"]
    return rows, verdicts, errors


def validate_verdict(threads, tid, verdict):
    if tid not in threads:
        raise ValueError("discussion outside this assignment")
    passes.validate_thread_verdicts({tid: verdict}, [tid])
    if verdict.get("seen_at") != threads[tid]:
        raise ValueError("verdict requires the assigned seen_at")


def browse(records, action, selector):
    if action == "show":
        if selector not in records:
            raise ValueError("unknown entry in this assignment")
        return records[selector]
    if action not in ("list", "search") or (action == "search" and not selector.strip()):
        raise ValueError("expected list, show ID or search TEXT")
    items = []
    for key, row in records.items():
        if action == "search" and selector.casefold() not in json.dumps(
                row, ensure_ascii=False).casefold():
            continue
        if "finding" in row:
            finding = row["finding"]
            latest = row["history"][-1]
            items.append(dict(id=key, cause=finding["cause"], location=finding["location"],
                              head=latest["head"], status=latest["decision"]["status"]))
        else:
            thread = row["discussion"]
            root = next(n for n in thread["notes"] if not n.get("system"))
            items.append(dict(id=key, status=thread["status"], outdated=thread.get("outdated"),
                              title=root["body"][:180]))
    return items


def request(folder, action, selector="", finding=None):
    snapshot = json.loads((folder / "snapshot.json").read_bytes())
    threads = snapshot.get("threads", {})
    rows, verdicts, errors = checkpoints(folder, threads)
    if errors:
        raise ValueError("invalid checkpoints: " + ", ".join(errors))
    if action == "verdict":
        validate_verdict(threads, selector, finding)
        if selector in verdicts and verdicts[selector] != finding:
            raise ValueError("a different verdict was already saved")
        private.stage(folder, "V-" + digest(selector), dict(thread=selector, verdict=finding))
        return dict(thread=selector)
    if action == "add":
        if snapshot["follow_up"]:
            raise ValueError("a discussion follow-up accepts verdicts only")
        passes.validate_findings([finding])
        for key, saved in rows.items():
            if finding == saved:
                return dict(id=key)
        index = max((int(key.rsplit("-", 1)[1]) for key in rows), default=0) + 1
        key = f"C-{folder.name}-{index:08d}"
        return private.stage(folder, key, finding)
    records = snapshot["records"]
    for key, value in rows.items():
        records[key] = dict(id=key, finding=value, history=[
            dict(head=snapshot["head"], decision=dict(status="pending"))
        ])
    return browse(records, action, selector)
