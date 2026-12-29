"""Close a scheduling round against local Desktop acknowledgements."""

import json
from urllib.parse import urlsplit

from ori.agents.codex import state
from ori.project import registry


def reference(item):
    title, url = item["title"], item["url"]
    if url.startswith("https://") and not any(c in url for c in "()<> \r\n"):
        parsed = urlsplit(url)
        if parsed.hostname and not parsed.username and not parsed.query:
            title = f"[{title}]({url})"
    return f"{title} · {item['head'][:8]} · №{item['number']}"


def render(data, ru):
    def tr(en, russian):
        return russian if ru else en

    def counts(items):
        reviews = sum(item["kind"] == "review" for item in items)
        return f"{len(items)} (review {reviews}, autofix {len(items) - reviews})"

    done = [item for item in data["finished"] if item["state"] == "DONE"]
    pending = data["pending"]
    retries = [item for item in pending if item["reason"]]
    launched = [item for item in data["launch"] if item["thread"]]
    active = [item for item in data["active"] if item["thread"]] + launched
    unbound = len(data["active"]) + len(data["launch"]) - len(active)
    released = sum(bool(item.get("released")) for item in data["finished"])
    lines = [
        f"**ORI MR DISPATCHER · {tr('round', 'раунд')} {data['round']}**",
        f"{tr('Running', 'В работе')} {counts(active)}",
        f"{tr('Completed this round', 'Завершено за раунд')} {counts(done)}",
        f"{tr('Pending', 'В очереди')} {counts(pending)} · "
        f"{tr('including retries', 'из них повторно')} {len(retries)}",
        f"{tr('Launched', 'Запущено')} {len(launched)} · "
        f"{tr('Claims released', 'Снято резервов')} {released} · "
        f"{tr('Archived', 'Архивировано')} {data['archived']}/{len(data['archive'])}",
    ]
    if unbound:
        lines.append(f"{tr('Awaiting registration', 'Без подтверждения запуска')} {unbound}")

    def section(title, rows):
        if rows:
            lines.extend(["", f"**{title}**", *[f"- {row}" for row in rows]])

    completed = []
    for item in done:
        result = reference(item)
        if review := item.get("review"):
            result += (f" · {tr('findings', 'замечаний')} {review['published']}"
                       f" · {tr('resolved', 'закрыто тредов')} {review['resolved']}")
            if "total" in review:
                result += f" · {tr('files', 'файлов')} {review['reviewed']}/{review['total']}"
        completed.append(result)
    section(tr("Completed", "Завершены"), completed)
    section(tr("Author results", "Результаты autofix"), [
        f"{item['project']} {member['iid']} · {member['result']} "
        f"{(member['sha'] or '')[:12]}".rstrip()
        for item in data["finished"] for member in item.get("members", []) if member["result"]
    ])
    # A same-round retry no longer appears in the pending list.
    relaunched = {item["task"] for item in data["launch"]}
    section(tr("Interrupted", "Прерваны"),
            [f"{reference(item)} · {item['reason']}" for item in data["finished"]
             if item["reason"] and item["task"] in relaunched])
    section(tr("Launched", "Новые запуски"), [reference(item) for item in launched])
    section(tr("Pending retries", "Ожидают повтора"),
            [f"{reference(item)} · {item['reason']}" for item in retries])
    section(tr("Round errors", "Ошибки раунда"), data["errors"])
    return "\n".join(lines)


def close(db, turn):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT snapshot,report FROM rounds WHERE id=?", (turn,)).fetchone()
        if not row:
            raise ValueError("unknown round")
        if row["report"]:
            return json.loads(row["report"])
        data = json.loads(row["snapshot"])
        for item in data["launch"]:
            item["thread"] = db.execute("SELECT thread FROM attempts WHERE id=?",
                                        (item["id"],)).fetchone()[0]
            if not item["thread"]:
                data["errors"].append(f"{item['title']} · launch unconfirmed")
        data["archived"] = 0
        with state.reader() as local:
            for item in data["archive"]:
                if local.execute("SELECT 1 FROM threads WHERE id=? AND archived=1",
                                 (item["thread"],)).fetchone():
                    data["archived"] += 1
                else:
                    data["errors"].append(f"{item['title']} · archive unconfirmed")
        if data["errors"]:
            data["status"] = "INCOMPLETE"
        data["text"] = render(data, registry.settings()[1].get("report_language") == "ru")
        db.execute("UPDATE rounds SET report=? WHERE id=?", (json.dumps(data), turn))
        return data
