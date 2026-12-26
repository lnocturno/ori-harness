"""Show eligibility at a glance and expand only the selected requirements."""

import re
from collections import Counter

from ori.ui.console import console, context, text
from ori.ui.status import mark, ratio
from ori.ui.table import Row, comparison, table


def availability(host):
    data = host.get("osak")
    if not data:
        return mark("UNKNOWN")
    if data["state"] == "UNKNOWN":
        return text(f"{data['ready']}/{data['total']} ?", "muted")
    if data["state"] != "READY" and data["ready"] == data["total"]:
        return text(f"{data['ready']}/{data['total']} !", "warning")
    return ratio(data["ready"], data["total"])


def project_label(name):
    return "osa-k tests" if name == "osa-k" else name


def overview(out, result):
    hosts = result["hosts"]
    project = result["project"]
    rows = []

    def row(label, states, *, section=False, cells=None):
        total = ratio(states.count("READY"), len(states))
        rows.append(Row(label, cells or [mark(s) for s in states], total, section))

    access = {"online": "READY", "unknown": "UNKNOWN"}
    row("SSH", [access.get(h["access"], "BLOCKED") for h in hosts])
    row("Runtime", [h["runtime"] for h in hosts])
    if project:
        for i, job in enumerate(result["tasks"].get(project, [])):
            row(job.upper(), [h["jobs"][job] for h in hosts], section=i == 0)
        row("Ready", [h["projects"][project] for h in hosts], section=True)
    else:
        for i, name in enumerate(sorted(hosts[0]["projects"])):
            row(project_label(name), [h["projects"][name] for h in hosts], section=i == 0)
        row("OSA-K", [h.get("osak", {}).get("state") for h in hosts], section=True,
            cells=[availability(h) for h in hosts])
    comparison(out, "Stage" if project else "Project", [h["name"] for h in hosts], rows,
               summary="Ready" if len(hosts) > 1 else None)


def short_version(tool):
    value = tool["version"] or "Bundled"
    match = re.search(r"-g([a-f0-9]{8,})(-dirty)?$", value)
    if match:
        return match[1][:8] + ("*" if match[2] else "")
    return value


def tool_label(tool, different):
    if not tool:
        return text("—", "muted")
    state = tool["state"]
    if state == "READY":
        return text(short_version(tool), "warning" if different else "ready")
    if state == "INCOMPATIBLE":
        return text(f"{tool['version']} !", "warning")
    style = {"MISSING": "blocked", "BLOCKED": "warning", "UNKNOWN": "muted"}
    return text(state, style[state])


def versions(out, result):
    hosts = result["hosts"]
    rows = []
    for name in result["analyzers"]:
        tools = [h["analyzers"].get(name) for h in hosts]
        counts = Counter(t["version"] for t in tools if t and t["state"] == "READY")
        peak = max(counts.values(), default=0)
        tied = list(counts.values()).count(peak) > 1
        cells = [tool_label(t, t and (tied or counts[t["version"]] < peak)) for t in tools]
        rows.append(Row(name, cells))
    rows.append(Row("Available", [availability(h) for h in hosts], section=True))
    comparison(out, "OSA-K", [h["name"] for h in hosts], rows)


def reasons(items):
    missing = sorted({item["requirement"] for item in items if item["state"] == "MISSING"})
    other = dict.fromkeys(item["detail"] for item in items if item["state"] != "MISSING")
    return " · ".join([*missing, *other])


def single(out, host):
    view = table("Project", "Status", "Stage", "Problem")

    def add(name, status, items):
        stages = {}
        for item in items:
            stage = item["stage"]
            if name == "OSA-K" and item["state"] == "MISSING" and stage in host["analyzers"]:
                stage = "analyzers"
            stages.setdefault(stage, []).append(item)
        if not stages:
            view.add_row(text(name), status)
        for i, (stage, group) in enumerate(stages.items()):
            view.add_row("" if i else text(name), "" if i else status, text(stage),
                         text(reasons(group), "warning"))

    issues = host["issues"]
    add("Runtime", mark(host["runtime"], full=True), [i for i in issues if i["scope"] == "host"])
    view.add_section()
    for name, state in sorted(host["projects"].items()):
        project_issues = [i for i in issues if i["project"] == name]
        add(project_label(name), mark(state, full=True), project_issues)
    view.add_section()
    add("OSA-K", availability(host), [i for i in issues if i["scope"] == "osak"])
    out.print(view)


