"""Walk the registered MR queues one claim at a time."""

from pathlib import Path

from ori.mr import inventory
from ori.mr.forge import bind
from ori.mr.forge.bind import open_forge, review_messages
from ori.mr.monitor import Monitor, queue_status
from ori.mr.review.session import Review
from ori.mr.state import ReviewJournal, reader
from ori.project import registry as project_registry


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


def status(args):
    if args.all:
        entries = {k: v for k, v in project_registry.load().projects.items() if v.monitor}
        if not entries:
            raise ValueError("no monitored projects in ori-harness/config.toml")
    else:
        root = bind.checkout_root(args.repository or Path.cwd())
        project = bind.projects.select(root, capability="review")
        entries = {project.name: project_registry.LocalProject(root)}

    results = list(inventory.collect(entries, queue=True, refresh=args.refresh,
                                     database=args.database))
    projects = []
    rows = []
    errors = []
    with reader(args.database) as db:
        for name, result, error in results:
            context = dict(project_name=name, repository=str(entries[name].repository))
            if error:
                errors.append(dict(context, error=error))
            if not result:
                continue
            root, project, data = result
            view = queue_status(ReviewJournal(db, data["scope"]), data)
            if not args.all:
                return dict(view, project_name=name, errors=errors + view["errors"])
            context.update(repository=str(root), project=data["project"],
                           kernel_review=project.kernel_review,
                           report_language=project.chat_language,
                           review_language=project.review_language)
            projects.append(dict(context, account=data["user_id"], **inventory.age(data)))
            rows.extend({**context, **row} for row in view["merge_requests"])
            errors.extend({**context, **row} for row in view["errors"])
    return dict(projects=projects, merge_requests=rows, errors=errors)


def walk(db, registry, *, database=None, cursor=None, worker=None,
         include_own=False, review_existing=False):
    """Keep decisions and reservations in each project's existing monitor."""
    enabled = [name for name, entry in registry.projects.items() if entry.monitor]
    errors = []
    visited = [cursor] if cursor else []
    for name, skipped in remaining(enabled, cursor).items():
        entry = registry.projects[name]
        context = dict(project_name=name, repository=str(entry.repository))
        try:
            root = entry.checkout()
            project, api = open_forge(root, "review", expected=name)
            context.update(project=api.project, repository=str(root))
            reviewer = Review(api, db, review_messages(project),
                              kernel_review=project.kernel_review)
            review = project.review_context()
            result = Monitor(reviewer).take_next(
                worker=worker, skip_iids=skipped,
                cache=inventory.Inventory(root, project, database),
                include_own=include_own or entry.include_own,
                review_existing=review_existing or entry.review_existing,
            )
        except inventory.ERRORS as exc:
            errors.append(dict(context, error=str(exc)))
            visited.append(f"{name}:0")
            continue
        errors.extend({**context, **row} for row in result["errors"])
        if not result["claimed"]:
            visited.append(f"{name}:0")
            continue
        visited.append(f"{name}:{result['iid']}")
        return {**result, **context, **review, "errors": errors,
                "cursor": ",".join(visited)}
    return dict(claimed=False, next_action="stop", errors=errors,
                reason="incomplete_scan" if errors else "no_work")
