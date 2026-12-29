"""Render project groups without terminal escapes in redirected output."""

from collections import Counter
from datetime import datetime
from typing import NamedTuple

from rich.text import Text

from ori.agents import chats
from ori.mr import status
from ori.mr.review.plan import attempt_limit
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


STATES_BY_ACTIVITY = {
    "pending": ("◷ Pending", "waiting"),
    "running": ("↻ Running", "active"),
    "waiting": ("… Waiting", "waiting"),
    "complete": ("✓ Complete", "ready"),
    "partial": ("! Partial", "partial"),
    "published": ("✓ Published", "ready"),
    "prepared": ("! Prepared", "warning"),
    "error": ("✗ Error", "blocked"),
    None: ("—", "muted"),
}


def status_label(activity, *, compact=False):
    label, style = STATES_BY_ACTIVITY[activity["state"]]
    if compact and activity["state"] == "waiting":
        label = "… " + title(activity["waiting_for"])
    return text(label, style)


def status_time(activity, now):
    since = activity["since"]
    if since is None or activity["state"] not in ("pending", "running", "published"):
        return ""
    return age(since, now)


class StatusCell(NamedTuple):
    status: Text
    clock: str = ""
    count: str = ""
    url: str | None = None

    def render(self, width=0, digits=0):
        label = Text.assemble(self.status)
        if self.clock:
            label.pad_right(max(0, width - label.cell_len - len(self.clock) - 1))
            label.append(text(" " + self.clock, "muted"))
        if self.count:
            label.pad_right(max(0, width - label.cell_len))
            label.append(text(f" ● {self.count:>{digits}}", "warning"))
        return link(label, self.url)


def status_width(cells):
    """Reserve a common timer position before any open thread counts."""
    status = clock = 0
    for cell in cells:
        status = max(status, cell.status.cell_len)
        clock = max(clock, len(cell.clock))
    return status + (1 + clock if clock else 0)


def review_cell(review, now):
    return StatusCell(status_label(review, compact=True), status_time(review, now),
                      str(review["open"] or ""))


def approval_label(row):
    decision = row["approval"]
    count = decision["open"]
    mark = {True: "✓", False: "◷", None: "?"}[decision["approved"]]
    if row["draft"]:
        mark = ""
    if count:
        return text(f"{mark} ● {count}".strip(), "warning")
    style = {True: "ready", False: "waiting", None: "muted"}[decision["approved"]]
    return text(mark, style) if mark else text("—", "muted")


def fix_cell(row, now):
    fix = row["autofix"]
    if fix["state"] is None:
        return StatusCell(text("—", "muted"))
    return StatusCell(status_label(fix, compact=True), status_time(fix, now), url=fix["chat_url"])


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
    fix: StatusCell
    review: StatusCell
    approval: Text

    @property
    def number_width(self):
        return len(self.prefix + str(self.row["iid"]))


def request_lines(groups, now):
    for group in groups:
        rows = group["merge_requests"]
        project = group["name"]
        for row, prefix in zip(rows, prefixes(rows)):
            yield Line(project, row, prefix, fix_cell(row, now),
                       review_cell(row["review"], now), approval_label(row))
            project = ""


def web_link(label, url):
    return link(label, url) if url and url.startswith(("https://", "http://")) else label


def check_label(checks, *, merge=False):
    if not checks:
        return text("—", "muted")
    state = checks["state"] if merge or checks["current"] else "unknown"
    symbol, style = STATES[state.upper()]
    return web_link(text(("M" if merge else "") + symbol, style), checks["url"])


def action_label(action):
    if action is None:
        return text("—", "muted")
    return text(title(action), "ready" if action == "merge" else "warning")


def request_title(row):
    title = row["title"]
    if row["draft"] and not title.lower().startswith(("draft:", "[draft]", "(draft)")):
        return "Draft: " + title
    return title


