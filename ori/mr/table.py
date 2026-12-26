"""Render project groups without terminal escapes in redirected output."""

import os
import shutil
import sys
import time
import unicodedata
from typing import NamedTuple

from ori.agents import chats

LABELS = {
    "passed": ("✓ Passed", "32"),
    "findings": ("● {open} open", "31"),
    "pending": ("◷ Pending", "33"),
    "recheck": ("◷ Recheck", "33"),
    "reviewing": ("↻ Reviewing", "34"),
    "blocked": ("! Blocked", "31"),
    "disabled": ("Disabled", "90"),
    "draft": ("Draft", "90"),
    "unknown": ("? Unknown", "90"),
}


def clean(text):
    return "".join(char if char.isprintable() else " " for char in text)


def cell_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def fit(text, width):
    used = 0
    for index, char in enumerate(text):
        cells = cell_width(char)
        if used + cells > width or (used + cells == width and index + 1 < len(text)):
            return text[:index] + "…" + " " * (width - used - 1)
        used += cells
    return text + " " * (width - used)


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
    label, color = LABELS[agent["state"]]
    label = label.format(**agent)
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


def hyperlink(url, label, enabled):
    if enabled and url.isprintable():
        return f"\033]8;;{url}\033\\{label}\033]8;;\033\\"
    return label


def request_lines(groups, now):
    for group in groups:
        rows = group["merge_requests"]
        project = group["name"]
        for row, prefix in zip(rows, prefixes(rows)):
            starred = group["maintainer"] and row["mine"]
            yield Line(project, row, prefix, starred, *labels(row, now))
            project = ""


def chat_column(data, room):
    """Reserve 48 cells for TITLE, then share extra space between CHAT and TITLE."""
    extra = room - 48 - 12
    if extra < 0:
        return 4, {}
    refs = {ref for line in data if (ref := line.row.get("chat"))}
    names = {ref: clean(name).strip() for ref, name in chats.names(refs).items()}
    if not names:
        return 4, {}
    longest = max(sum(map(cell_width, name)) for name in names.values())
    limit = min(34, 12 + extra // 2)
    return min(limit, max(4, 2 + longest)), names


def table(groups, *, width, now, color, links):
    def paint(text, style):
        return f"\033[{style}m{text}\033[0m" if color else text

    if not groups:
        return "No registered projects with review support."
    data = list(request_lines(groups, now))
    lines = []
    if data:
        project_width = max(7, *(len(line.project) for line in data))
        ref_width = max(2, *(line.number_width for line in data))
        agent_width = max(5, *(len(line.agent) for line in data))
        human_width = max(5, *(len(line.human) for line in data))
        # Six two-space gaps plus fixed widths for "★ " and "ROUNDS".
        room = width - project_width - ref_width - agent_width - human_width - 20
        chat_width, names = chat_column(data, room) if links and width >= 120 else (4, {})
        title_width = max(8, room - chat_width)
        lines.append(f"{'PROJECT':<{project_width}}    {'MR':<{ref_width}}  "
                     f"{'CHAT':<{chat_width}}  {'TITLE':<{title_width}}  {'AGENT':<{agent_width}}  "
                     f"{'HUMAN':<{human_width}}  ROUNDS")
        for line in data:
            if line.project:
                lines.append("")
            project = paint(line.project.ljust(project_width), "1")
            row = line.row
            ref = str(row["iid"])
            url = row["web_url"]
            if url.startswith(("https://", "http://")):
                ref = hyperlink(url, ref, links)
            attention = "33" if row["human"]["open"] else line.style
            style = ("1;" if line.starred else "") + attention
            star = paint("★", style) if line.starred else " "
            number = line.prefix + paint(ref, style) + " " * (ref_width - line.number_width)
            chat_ref = row.get("chat")
            chat_url = chat_ref.url if chat_ref else None
            icon = "↗" if chat_url else "—"
            if names:
                chat = fit(f"{icon} {names.get(chat_ref, '')}", chat_width)
            else:
                chat = icon.center(chat_width)
            chat = paint(hyperlink(chat_url, chat, links), "36") if chat_url else paint(chat, "90")
            title = fit(clean(row["title"]), title_width)
            agent = paint(line.agent.ljust(agent_width), line.style)
            human = paint(line.human.ljust(human_width), "33" if "●" in line.human else
                          "32" if line.human == "✓" else "90")
            rounds = row["rounds"] if row["rounds"] is not None else "?"
            lines.append(f"{project}  {star} {number}  {chat}  {title}  "
                         f"{agent}  {human}  {rounds:>6}")
        lines.append("")

    errors = [f"{group['name']}  {clean(error)}" for group in groups for error in group["errors"]]
    empty = [g["name"] for g in groups if not g["merge_requests"] and not g["errors"]]
    drafts = sum(line.row["draft"] for line in data)
    passed = sum(line.row["agent"]["state"] == "passed" for line in data)
    count = f"{len(data)} shown · incomplete" if errors else f"{len(data)} open"
    draft_count = "1 draft" if drafts == 1 else f"{drafts} drafts"
    lines.append(f"{count} · {draft_count} · {passed} passed" + freshness(groups))
    if empty:
        lines.append("No open requests in " + ", ".join(empty))
    lines.extend(paint(f"! {error}", "31") for error in errors)
    return "\n".join(lines)


def display(result):
    terminal = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    width = min(shutil.get_terminal_size().columns, 170) if terminal else 110
    print(table(result["projects"], width=width, now=int(time.time()),
                color=terminal and "NO_COLOR" not in os.environ, links=terminal))


def display_sync(result):
    print(result["status"] + freshness(result["projects"]))
    for group in result["projects"]:
        count = group["observed"]
        print(f"{group['name']}  {count if count is not None else '-'}")
        for error in group["errors"]:
            print("  ! " + clean(error))
