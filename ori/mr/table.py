"""Render project groups without terminal escapes in redirected output."""

import time
from typing import NamedTuple

from ori.agents import chats
from ori.ui.console import clean, console, link, text
from ori.ui.status import STATES, mark
from ori.ui.table import table


def elapsed(seconds):
    for limit, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= limit:
            return f"{seconds // limit}{unit}"
    return "<1m"


def freshness(groups):
    ages = [g["age_seconds"] for g in groups if "age_seconds" in g]
    if not ages:
        return ""
    age = max(ages)
    label = f"{age}s" if age < 60 else elapsed(age)
    stale = [g.get("name", g.get("project_name")) for g in groups if g.get("stale")]
    suffix = " · stale: " + ", ".join(stale) if stale else ""
    return f" · oldest sync {label} ago{suffix}"


def labels(row, now):
    agent, human = row["agent"], row["human"]
    state = agent["state"]
    if state == "findings":
        label, color = f"● {agent['open']} open", "blocked"
    elif state in ("disabled", "draft"):
        label, color = state.title(), "muted"
    else:
        key = {"recheck": "PENDING", "reviewing": "RUNNING"}.get(state, state.upper())
        symbol, color = STATES[key]
        label = f"{symbol} {state.title()}"
    if agent["since"] is not None:
        label += " " + elapsed(max(0, now - agent["since"]))
    if agent["open"] and agent["state"] != "findings":
        label += f" ({agent['open']})"
    feedback = {True: "✓", False: "", None: "?"}[human["approved"]]
    if human["open"]:
        feedback = f"{feedback} ● {human['open']}".strip()
    return label, color, feedback or "—"


def prefixes(rows):
    last = {row["parent"]: row["iid"] for row in rows}
    stems = {}
    for row in rows:
        parent = row["parent"]
        end = last[parent] == row["iid"]
        base = stems[parent] if parent else ""
        stems[row["iid"]] = base + (("  " if end else "│ ") if parent else "")
        yield base + (("└─" if end else "├─") if parent else "")


class Line(NamedTuple):
    project: str
    row: dict
    prefix: str
    starred: bool
    agent: str
    style: str
    human: str

    @property
    def number_width(self):
        return len(self.prefix + str(self.row["iid"]))


def request_lines(groups, now):
    for group in groups:
        rows = group["merge_requests"]
        project = group["name"]
        for row, prefix in zip(rows, prefixes(rows)):
            starred = group["maintainer"] and row["mine"]
            yield Line(project, row, prefix, starred, *labels(row, now))
            project = ""


def web_link(label, url):
    return link(label, url) if url and url.startswith(("https://", "http://")) else label


def check_label(checks, *, merge=False):
    if not checks:
        return text("—", "muted")
    state = checks["state"] if merge or checks["current"] else "unknown"
    symbol, style = STATES[state.upper()]
    return web_link(text(("M" if merge else "") + symbol, style), checks["url"])


