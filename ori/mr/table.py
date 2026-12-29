"""Render project groups without terminal escapes in redirected output."""

from collections import Counter
from datetime import datetime
from typing import NamedTuple

from rich.text import Text

from ori.agents import chats
from ori.mr import status
from ori.mr.review.plan import THREAD_LIMIT
from ori.mr.review.tasks import ROLES
from ori.ui.console import clean, console, link, text
from ori.ui.status import STATES, mark
from ori.ui.table import grid, table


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


REVIEW_STYLES = {
    "queued": "waiting", "waiting": "waiting", "running": "active",
    "retry": "running", "complete": "ready", "partial": "partial",
    "syncing": "muted", "disabled": "muted", "draft": "muted",
    "unknown": "muted", "error": "blocked",
}


def stage_label(agent):
    stage = agent["stage"]
    if not stage:
        return "—"
    if agent["state"] == "retry" and stage == "threads":
        if count := agent["interruptions"].get("threads"):
            return f"Threads {count}/{THREAD_LIMIT}"
    return title(stage)


def labels(row, now, *, compact=False):
    agent, human = row["agent"], row["human"]
    state = agent["state"]
    color = REVIEW_STYLES[state]
    prefix = {"queued": "◷ ", "waiting": "◷ ", "running": "↻ ", "retry": "↻ ",
              "complete": "✓ ", "error": "✗ "}.get(state, "")
    label = text(prefix + title(state), color)
    if agent["stage"]:
        label.append(" " + stage_label(agent))
    if agent["since"] is not None and not (compact and agent["stage"]):
        label.append(" " + elapsed(max(0, now - agent["since"])))
    if agent["open"]:
        count = f" ● {agent['open']}" if compact else f" · {agent['open']} open"
        label.append(text(count, "warning"))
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
    age: str
    fix: str
    agent: Text
    style: str
    human: str

    @property
    def number_width(self):
        return len(self.prefix + str(self.row["iid"]))


def request_lines(groups, now, *, compact=False):
    for group in groups:
        rows = group["merge_requests"]
        project = group["name"]
        for row, prefix in zip(rows, prefixes(rows)):
            yield Line(project, row, prefix, age(row.get("created_at"), now),
                       fix_label(row["autofix"], now), *labels(row, now, compact=compact))
            project = ""


def web_link(label, url):
    return link(label, url) if url and url.startswith(("https://", "http://")) else label


def check_label(checks, *, merge=False):
    if not checks:
        return text("—", "muted")
    state = checks["state"] if merge or checks["current"] else "unknown"
    symbol, style = STATES[state.upper()]
    return web_link(text(("M" if merge else "") + symbol, style), checks["url"])


def next_label(step):
    if step == "draft":
        style = "muted"
    elif step == "merge":
        style = "ready"
    elif step.startswith("await_"):
        style = "waiting"
    elif step in ("reviewing", "fixing", "rebasing"):
        style = "running"
    else:
        style = "warning"
    return text("Await CI" if step == "await_ci" else title(step), style)


