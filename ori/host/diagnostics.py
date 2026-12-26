"""Render host readiness, keeping observations separate from prior runs."""

import time

from ori.common.table import table

from .table import gib


def tool_label(host, name):
    tool = host.get("machine", {}).get("analyzers", {}).get(name)
    if not tool:
        return "-"
    version = tool["version"] or tool["state"]
    if tool["revision"] and tool["revision"][:8] not in version:
        version += "@" + tool["revision"][:8]
    return version


def matrix(result):
    project = result["project"]
    tasks = [] if result["osak"] else result["tasks"].get(project, [])
    projects = sorted({*result["tasks"], *result["project_errors"]})
    columns = ([task.upper() for task in tasks] if project else
               ["osa-k tests" if name == "osa-k" else name for name in projects])
    if result["analyzers"]:
        columns.append("ANALYZERS")
    rows = [("HOST", "SSH", "RUNTIME", *columns, "RESULT")]
    for host in result["hosts"]:
        issues = host["issues"]
        runtime = "BLOCKED" if "runtime" in issues else "READY"
        if "error" in host:
            runtime = "UNKNOWN"
        values = []
        if project:
            for task in tasks:
                if runtime != "READY" or f"{project}/runtime" in issues:
                    values.append("-")
                else:
                    values.append("BLOCKED" if f"{project}/{task}" in issues else "READY")
        else:
            values.extend(host["projects"][name] for name in projects)
        if result["analyzers"]:
            tools = host.get("machine", {}).get("analyzers", {})
            count = sum(t["state"] == "READY" for t in tools.values())
            values.append(f"{count}/{len(tools)}" if tools else "-")
        rows.append((host["name"], host["access"], runtime, *values, host["state"]))
    table(rows)


def details(result):
    systems = [("HOST", "SSH TARGET", "SYSTEM", "KERNEL", "CPUS", "RAM GiB", "CPU MODEL")]
    disks = [("HOST", "WORKSPACE", "MOUNT", "FS", "FREE GiB", "TOTAL GiB")]
    versions = [("HOST", "ANALYZER", "EXECUTABLE")]
    reports = [("HOST", "PROJECT", "KIND", "LAST LOCAL PASS", "SNAPSHOT")]
    for host in result["hosts"]:
        name = host["name"]
        if caps := host.get("machine"):
            systems.append((name, host["target"], caps["system"] or "-", caps["kernel"],
                            caps["cpus"], gib(caps["memory_bytes"]), caps["model"] or "-"))
            disk = caps["workspace"]
            disks.append((name, disk["path"], disk["mount"], disk["filesystem"],
                          gib(disk["free_bytes"]), gib(disk["total_bytes"])))
            if result["osak"]:
                for key, tool in caps.get("analyzers", {}).items():
                    versions.append((name, key, tool["path"] or "-"))
        for project, row in sorted(host["last_pass"].items()):
            if not result["project"] or result["project"] == project:
                stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["finished_at"]))
                reports.append((name, project, row["scope"], stamp, row["snapshot"][:8]))
    for rows in systems, disks, versions, reports:
        if len(rows) > 1:
            print()
            table(rows)


def display(result):
    if "errors" in result:
        for error in result["errors"]:
            print(error)
        return
    if result["project"] or result["profile"]:
        label = "ori osak" if result["osak"] else "ori check"
        print(label, result["project"] or "all", " / ", result["profile"] or "host limits")
    matrix(result)
    hosts = result["hosts"]
    if result["osak"] and result["analyzers"]:
        print()
        table([("ANALYZER", *(h["name"] for h in hosts)),
               *((name, *(tool_label(h, name) for h in hosts)) for name in result["analyzers"])])
    rows = [("HOST", "SCOPE", "DIAGNOSTIC")]
    for project, error in result["project_errors"].items():
        rows.append(("local", project, error))
    for host in hosts:
        if "error" in host:
            rows.append((host["name"], "inspection", host["error"]))
        reasons = {}
        for stage, messages in host["issues"].items():
            for message in messages:
                reasons.setdefault(message, []).append(stage)
        for message, stages in reasons.items():
            rows.append((host["name"], ", ".join(stages), message))
    if len(rows) > 1:
        print()
        table(rows)
    if result["extended"]:
        details(result)
