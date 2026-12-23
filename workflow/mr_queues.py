"""Walk the registered MR queues one claim at a time."""

import subprocess

from git_ops import CheckBlocked
from mr_forge import open_forge, review_messages
from mr_review import Monitor


def remaining(names, cursor):
    """Resume after the last claim. A zero IID marks an exhausted queue."""
    skipped = {name: set() for name in names}
    if not skipped:
        raise ValueError("no monitored projects in ori-harness/config.toml")
    if cursor is None:
        return skipped
    for part in cursor.split(","):
        name, _, value = part.partition(":")
        if name not in skipped or not value.isascii() or not value.isdecimal():
            raise ValueError("invalid or outdated cursor, start a new poll")
        iid = int(value)
        if iid == 0:
            del skipped[name]
        else:
            skipped[name].add(iid)
    if name not in skipped:
        raise ValueError("expected a cursor ending in a claim")
    order = list(skipped)
    start = order.index(name) + 1
    return {key: skipped[key] for key in order[start:] + order[:start]}


def walk(db, registry, *, status=False, cursor=None, worker=None,
         include_own=False, review_existing=False):
    """Keep decisions and reservations in each project's existing monitor."""
    enabled = [name for name, entry in registry.projects.items() if entry.monitor]
    errors = []
    notices = []
    projects = []
    rows = []
    visited = [cursor] if cursor else []
    for name, skipped in remaining(enabled, cursor).items():
        entry = registry.projects[name]
        context = dict(project_name=name, repository=str(entry.repository))
        try:
            root = entry.checkout()
            project, api = open_forge(root, "review", expected=name)
            context.update(project=api.project, repository=str(root))
            monitor = Monitor(api, db, review_messages(project),
                              kernel_review=project.kernel_review)
            if status:
                context.update(kernel_review=project.kernel_review,
                               report_language=project.report_language,
                               review_language=project.review_language)
                result = monitor.status()
            else:
                review = project.review_context()
                result = monitor.take_next(
                    worker=worker, skip_iids=skipped,
                    include_own=include_own or entry.include_own,
                    review_existing=review_existing or entry.review_existing,
                )
        except (CheckBlocked, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            errors.append(dict(context, error=str(exc)))
            visited.append(f"{name}:0")
            continue
        errors.extend({**context, **row} for row in result["errors"])
        if status:
            projects.append(context)
            rows.extend({**context, **row} for row in result["merge_requests"])
            continue
        notices.extend({**context, **row} for row in result["pending_policy_notices"])
        if not result["claimed"]:
            visited.append(f"{name}:0")
            continue
        visited.append(f"{name}:{result['iid']}")
        return {**result, **context, **review, "errors": errors, "pending_policy_notices": notices,
                "cursor": ",".join(visited)}
    if status:
        return dict(projects=projects, merge_requests=rows, errors=errors)
    return dict(claimed=False, next_action="stop", errors=errors, pending_policy_notices=notices,
                reason="incomplete_scan" if errors else "no_work")