def requests(out, data):
    project = max(7, *(text(line.project).cell_len for line in data))
    number = max(2, *(line.number_width for line in data))
    review_width = status_width(line.review for line in data)
    digits = max(len(line.review.count) for line in data)
    review = max(6, review_width + (3 + digits if digits else 0))
    approval = max(8, *(line.approval.cell_len for line in data))
    ci = 4 if any(line.row.get("synthetic_ci") for line in data) else 2
    # Reserve all status columns before sharing the remaining width with chat.
    fix = max(7, status_width(line.fix for line in data))
    step = max(6, *(len(line.row["action"] or "") for line in data))
    fixed = project + number + review + approval + ci + len("Rebase") + fix + step
    wide = out.is_terminal and out.width >= 120
    gaps = 9
    compact = out.width - fixed < 3 * gaps + (48 if wide else 20)
    room = out.width - fixed - gaps * (1 if compact else 3)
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
    no_fixes = all(line.row["autofix"]["state"] is None for line in data)
    if title_limit < 8 and no_fixes:
        fix_header = "Fix"
        title_limit += 4
    if 5 <= title_limit < 8:
        chat_width = 1
        title_limit += 3
    # A deep stack can still fit on one line without two empty columns.
    without_empty = (title_limit < 8 <= room + fix + 2 and no_fixes and
                     all(not line.row.get("chat") for line in data))
    if without_empty:
        title_limit = room + fix + 2
    view = table("Project", "MR", compact=compact)
    if not without_empty:
        view.add_column("↗" if chat_width == 1 else "Chat")
    stacked = title_limit < 8
    if stacked:
        view.add_column("Title / review")
        review_width = digits = fix = 0
    else:
        view.add_column("Title")
        view.add_column("CI")
        view.add_column("Rebase")
        view.add_column("Review")
        view.add_column("Approval")
        if not without_empty:
            view.add_column(fix_header)
        view.add_column("Action")
    for line in data:
        if (line.project or stacked) and view.row_count:
            view.add_section()
        row = line.row
        style = "warning" if row["approval"]["open"] else line.review.status.style
        ref = text(line.prefix, "muted")
        ref.append(web_link(text(row["iid"], style), row["web_url"]))
        chat = row.get("chat")
        name = names.get(chat)
        label = ("↗ " + name) if name else ("↗" if chat else "—").center(chat_width)
        cell = text(label, "link" if chat else "muted")
        cell.truncate(chat_width, overflow="ellipsis", pad=True)
        if chat:
            link(cell, chat.url)
        title = text(request_title(row))
        checks = (check_label(row.get("ci")) if row["version"] and not row.get("published_head")
                  else mark("UNKNOWN"))
        if merge := row.get("synthetic_ci"):
            checks.append(" ")
            checks.append(check_label(merge, merge=True))
        behind = row.get("needs_rebase")
        rebase = text({True: "↑ Yes", False: "—", None: "?"}[behind],
                      "warning" if behind else "muted")
        values = (checks, rebase, line.review.render(review_width, digits),
                  line.approval, line.fix.render(fix), action_label(row["action"]))
        lead = text(line.project, "label"), ref, cell
        if without_empty:
            lead = lead[:-1]
            values = (*values[:4], values[-1])
        if stacked:
            fields = ("CI", "Rebase", "Review", "Approval", "Autofix", "Action")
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


def retries(out, groups, kind):
    reasons = {}
    for group in groups:
        for row in group["merge_requests"]:
            job = row[kind]
            if job["state"] == "pending" and job["last_error"]:
                projects = reasons.setdefault(job["last_error"], {})
                projects.setdefault(group["name"], []).append(row["reference"])
    if reasons:
        out.print(text("Retries" if kind == "review" else "Autofix retries", "heading"))
        for reason, projects in reasons.items():
            refs = " · ".join(f"{name} {' '.join(ids)}" for name, ids in projects.items())
            out.print(text(f"  {reason}  {refs}", "warning"))


def overview(out, groups, now):
    if not groups:
        out.print(text("No registered projects with review support.", "muted"))
        return
    data = list(request_lines(groups, now))
    if data:
        requests(out, data)
    retries(out, groups, "autofix")
    errors = [f"{g['name']}  {error}" for g in groups for error in g["errors"]]
    empty = [g["name"] for g in groups if not g["merge_requests"] and not g["errors"]]
    drafts = sum(line.row["draft"] for line in data)
    outcomes = Counter(line.row["review"]["outcome"] for line in data)
    opened = sum(line.row["review"]["open"] or 0 for line in data)
    count = f"{len(data)} shown · incomplete" if errors else f"{len(data)} open"
    draft_count = "1 draft" if drafts == 1 else f"{drafts} drafts"
    summary = text(f"{count} · {draft_count} · {outcomes['clean']} clean · "
                   f"{outcomes['findings']} with findings · {outcomes['partial']} partial · "
                   f"{opened} open findings")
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


