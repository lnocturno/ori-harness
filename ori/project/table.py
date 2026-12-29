"""Present local checkout state and readiness independently of SSH hosts."""

from collections import Counter
from pathlib import Path

from rich.table import Table

from ori.ui.console import console, context, link, path, text
from ori.ui.status import mark
from ori.ui.table import Row, comparison, grid, grouped

COMPONENTS = ("checkout", "adapter", "guides", "lint", "forge", "skills", "automation")
INSTALLATION = {
    "command": "ORI command", "runtime": "Git and Python", "skills": "Shared skills",
    "dependencies": "Submodule pins", "reviewer": "Codex reviewer", "hosts": "Check host config",
}


def overview(out, projects):
    rows = []
    for name, row in projects.items():
        cells = [mark(row["checks"][key]) if key in row["checks"] else text("—", "muted")
                 for key in COMPONENTS]
        label = f"{name} (audit)" if row.get("audit_only") else name
        rows.append(Row(label, cells))
    comparison(out, "Project", [key.title() for key in COMPONENTS], rows)
    out.print()
    context(out, ("", mark("READY", full=True)), ("", mark("BLOCKED", full=True)),
            ("", mark("UNKNOWN", full=True)), ("", text("— Not checked", "muted")))


def focused(out, row):
    out.print(path(row["repository"]))
    if row.get("audit_only"):
        out.print(text("Audit only", "muted"))
    cells = [(key.title(), mark(state, full=True)) for key, state in row["checks"].items()]
    out.print(grid(("Local check", "Result"), cells, width=out.width))


def problems(out, result):
    groups = {}
    for issue in result["issues"]:
        groups[("Installation", issue["detail"])] = (set(), set())
    for name, row in result["projects"].items():
        for issue in row["issues"]:
            key = (issue["component"].title(), issue["detail"])
            names, affected = groups.setdefault(key, (set(), set()))
            names.add(name)
            affected.update(issue["affected"])
    if groups:
        rows = [("Shared" if key == "Installation" else ", ".join(sorted(names)), key,
                 text(detail, "warning"), ", ".join(sorted(affected)) or "—")
                for (key, detail), (names, affected) in groups.items()]
        out.print(grid(("Scope", "Component", "Problem", "Affected workflows"), rows,
                       width=out.width))


def extended(out, result):
    out.print()
    section(out, "Installation", [(key.title(), path(value))
                                  for key, value in result["paths"].items()])
    rows = []
    for name, item in result["components"].items():
        state = item.get("state", "checkout")
        label = text(state, "warning" if state in ("missing", "mismatch") else "")
        rows.append((name, (item["head"] or "—")[:10], (item.get("pin") or "—")[:10], label))
    out.print(grid(("Component", "HEAD", "Pinned", "State"), rows, width=out.width))
    out.print()
    rows = []
    for name, item in sorted(result["tools"].items()):
        version = item.get("version") or "—"
        rows.append((name, version[:10] if name == "ori" else version,
                     path(item["path"]) if item["path"] else "missing"))
    out.print(grid(("Tool", "Version", "Path"), rows, width=out.width))
    out.print()
    states = ("installed", "missing", "invalid")
    rows = [(name, *(counts.get(key, 0) for key in states))
            for name, counts in result["skills"].items()]
    out.print(grid(("Skills", "Installed", "Missing", "Invalid"), rows,
                   right=(1, 2, 3), width=out.width))


def doctor(result):
    out = console()
    if "errors" in result:
        for error in result["errors"]:
            out.print(text(error, "blocked"))
        return
    projects = result["projects"]
    if result["installation"]:
        section(out, "Local installation", [
            (title, mark(result["installation"][key], full=True))
            for key, title in INSTALLATION.items() if key in result["installation"]
        ])
    if result["focused"]:
        name, row = next(iter(projects.items()))
        context(out, ("Project", name), ("", mark(row["status"], full=True)))
        focused(out, row)
    else:
        counts = Counter(row["status"] for row in projects.values())
        context(out, ("Projects", str(len(projects))), ("Ready", str(counts["READY"])),
                ("Blocked", str(counts["BLOCKED"])), ("Unknown", str(counts["UNKNOWN"])))
        if projects:
            overview(out, projects)
    problems(out, result)
    if "components" in result:
        extended(out, result)


def tracking(row):
    if not row["upstream"]:
        return text("unset", "muted")
    ahead, behind = row["ahead"], row["behind"]
    if ahead is None:
        return text("missing", "warning")
    if ahead and behind:
        return text(f"ahead {ahead}, behind {behind}", "warning")
    if ahead or behind:
        return text(f"ahead {ahead}" if ahead else f"behind {behind}", "warning")
    return text("synced", "ready")


def section(out, heading, fields):
    out.print(text(heading, "heading"))
    view = Table.grid(padding=(0, 2))
    view.add_column(min_width=16)
    view.add_column()
    for key, value in fields:
        if value:
            view.add_row(text(key, "muted"), text(value) if isinstance(value, str) else value)
    out.print(view)
    out.print()


def forge(row):
    return {"github": "GitHub", "gitlab": "GitLab"}.get(row.get("forge"), row.get("forge", "—"))


