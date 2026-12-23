"""Render project groups without terminal escapes in redirected output."""

import os
import shutil
import sys
import time
import unicodedata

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


def fit(text, width):
    used = 0
    for index, char in enumerate(text):
        cells = 1 + (unicodedata.east_asian_width(char) in "WF")
        if unicodedata.combining(char):
            cells = 0
        if used + cells > width or (used + cells == width and index + 1 < len(text)):
            return text[:index] + "…" + " " * (width - used - 1)
        used += cells
    return text + " " * (width - used)


def elapsed(seconds):
    for limit, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= limit:
            return f"{seconds // limit}{unit}"
    return "<1m"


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


def table(groups, *, width, now, color, links):
    def paint(text, style):
        return f"\033[{style}m{text}\033[0m" if color else text

    lines = []
    for group in groups:
        rows = group["merge_requests"]
        errors = group["errors"]
        maintaining = group["maintainer"]
        count = f"{len(rows)} open" if not errors else f"{len(rows)} shown · incomplete"
        if maintaining and rows:
            count += f" · {sum(row['mine'] for row in rows)} mine"
        name = group["name"].upper()
        ruler = "─" * max(1, width - len(name) - len(count) - 2)
        lines.extend(["", paint(f"{name} {ruler} {count}", "1")])
        lines.extend(paint(f"  ! {clean(error)}", "31") for error in errors)
        if not rows:
            continue
        data = []
        for row, prefix in zip(rows, prefixes(rows)):
            star = " ★" if maintaining and row["mine"] else ""
            data.append((row, prefix, star, *labels(row, now)))
        ref_width = max(2, *(len(p + row["reference"] + star) for row, p, star, *_ in data))
        agent_width = max(5, *(len(row[3]) for row in data))
        human_width = max(5, *(len(row[5]) for row in data))
        title_width = max(8, width - ref_width - agent_width - human_width - 14)
        kind = "PR" if group["forge"] == "github" else "MR"
        lines.append(f"{kind:<{ref_width}}  {'TITLE':<{title_width}}  {'AGENT':<{agent_width}}"
                     f"  {'HUMAN':<{human_width}}  ROUNDS")
        for row, prefix, star, agent, style, human in data:
            ref = row["reference"]
            padding = " " * (ref_width - len(prefix + ref + star))
            url = row["web_url"]
            if links and url.startswith(("https://", "http://")) and url.isprintable():
                ref = f"\033]8;;{url}\033\\{ref}\033]8;;\033\\"
            attention = "33" if row["human"]["open"] else style
            ref = paint(ref + star, ("1;" if star else "") + attention)
            title = fit(clean(row["title"]), title_width)
            feedback = paint(human.ljust(human_width), "33" if "●" in human else
                             "32" if human == "✓" else "90")
            rounds = row["rounds"] if row["rounds"] is not None else "?"
            agent = paint(agent.ljust(agent_width), style)
            lines.append(f"{prefix}{ref}{padding}  {title}  {agent}  {feedback}  {rounds:>6}")
    return "\n".join(lines[1:]) if lines else "No registered projects with review support."


def display(result):
    terminal = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    width = min(shutil.get_terminal_size().columns, 140) if terminal else 110
    print(table(result["projects"], width=width, now=int(time.time()),
                color=terminal and "NO_COLOR" not in os.environ, links=terminal))