def review_counts(groups):
    counts = Counter(row["review"]["state"] for group in groups for row in group["merge_requests"])
    labels = [text(f"{title(key) if key else '—'} {counts[key]}", style)
              for key, (_, style) in STATES_BY_ACTIVITY.items() if counts[key]]
    labels.append(text(f"Total {counts.total()}", "heading"))
    return text(" · ", "muted").join(labels)


def open_count(count):
    if count is None:
        return text("—", "muted")
    return text(count, "warning" if count else "ready")


def review_totals(failed, done):
    if not (failed or done):
        return text("—", "muted")
    failures = "blocked" if failed >= 3 else "warning" if failed else "muted"
    revisions = ("partial" if done >= 10 else "warning" if done >= 5
                 else "ready" if done else "muted")
    return Text.assemble(text(failed, failures), text("/", "muted"), text(done, revisions))


def role_mark(check, count):
    if check["complete"]:
        label = text("!", "partial") if check.get("partial") else mark("PASSED")
        if count:
            label.append(text(count, "muted"))
        return label
    limit = check.get("limit") or attempt_limit(check["role"], {})
    if check["role"] == "threads" and count >= limit:
        if check["running"]:
            return text(f"↻{count}", "running")
        if not check.get("waived"):
            return text(f"✗{count}", "warning")
        if count > limit:
            return text(f"✗{count}", "blocked")
    if check["running"]:
        return text("↻" + (f"{count}/{limit}" if count else ""), "running")
    if not check["interrupted"]:
        return text("·", "muted")
    if not count:
        return mark("FAILED")
    if count >= limit:
        return text(f"✗{count}/{limit}", "blocked")
    if check.get("waived"):
        return text(f"✗{count}", "blocked")
    return text(f"✗{count}/{limit}", "partial" if count == limit - 1 else "warning")


def role_marks(review):
    roles = {r["role"]: r for r in review["roles"] if review.get("current", True)}
    for role in ROLES:
        if role in roles:
            yield role_mark(roles[role], review.get("interruptions", {}).get(role, 0))
        else:
            yield text("✓" if role in review.get("previous_roles", ()) else "—", "muted")


def review_grid(out, rows, sections):
    """Keep the stage visible when the checks need to share a column."""
    names = [name.title() for name in ROLES]
    headers = ["Project", "Author", "MR", "Age", "Status", "Step", *names, "Open", "Failed/Done"]
    checks = slice(headers.index(names[0]), headers.index("Open"))
    status_index = headers.index("Status")
    clock_end = status_width(row[status_index] for row in rows)
    for row in rows:
        row[status_index] = row[status_index].render(clock_end)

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
        headers[checks] = [name[:3] for name in names]
    author_width = max(len("Author"), *(row[1].cell_len for row in rows))
    if out.width < 120 or width() - author_width + len("Author") > out.width:
        headers[checks] = ["Checks"]
        for row in rows:
            row[checks] = [Text().join(cell[:1] for cell in row[checks])]
    if out.width < 100:
        omit("Author")
        omit("Age")
    if width() > out.width:
        headers[headers.index("Failed/Done")] = "Fail/Done"
    if out.width >= 100 and (extra := width() - out.width) > 0:
        limit = max(len("Author"), author_width - extra)
        for row in rows:
            row[1].truncate(limit, overflow="ellipsis")
    numeric = [headers.index("Open"), len(headers) - 1]
    if "Age" in headers:
        numeric.append(headers.index("Age"))
    out.print(grid(headers, rows, right=numeric, width=out.width, sections=sections))
    if "Checks" in headers:
        out.print(text("Checks  " + " · ".join(names), "muted"))


