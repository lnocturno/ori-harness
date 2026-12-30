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
    finished = {item["id"] for item in data["finished"]}
    reserved = [item for item in data["active"] + data["launch"] if item["id"] not in finished]
    active = [item for item in reserved if item["thread"]]
    unbound = len(reserved) - len(active)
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
            label = {"clean": tr("Clean", "нет открытых замечаний"),
                     "findings": tr("Findings", "есть открытые замечания"),
                     "partial": tr("Partial", "частично")}
            result += " · " + label[review["outcome"]]
            if "total" in review:
                result += f" · {tr('files', 'файлов')} {review['reviewed']}/{review['total']}"
        completed.append(result)
    section(tr("Completed", "Завершены"), completed)
    section(tr("Author results", "Результаты autofix"), [
        f"{item['project']} {member['iid']} · {member['result']} "
        f"{(member['sha'] or '')[:12]}".rstrip()
        for item in data["finished"] for member in item.get("members", []) if member["result"]
    ])
    interrupted = []
    for item in data["finished"]:
        if not item["reason"]:
            continue
        row = f"{reference(item)} · {item['reason']}"
        if roles := item.get("stopped_roles"):
            row += " (" + ", ".join(roles) + ")"
        if progress := item.get("progress"):
            row += (f" · {tr('stages', 'этапов')} {len(progress['completed'])}"
                    f"/{progress['required']} · {tr('candidates', 'кандидатов')} "
                    f"{progress['candidates']} · {tr('published', 'опубликовано')} "
                    f"{progress['published']}")
            if progress["ready"] or progress["note_due"]:
                row += tr(" · check delivery", " · проверить публикацию")
        interrupted.append(row)
    section(tr("Interrupted", "Прерваны"), interrupted)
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