def dependencies(out, hosts):
    missing = [{i["requirement"] for i in host["issues"] if i["state"] == "MISSING"}
               for host in hosts]
    rows = []
    for name in sorted(set().union(*missing)):
        cells = [mark("BLOCKED") if name in absent else
                 mark("UNKNOWN") if host["runtime"] == "UNKNOWN" else text("")
                 for host, absent in zip(hosts, missing)]
        rows.append(Row(name, cells))
    if rows:
        out.print()
        out.print(text("Missing dependencies", "heading"))
        comparison(out, "Dependency", [host["name"] for host in hosts], rows)


def blockers(out, result):
    expanded = result["extended"] and not result["project"] and not result["osak"]
    if expanded:
        dependencies(out, result["hosts"])
    headers = ["Host", "Stage", "Problem"]
    if expanded:
        headers.append("Projects")
    view = table(*headers)
    for host in result["hosts"]:
        groups = {}
        for item in host["issues"]:
            stage = item["stage"]
            scope = item["scope"]
            if expanded and item["state"] == "MISSING":
                continue
            if scope == "check" and not expanded and not result["project"]:
                continue
            if scope == "osak":
                binary = stage in host["analyzers"] and stage == item["requirement"]
                if binary and (item["state"] == "MISSING" or not (expanded or result["osak"])):
                    continue
                if stage == "runtime":
                    stage = "OSA-K runtime"
            detail = item["detail"] if expanded else ""
            groups.setdefault((stage, detail), []).append(item)
        for (stage, _), group in groups.items():
            row = [text(host["name"], "label"), text(stage), text(reasons(group), "warning")]
            if expanded:
                projects = sorted({item["project"] for item in group if item["project"]})
                row.append(text(", ".join(projects) or "—"))
            view.add_row(*row)
    if view.row_count:
        out.print()
        if expanded:
            out.print(text("Other problems", "heading"))
        out.print(view)


def paths(out, hosts):
    for host in hosts:
        view = table()
        view.show_header = False
        for key, tool in host["analyzers"].items():
            if not tool["path"]:
                continue
            build = text(tool["version"] or tool["state"])
            if tool["revision"]:
                build.append(text("  " + tool["revision"], "muted"))
            build.append("\n")
            build.append(text(tool["path"], "muted"))
            view.add_row(text(key, "label"), build)
        if view.row_count:
            out.print()
            out.print(text(f"{host['name']} · {host['target']}", "heading"))
            out.print(view)


def display(result):
    out = console()
    if "errors" in result:
        for error in result["errors"]:
            out.print(text(error, "blocked"))
        return
    hosts = result["hosts"]
    one = len(hosts) == 1
    individual = one and not result["project"] and not result["osak"]
    fields = [("Profile", result["profile"]), ("Project", result["project"])]
    if one:
        host = hosts[0]
        access = {"online": "ONLINE", "unknown": "UNKNOWN"}.get(host["access"], "OFFLINE")
        fields[:0] = [("Host", host["name"]), ("SSH", host["target"]),
                      ("", mark(access, full=True))]
    context(out, *fields)
    if result["osak"] and result["analyzers"]:
        versions(out, result)
    elif individual:
        single(out, hosts[0])
    else:
        overview(out, result)
    for name, error in result["project_errors"].items():
        out.print(text(f"Local · {name}  {error}", "warning"))
    if not individual:
        blockers(out, result)
    if result["extended"] and result["osak"]:
        paths(out, hosts)