def reviews(out, result):
    now, groups = result["observed_at"], result["projects"]
    out.print(review_counts(groups))
    opened = sum(row["review"]["open"] or 0 for g in groups for row in g["merge_requests"])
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
            review = row["review"]
            ref = web_link(text(row["reference"], "link"), row["web_url"])
            author = text(status.author(row) if row["author"]["id"] != previous else "")
            since = None if review["state"] == "waiting" else review["since"]
            cell = StatusCell(status_label(review), age(since, now) if since is not None else "")
            step = review["waiting_for"] or review["step"]
            rows.append([project, author, ref, age(row["created_at"], now), cell,
                         text(title(step), cell.status.style) if step else text("—", "muted"),
                         *role_marks(review), open_count(review["open"]),
                         review_totals(review["failed"], row["rounds"])])
            project = ""
            previous = row["author"]["id"]
    if rows:
        review_grid(out, rows, sections)
        retries(out, groups, "review")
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
            ref = (f"{group['name']} {row['reference']} · {status.author(row)} · "
                   f"{request_title(row)}")
            out.print(web_link(text(ref, "heading"), row["web_url"]))
            out.print(text(row["web_url"], "muted"))
            created = row["created_at"]
            out.print(text(f"Created  {timestamp(created)} · Age {age(created, now)}"))
            if version := row["version"]:
                out.print(text(f"{version['source_branch']} → {version['target_branch']}"))
                if published := row.get("published_head"):
                    out.print(text(f"Published HEAD  {published}"))
                    out.print(text(f"Observed HEAD  {version['head']}"))
                else:
                    out.print(text(f"HEAD  {version['head']}"))
                out.print(text(f"Base  {version['base']}"))
            review = row["review"]
            out.print(text("Review  "), review_cell(review, now).render(),
                      text(f" · {review['reason']} · {row['rounds']} reviewed revisions"), sep="")
            if step := review["step"]:
                out.print(text("Step  " + title(step)))
            if review["last_error"]:
                out.print(text("Last error  " + review["last_error"]))
            if detail := review.get("error_detail"):
                out.print(text(detail))
            if result["reviews"]:
                if review["action"]:
                    step = review.get("next_action")
                    out.print(text(f"Mode  {review['action']}" + (f" · {step}" if step else "")))
                if review["started_at"]:
                    out.print(text(f"Started  {timestamp(review['started_at'])} · "
                                   f"{age(review['started_at'], now)}"))
                if previous := review.get("previous_roles"):
                    out.print(text("Previous full review  " + ", ".join(previous), "muted"))
                if review["roles"]:
                    roles = []
                    for r in review["roles"]:
                        issued, done = r["issued_at"], r["recorded_at"]
                        state = "Done" if r["complete"] else ("Issued" if issued else "Pending")
                        duration = age(issued, done or now) if done or not r["complete"] else "—"
                        if r.get("partial"):
                            state = text("Partial", "partial")
                        elif r["running"]:
                            state = text("Running", "running")
                        elif r["interrupted"]:
                            state, duration = text("Interrupted", "blocked"), "—"
                        count = review["interruptions"].get(r["role"], 0)
                        roles.append((r["role"], role_mark(r, count), state, timestamp(issued),
                                      timestamp(done), duration))
                    out.print(grid(("Role", "Check", "State", "Issued", "Recorded", "Elapsed"),
                                   roles, width=out.width))
            else:
                fix = row["autofix"]
                rebase = {True: "yes", False: "no", None: "unknown"}[row["needs_rebase"]]
                out.print(text("Action  "), action_label(row["action"]), text(" · Approval "),
                          approval_label(row), text(f" · Rebase {rebase}"), sep="")
                for key, name in (("ci", "CI"), ("synthetic_ci", "Merge CI")):
                    if checks := row[key]:
                        state = checks["state"] if key == "synthetic_ci" or checks["current"] else (
                            "unknown")
                        label = text(f"{name}  {state}  {checks['url']}")
                        out.print(web_link(label, checks["url"]))
                out.print(text("Autofix  "), fix_cell(row, now).render(),
                          text(f" · attempts {fix['attempts']}"), sep="")
                if fix["result"] == "no_changes" or fix["state"] in ("prepared", "error"):
                    out.print(text(f"  {title(fix['result'])} · {fix['reason'] or '—'}"))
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