def automation(row):
    review = row.get("review", "off")
    fix = "on" if row.get("autofix") else "off"
    return (review if row.get("supports_review") or review != "off" else "—",
            fix if row.get("supports_autofix") or fix == "on" else "—")


def show(row, selector=None):
    out = console()
    title = row["project"]
    if row.get("audit_only"):
        title += "  ·  Audit only"
    else:
        title += "  ·  " + forge(row)
    if row.get("adapter"):
        title += "  ·  " + row["adapter"] + " adapter"
    location = [("Repository", path(row["repository"])), ("Origin", row.get("origin"))]
    if row.get("project_dir"):
        location.append(("Adapter", path(row["project_dir"])))
    if row.get("registered") is False:
        location.append(("Registration", "Unregistered"))
    if row.get("ref") and row["ref"] != row.get("base_branch"):
        location.append(("Registered ref", row.get("ref")))
    if row.get("guide"):
        location.append(("Guide", path(row["guide"])))
    section(out, title, location)
    if row.get("audit_only"):
        return
    section(out, "Development", [
        ("Base branch", row["base_branch"]), ("Branch prefix", row["branch_prefix"]),
        ("Workflows", ", ".join(row["capabilities"])),
        ("Report language", row["report_language"]),
        ("Review language", row.get("review_language")),
        ("Project skills", ", ".join(row.get("skills", []))),
    ])
    checks = {"Lint": row.get("lint", [])}
    for step in row.get("checks", []):
        if step["executor"] == "lint":
            continue
        key = "Checkpatch" if step["executor"] == "checkpatch" else step["component"].title()
        checks.setdefault(key, []).append(step["name"])
    if row.get("osak"):
        checks["OSA-K"] = ["Available separately"]
    if any(checks.values()):
        fields = [(key, ", ".join(names)) for key, names in checks.items()]
        if row.get("checks"):
            target = f" --project {selector}" if selector else ""
            fields.append(("Plan", f"ori check plan{target} --ref HEAD --extended"))
        section(out, "Checks", fields)
    if "registered" in row:
        review, fix = automation(row)
        if review != "—" or fix != "—":
            scope = {"all": "All requests, including mine", "others": "Other authors", "off": "Off"}
            backlog = "Include" if row.get("review_existing") else "Skip"
            section(out, "Automation", [
                ("Auto review", scope.get(review)),
                ("Existing requests", backlog if review in ("all", "others") else None),
                ("Autofix", fix.title() if fix != "—" else None),
            ])


def errors(out, projects):
    for name, row in projects.items():
        if "error" in row:
            out.print(text(f"{name}  {row['error']}", "warning"), soft_wrap=True)


def list_projects(result):
    out = console()
    projects = result["projects"]
    if result["git"]:
        git_state(out, projects)
    else:
        adapters = {"bundled": "Bundled", "external": "External", "audit": "Audit only",
                    None: "Unavailable"}
        groups = {title: [] for title in adapters.values()}
        for name, row in projects.items():
            settings = ("?", "?") if "error" in row else automation(row)
            group = groups[adapters[row.get("adapter")]]
            group.append((name, forge(row), row.get("base_branch", row.get("ref", "—")),
                          *settings, path(row["repository"])))
        context(out, ("Registered projects", str(len(projects))),
                *((key, str(len(rows))) for key, rows in groups.items() if rows))
        if projects:
            headers = ("Project", "Forge", "Base", "Auto review", "Autofix", "Repository")
            out.print(grouped(headers, groups, width=out.width))
    errors(out, projects)


def git_state(out, projects):
    context(out, ("Projects", str(len(projects))), ("", "Local tracking refs · no fetch"))
    rows = []
    for name, row in projects.items():
        if "error" in row:
            rows.append((name, text("?", "warning"), *["—"] * 5))
            continue
        branch = row["branch"] or text("detached", "warning")
        rows.append((name, branch, (row["head"] or "unborn")[:8], tracking(row),
                     row["changed"], row["untracked"], row["worktrees"]))
    if rows:
        out.print(grid(("Project", "Branch", "HEAD", "Upstream", "Changed", "Untracked",
                        "Worktrees"), rows, right=(4, 5, 6), width=out.width))


def skills(result):
    out = console()
    items = result["skills"]
    counts = Counter(item["state"] for item in items)
    context(out, ("Project", result["project"]), ("Skills", str(len(items))),
            *((key.title(), str(counts[key])) for key in ("installed", "missing", "invalid")))
    groups = {key: [] for key in ("Development", "Merge requests", "Audit", "Delegation")}
    for item in items:
        name = link(text(item["name"], "link"), Path(item["path"]).as_uri())
        state = item["state"]
        badge = mark("READY") if state == "installed" else text(state, "blocked")
        heading = item["group"]
        if heading not in groups:
            heading = "Project · " + heading
        groups.setdefault(heading, []).append((name, badge, item["description"] or "—"))
    if items:
        out.print(grouped(("Skill", "State", "Description"), groups, width=out.width))
    paths = [(item["name"], path(item["link"]), path(item["path"])) for item in items
             if result["extended"] or item["state"] != "installed"]
    if paths:
        out.print()
        out.print(grid(("Skill", "Installed link", "Expected source"), paths, width=out.width))
    for name, detail in result["errors"].items():
        out.print(text(f"{name}  {detail}", "warning"))