def requests(out, data):
    project = max(7, *(text(line.project).cell_len for line in data))
    number = max(2, *(line.number_width for line in data))
    agent = max(5, *(len(line.agent) for line in data))
    human = max(5, *(len(line.human) for line in data))
    ci = 4 if any(line.row.get("synthetic_ci") for line in data) else 2
    # Reserve all status columns before sharing the remaining width with chat.
    fix = max(7, *(len(line.fix) for line in data))
    step = max(4, *(len(line.row["next"]) for line in data))
    age_width = max(3, *(len(line.age) for line in data))
    fixed = project + number + age_width + agent + human + ci + len("Rebase") + fix + step
    wide = out.is_terminal and out.width >= 120
    compact = out.width - fixed < 30 + (48 if wide else 20)
    room = out.width - fixed - (10 if compact else 30)
    names = {}
    chat_width = 4
    if wide and room >= 42:
        refs = {ref for line in data if (ref := line.row.get("chat"))}
        names = {ref: clean(name).strip() for ref, name in chats.names(refs).items()}
        if names:
            longest = max(text(name).cell_len for name in names.values())
            chat_width = min(34, 12 + (room - 42) // 2, max(4, 2 + longest))
    title_limit = room - chat_width
    fix_header = "Autofix"
    if title_limit < 8 and fix == 7 and all(len(line.fix) <= 3 for line in data):
        fix_header = "Fix"
        title_limit += 4
    if 5 <= title_limit < 8:
        chat_width = 1
        title_limit += 3
    # A deep stack can still fit on one line without two empty columns.
    without_empty = (title_limit < 8 <= room + fix + 2 and
                     all(not line.row.get("chat") and line.fix == "—" for line in data))
    if without_empty:
        title_limit = room + fix + 2
    view = table("Project", "MR", compact=compact)
    view.add_column("Age", justify="right")
    if not without_empty:
        view.add_column("↗" if chat_width == 1 else "Chat")
    stacked = title_limit < 8
    if stacked:
        view.add_column("Title / review")
    else:
        view.add_column("Title")
        view.add_column("CI")
        view.add_column("Rebase")
        view.add_column("Agent")
        view.add_column("Human")
        if not without_empty:
            view.add_column(fix_header)
        view.add_column("Next")
    for line in data:
        if (line.project or stacked) and view.row_count:
            view.add_section()
        row = line.row
        style = "warning" if row["human"]["open"] else line.style
        ref = text(line.prefix, "muted")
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
        fix = row["autofix"]
        values = (checks, rebase, line.agent, text(line.human, feedback),
                  link(text(line.fix, "link" if fix["chat_url"] else ""), fix["chat_url"]),
                  next_label(row["next"]))
        lead = text(line.project, "label"), ref, text(line.age), cell
        if without_empty:
            lead = lead[:-1]
            values = (*values[:4], values[-1])
        if stacked:
            fields = ("CI", "Rebase", "Agent", "Human", "Autofix", "Next")
            for i, (name, value) in enumerate(zip(fields, values)):
                title.append("\n" if i in (0, 2, 3, 4, 5) else "   ")
                title.append(text(name + " ", "muted"))
                title.append(value)
            view.add_row(*lead, title)
        else:
            title.truncate(title_limit, overflow="ellipsis")
            view.add_row(*lead, title, *values)
    out.print(view)
    out.print()


def overview(out, groups, now):
    if not groups:
        out.print(text("No registered projects with review support.", "muted"))
        return
    data = list(request_lines(groups, now, compact=out.width < 120))
    if data:
        requests(out, data)
    for group in groups:
        for row in group["merge_requests"]:
            fix = row["autofix"]
            if fix["last_error"]:
                out.print(text(f"{group['name']} {row['reference']} · Autofix "
                               f"#{fix['attempts']} · {fix['last_error']}", "warning"))
    errors = [f"{g['name']}  {error}" for g in groups for error in g["errors"]]
    empty = [g["name"] for g in groups if not g["merge_requests"] and not g["errors"]]
    drafts = sum(line.row["draft"] for line in data)
    complete = sum(line.row["agent"]["state"] == "complete" for line in data)
    opened = sum(line.row["agent"]["open"] or 0 for line in data)
    count = f"{len(data)} shown · incomplete" if errors else f"{len(data)} open"
    draft_count = "1 draft" if drafts == 1 else f"{drafts} drafts"
    summary = text(f"{count} · {draft_count} · {complete} complete · {opened} open findings")
    summary.append(text(freshness(groups), "muted"))
    out.print(summary)
    if empty:
        out.print(text("No open requests in " + ", ".join(empty), "muted"))
    for error in errors:
        out.print(text("! " + error, "blocked"))


def display(result):
    out = console()
    if result["watch"] and out.is_terminal:
        out.clear()
    if result["detail"]:
        details(out, result)
    elif result["reviews"]:
        reviews(out, result)
    else:
        overview(out, result["projects"], result["observed_at"])


def display_sync(result):
    out = console()
    out.print(text(result["status"] + freshness(result["projects"])))
    view = table("Project", "Observed", "Problem")
    for group in result["projects"]:
        count = group["observed"]
        view.add_row(text(group["name"], "label"), text(count if count is not None else "—"),
                     text(" · ".join(group["errors"]), "blocked"))
    out.print(view)


def review_stats(result):
    out = console()
    dispatch, plans = result["dispatch"], result["reviews"]
    out.print(text(f"Attempts {dispatch['attempts']} · Blocked {dispatch['blocked']} · "
                   f"With role data {dispatch['measured']}", "heading"))
    out.print(text(f"Plans {plans['plans']} · Finished {plans['finished']} · "
                   f"Published {plans['published']} · Blockers {plans['blockers']} · "
                   f"Unattributed {plans['unattributed']}"))
    if result["roles"]:
        fields = ("runs", "blocked", "errors", "reports", "candidates", "published",
                  "solo", "solo_blockers", "rejected")
        rows = [(role, *(counts.get(k, 0) for k in fields))
                for role, counts in sorted(result["roles"].items())]
        out.print(grid(("Role", "Runs", "Blocked", "Errors", "Reports", "Candidates",
                        "Published", "Solo", "Solo blockers", "Rejected"),
                       rows, right=range(1, len(fields) + 1), width=out.width))


def title(value):
    return value.replace("_", " ").capitalize()


def age(since, now):
    return elapsed(max(0, now - since)) if since is not None else "—"


def fix_label(fix, now):
    state = fix["state"]
    if state == "idle":
        return "—"
    name = "Wait " + str(fix["parent"]) if state == "wait_parent" else title(state)
    if state == "retry":
        name += f" #{fix['attempts']}"
    if fix["since"]:
        name += " " + age(fix["since"], now)
    return ("↗ " if fix["chat_url"] else "") + name


def review_counts(groups):
    counts = Counter(row["agent"]["state"] for group in groups for row in group["merge_requests"])
    labels = [text(f"{title(key)} {counts[key]}", style)
              for key, style in REVIEW_STYLES.items() if counts[key]]
    labels.append(text(f"Total {counts.total()}", "heading"))
    return text(" · ", "muted").join(labels)


def open_count(count):
    if count is None:
        return text("—", "muted")
    return text(count, "warning" if count else "ready")


def failed_count(agent):
    failed = agent["failed"]
    if not agent["attempts"]:
        return text("—", "muted")
    return text(failed, "blocked" if failed >= 4 else "warning" if failed else "muted")


def role_marks(agent):
    roles = {r["role"]: r for r in agent["roles"] if agent.get("current", True)}
    for role in ROLES:
        if role not in roles:
            yield text("✓" if role in agent.get("previous_roles", ()) else "—", "muted")
        elif roles[role].get("partial"):
            yield text("!", "partial")
        elif roles[role]["complete"]:
            yield mark("PASSED")
        elif roles[role]["running"]:
            yield mark("RUNNING")
        elif roles[role]["interrupted"]:
            yield mark("FAILED")
        else:
            yield text("·", "warning")


def review_grid(out, rows, sections):
    """Fit the actual values before Rich starts folding revision IDs and stages."""
    names = [name.title() for name in ROLES]
    headers = ["Project", "Author", "MR", "HEAD", "Status", "Stage", *names,
               "Open", "Tries", "Failed", "Age", "In state", "Runtime", "Last error"]

    def width():
        return len(headers) - 1 + sum(
            max(len(h), *(v.cell_len if isinstance(v, Text) else len(str(v)) for v in column))
            for h, column in zip(headers, zip(*rows))
        )

    def omit(name):
        index = headers.index(name)
        headers.pop(index)
        for row in rows:
            row.pop(index)

    if width() > out.width:
        headers[-5:] = ["Fail", "Age", "Phase", "Live", "Error"]
        headers[6:-7] = [name[:3] for name in names]
    author_width = max(len("Author"), *(row[1].cell_len for row in rows))
    if out.width < 120 or width() - author_width + len("Author") > out.width:
        headers[6:-7] = ["Checks"]
        for row in rows:
            row[6:-7] = [Text().join(row[6:-7])]
    if out.width < 100:
        headers[-6] = "Try"
        for name in ("Author", "Age", "Live"):
            omit(name)
    elif (extra := width() - out.width) > 0:
        limit = max(len("Author"), author_width - extra)
        for row in rows:
            row[1].truncate(limit, overflow="ellipsis")
    if width() > out.width:
        omit("Phase")
    out.print(grid(headers, rows, right=range(headers.index("Open"), len(headers) - 1),
                   width=out.width, sections=sections))
    if "Checks" in headers:
        out.print(text("Checks  " + " · ".join(names), "muted"))


def reviews(out, result):
    now, groups = result["observed_at"], result["projects"]
    out.print(review_counts(groups))
    opened = sum(row["agent"]["open"] or 0 for g in groups for row in g["merge_requests"])
    if latest := result["last_round"]:
        out.print(text(f"Dispatch #{latest['id']} · {age(latest['created'], now)} ago · "
                       f"{latest['status']} · Review limit {result['limits']['review']} · "
                       "Open findings ", "muted"), open_count(opened), sep="")
    rows = []
    sections = set()
    for group in groups:
        project = group["name"]
        previous = None
        if rows and group["merge_requests"]:
            sections.add(len(rows))
        for row in group["merge_requests"]:
            agent = row["agent"]
            state = agent["state"]
            reason = agent["last_error"]
            error = text(reason or "—", "" if reason else "muted")
            ref = web_link(text(row["reference"], "link"), row["web_url"])
            head = row["version"]["head"][:9] if row["version"] else "—"
            author = text(status.author(row) if row["author"]["id"] != previous else "")
            rows.append([project, author, ref, text(head, "muted"),
                         text(title(state), REVIEW_STYLES[state]), stage_label(agent),
                         *role_marks(agent), open_count(agent["open"]),
                         agent["attempts"] or text("—", "muted"), failed_count(agent),
                         age(row["created_at"], now), age(agent["since"], now),
                         age(agent["started_at"], now), error])
            project = ""
            previous = row["author"]["id"]
    if rows:
        review_grid(out, rows, sections)
    elif not groups:
        out.print(text("No monitored projects.", "muted"))
    footer(out, groups)


def footer(out, groups):
    if label := freshness(groups):
        out.print(text(label.removeprefix(" · "), "muted"))
    for group in groups:
        for error in group["errors"]:
            out.print(text(f"! {group['name']}  {error}", "blocked"))


def timestamp(value):
    if not value:
        return "—"
    return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")


def details(out, result):
    now, groups = result["observed_at"], result["projects"]
    for group in groups:
        for row in group["merge_requests"]:
            ref = f"{group['name']} {row['reference']} · {status.author(row)} · {row['title']}"
            out.print(web_link(text(ref, "heading"), row["web_url"]))
            out.print(text(row["web_url"], "muted"))
            created = row["created_at"]
            out.print(text(f"Created  {timestamp(created)} · Age {age(created, now)}"))
            if version := row["version"]:
                out.print(text(f"{version['source_branch']} → {version['target_branch']}"))
                out.print(text(f"HEAD  {version['head']}"))
                out.print(text(f"Base  {version['base']}"))
            agent = row["agent"]
            out.print(text(f"Review  {labels(row, now)[0]} · {agent['reason']} · "
                           f"{row['rounds']} reviewed revisions"))
            if agent["last_error"]:
                out.print(text("Last error  " + agent["last_error"]))
                if detail := agent.get("error_detail"):
                    out.print(text(detail))
            if result["reviews"]:
                if agent["action"]:
                    step = agent.get("next_action", "queued")
                    out.print(text(f"Mode  {agent['action']} · {step}"))
                if agent["started_at"]:
                    out.print(text(f"Started  {timestamp(agent['started_at'])} · "
                                   f"{age(agent['started_at'], now)}"))
                if previous := agent.get("previous_roles"):
                    out.print(text("Previous full review  " + ", ".join(previous), "muted"))
                if agent["roles"]:
                    roles = []
                    for r in agent["roles"]:
                        issued, done = r["issued_at"], r["recorded_at"]
                        state = "Done" if r["complete"] else ("Issued" if issued else "Pending")
                        duration = age(issued, done or now) if done or not r["complete"] else "—"
                        if r.get("partial"):
                            state = text("Partial", "partial")
                        elif r["running"]:
                            state = text("Running", "running")
                        elif r["interrupted"]:
                            state, duration = text("Interrupted", "blocked"), "—"
                        roles.append((r["role"], state, timestamp(issued), timestamp(done),
                                      duration))
                    out.print(grid(("Role", "State", "Issued", "Recorded", "Elapsed"), roles,
                                   width=out.width))
            else:
                fix = row["autofix"]
                rebase = {True: "yes", False: "no", None: "unknown"}[row["needs_rebase"]]
                out.print(text("Next  "), next_label(row["next"]),
                          text(f" · Human {labels(row, now)[2]} · Rebase {rebase}"), sep="")
                for key, name in (("ci", "CI"), ("synthetic_ci", "Merge CI")):
                    if checks := row[key]:
                        state = checks["state"] if key == "synthetic_ci" or checks["current"] else (
                            "unknown")
                        label = text(f"{name}  {state}  {checks['url']}")
                        out.print(web_link(label, checks["url"]))
                out.print(text(f"Autofix  {fix_label(fix, now)} · attempts {fix['attempts']}"))
                for name, url in (("Development", row["chat_url"]), ("Autofix", fix["chat_url"])):
                    if url:
                        out.print(link(text(f"{name}  {url}", "link"), url))
            if row["history"]:
                out.print(text("Dispatcher attempts · newest first", "heading"))
            for entry in reversed(row["history"]):
                when = entry["started"] or entry["created"]
                end = entry["ended"]
                if entry["result"] in ("starting", "running"):
                    end = now
                duration = age(when, end) if end else "—"
                label = (f"#{entry['number']} · {entry['head'][:12]} · {entry['result']} · "
                         f"{timestamp(when)} · {duration}")
                out.print(link(text(label), entry.get("chat_url")))
                if entry.get("sha"):
                    out.print(text(f"  {entry['sha']}"))
                if entry["reason"]:
                    out.print(text("  " + entry["reason"], "warning"))
                    if detail := entry.get("detail"):
                        out.print(text("  " + detail))
    footer(out, groups)
