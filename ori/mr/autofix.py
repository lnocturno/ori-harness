"""Local author consent for one request across revisions."""

from ori.common.task_tree import require
from ori.mr.dispatcher import supports_autofix
from ori.mr.forge import bind
from ori.mr.state import request_lock
from ori.project import registry, selection


def require_enabled(project, scope, iid):
    entry = registry.load().projects.get(project)
    require(entry and iid in entry.selected(scope), f"autofix disabled for {project} {iid}")


def change(args):
    iid = args.iid
    require(iid > 0, "expected a positive request number")
    project, api = bind.open_forge(selection.checkout(args), "review")
    enabled = args.command == "enable"
    if enabled:
        entry = registry.load().projects.get(project.name)
        require(entry and entry.autofix and supports_autofix(project),
                f"enable autofix for project {project.name} first")
        item, _ = api.read(iid)
        require(item["state"] == "open" and item["author"]["id"] == api.user_id
                and item["source_repository"] == item["target_repository"],
                "expected your own open request in the same repository")
    with request_lock(api.scope, iid):
        registry.set_autofix(project.name, api.scope, iid, enabled)
    return dict(status="PASS", project=project.name, account=api.user_id,
                iid=iid, enabled=enabled)