def requests(out, data):
    project = max(7, *(text(line.project).cell_len for line in data))
    number = 2 + max(2, *(line.number_width for line in data))
    agent = max(5, *(len(line.agent) for line in data))
    human = max(5, *(len(line.human) for line in data))
    ci = 4 if any(line.row.get("synthetic_ci") for line in data) else 2
    # Reserve all status columns before sharing the remaining width with chat.
    fixed = project + number + agent + human + ci + len("Rebase") + len("Rounds")
    wide = out.is_terminal and out.width >= 120
    compact = out.width - fixed < 24 + (60 if wide else 20)
    room = out.width - fixed - (8 if compact else 24)
    names = {}
    chat_width = 4
    if wide and room >= 60:
        refs = {ref for line in data if (ref := line.row.get("chat"))}
        names = {ref: clean(name).strip() for ref, name in chats.names(refs).items()}
        if names:
            longest = max(text(name).cell_len for name in names.values())
            chat_width = min(34, 12 + (room - 60) // 2, max(4, 2 + longest))
    title_limit = room - chat_width
    view = table("Project", "  MR", "Chat", compact=compact)
    stacked = title_limit < 12
    if stacked:
        view.add_column("Title / review")
    else:
        view.add_column("Title")
        view.add_column("CI")
        view.add_column("Rebase")
        view.add_column("Agent")
        view.add_column("Human")
        view.add_column("Rounds", justify="right")
    for line in data:
        if (line.project or stacked) and view.row_count:
            view.add_section()
        row = line.row
        style = "warning" if row["human"]["open"] else line.style
        ref = text("★ " if line.starred else "  ", style)
        ref.append(text(line.prefix, "muted"))
        ref.append(web_link(text(row["iid"], style), row["web_url"]))
        chat = row.get("chat")
        name = names.get(chat)
        label = ("↗ " + name) if name else ("↗" if chat else "—").center(chat_width)
        cell = text(label, "link" if chat else "muted")
        cell.truncate(chat_width, overflow="ellipsis", pad=True)
        if chat:
            link(cell, chat.url)
        title = text(row["title"])
        checks = check_label(row.get("ci")) if row["version"] else mark("UNKNOWN")
        if merge := row.get("synthetic_ci"):
            checks.append(" ")
            checks.append(check_label(merge, merge=True))
        behind = row.get("needs_rebase")
        rebase = text({True: "↑ Yes", False: "—", None: "?"}[behind],
                      "warning" if behind else "muted")
        feedback = "warning" if row["human"]["open"] else (
            "ready" if row["human"]["approved"] else "muted")
        rounds = row["rounds"] if row["rounds"] is not None else "?"
        values = (checks, rebase, text(line.agent, line.style), text(line.human, feedback),
                  text(rounds))
        if stacked:
            for i, (name, value) in enumerate(zip(("CI", "Rebase", "Agent", "Human", "Rounds"),
                                                  values)):
                title.append("\n" if i in (0, 2, 3) else "   ")
                title.append(text(name + " ", "muted"))
                title.append(value)
            view.add_row(text(line.project, "label"), ref, cell, title)
        else:
            title.truncate(title_limit, overflow="ellipsis")
            view.add_row(text(line.project, "label"), ref, cell, title, *values)
    out.print(view)
    out.print()


def overview(out, groups, now):
    if not groups:
        out.print(text("No registered projects with review support.", "muted"))
        return
    data = list(request_lines(groups, now))
    if data:
        requests(out, data)
    errors = [f"{g['name']}  {error}" for g in groups for error in g["errors"]]
    empty = [g["name"] for g in groups if not g["merge_requests"] and not g["errors"]]
    drafts = sum(line.row["draft"] for line in data)
    passed = sum(line.row["agent"]["state"] == "passed" for line in data)
    count = f"{len(data)} shown · incomplete" if errors else f"{len(data)} open"
    draft_count = "1 draft" if drafts == 1 else f"{drafts} drafts"
    summary = text(f"{count} · {draft_count} · {passed} passed review")
    summary.append(text(freshness(groups), "muted"))
    out.print(summary)
    if empty:
        out.print(text("No open requests in " + ", ".join(empty), "muted"))
    for error in errors:
        out.print(text("! " + error, "blocked"))


def display(result):
    overview(console(), result["projects"], int(time.time()))


def display_sync(result):
    out = console()
    out.print(text(result["status"] + freshness(result["projects"])))
    view = table("Project", "Observed", "Problem")
    for group in result["projects"]:
        count = group["observed"]
        view.add_row(text(group["name"], "label"), text(count if count is not None else "—"),
                     text(" · ".join(group["errors"]), "blocked"))
    out.print(view)


def monitor_table(status):
    rows = [("MR", "Version", "Worker", "Mode", "Passes", "Elapsed", "State")]
    now = int(time.time())
    for item in status["merge_requests"]:
        job = item["assignment"] or {}
        state = item["reason"]
        progress = elapsed = "-"
        version = str(item["version"] or "-")
        if job:
            done = len(job["completed_roles"])
            pending = job["pending_roles"]
            if done or pending:
                progress = f"{done}/{done + len(pending)}"
            if job["started_at"] is not None:
                elapsed = f"{max(0, now - job['started_at']) // 60}m"
            if not job["current"]:
                version = f"{job['version']}->{version}"
                state = "awaiting release"
            elif state == "in_progress":
                state = job["next_action"]
                if pending:
                    state = "pending " + ",".join(pending)
        rows.append((item["reference"], version, job.get("worker") or "-",
                     job.get("action") or item["action"] or "-", progress, elapsed, state))
    if "projects" in status:
        names = ["Project", *(item["project_name"] for item in status["merge_requests"])]
        rows = [(name, *row) for name, row in zip(names, rows)]
    view = table(*rows[0])
    for row in rows[1:]:
        view.add_row(*(text(cell) for cell in row))
    return view


def display_monitor(result):
    out = console()
    out.print(monitor_table(result))
    if label := freshness(result.get("projects", [result])):
        out.print(text(label.removeprefix(" · "), "muted"))
    for error in result["errors"]:
        label = error.get("project_name", "")
        label += error.get("reference", "")
        console(stderr=True).print(text(f"{label}: {error['error']}", "blocked"))
