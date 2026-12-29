"""Present local finding summaries and their decision history."""

from ori.ui.console import console, text
from ori.ui.table import grid


def display(result):
    out = console()
    summary = []
    for row in result["items"]:
        level = row.get("assessment") or row["priority"]
        style = {"high": "blocked", "low": "muted"}.get(level, "")
        summary.append((row["id"], row["project"], row["source"], text(level, style), row["title"]))
    if summary:
        headers = ("ID", "Project", "Source", "State", "Title")
        out.print(grid(headers, summary, width=out.width))
    else:
        out.print(text("No matching entries", "muted"))
    for row in result["items"]:
        if "description" not in row:
            continue
        out.print()
        state = row.get("status", row.get("assessment"))
        out.print(text(f"{row['id']}  {state}  {row['path']} at {row['base']}", "heading"))
        for line in row["description"].rstrip().splitlines():
            out.print(text(line))
        for obs in row.get("observations", [row]):
            out.print(text(f"{obs['id']}  {obs['source']}  {obs['base']}", "muted"))
            if obs["description"] != row["description"]:
                for line in obs["description"].rstrip().splitlines():
                    out.print(text(line))
            if obs.get("mr"):
                out.print(text(f"{obs['mr']} thread {obs['thread']} at {obs['head']}", "muted"))
            for key in ("cause", "trigger", "effect", "evidence"):
                if obs.get(key):
                    out.print(text(f"{key}  {obs[key]}"))
            for decision in obs["assessments"]:
                details = [decision["verdict"], decision.get("duplicate_of"),
                           decision.get("priority"), decision["reason"],
                           decision.get("attribution"), decision.get("evidence")]
                out.print(text("  ".join(v for v in details if v)))
            for review in obs.get("reviews", []):
                decision = review["decision"]
                label = f"{review['scope']} #{review['iid']}  {review['base']}..{review['head']}"
                out.print(text(label, "muted"))
                fields = [review.get("assessment", {}).get("verdict"), decision["status"],
                          decision.get("candidate"), decision.get("discussion"),
                          decision.get("latest_verdict"), decision.get("reason")]
                out.print(text("  ".join(str(v) for v in fields if v)))
        for event in row.get("history", []):
            if event["action"] in ("close", "reopen"):
                out.print(text(f"{event['action']}  {event['reason']}"))
    if result["next_page"]:
        out.print(text(f"Next page  {result['next_page']}", "muted"))


def status(result):
    out = console()
    fields = ("pending", "high", "normal", "low", "closed")
    rows = [(name, *(counts[k] for k in fields)) for name, counts in result["projects"].items()]
    rows.append(("Total", *(result["total"][k] for k in fields)))
    headers = ("Project", *(k.title() for k in fields))
    out.print(grid(headers, rows, right=range(1, len(headers)), width=out.width,
                   sections=[len(rows) - 1] if len(rows) > 1 else []))


def stats(result):
    out = console()
    fields = ("observations", "pending", "rejected", "duplicate", "confirmed", "published",
              "withdrawn")
    for title, key in (("Project", "projects"), ("Source", "sources"), ("Role", "roles"),
                       ("Model", "models")):
        values = sorted(result[key].items())
        if key == "projects":
            values.append(("Total", result["total"]))
        if not values:
            continue
        columns = fields + (("solo",) if key in ("roles", "models") else ())
        headers = (title, *(k.title() for k in columns))
        rows = [(name, *(counts[k] for k in columns)) for name, counts in values]
        out.print(grid(headers, rows, right=range(1, len(headers)), width=out.width))
        out.print()
    total = result["total"]
    out.print(text(f"Assignments {total['assignments']} · Completed {total['completed']} · "
                   f"Interrupted {total['interrupted']} · Attempts {total['attempts']}", "heading"))
    if total["attempts"]:
        rows = []
        for name, counts in [*sorted(result["models"].items()), ("Total", total)]:
            tokens = " · ".join(f"{k} {v:,}" for k, v in sorted(counts["tokens"].items()))
            runtime = f"{counts['execution_seconds']:.1f}s" if counts["measured"] else "—"
            rows.append((name, counts["attempts"], counts["measured"], runtime,
                         counts["metered"], tokens or "—"))
        out.print(grid(("Model", "Attempts", "Timed", "Runtime", "Metered", "Tokens"),
                       rows, right=range(1, 5), width=out.width))
    dispatch = result.get("dispatch")
    if dispatch and dispatch["attempts"]:
        out.print(text(f"Dispatcher attempts {dispatch['attempts']} · "
                       f"Interrupted {dispatch['interrupted']} · Blocked {dispatch['blocked']}"))
