"""Read one project snapshot at a time, expanding evidence only for visible items."""

import json
import textwrap

from ori.common.task_tree import require
from ori.journal import database, store
from ori.storage import paths


def under(path, roots):
    return any(p == "." or path == p or path.startswith(p + "/") for p in roots)


def filter_items(items, selectors, *, allow_empty=False):
    if not selectors:
        return items
    by_id = {item["id"]: item for item in items}
    selected = {}
    for value in selectors:
        if store.ID.fullmatch(value):
            matches = [by_id[value]] if value in by_id else []
        else:
            matches = [row for row in items if under(row["path"], [value.rstrip("/")])]
        require(matches or allow_empty, f"no matching findings or observations: {value}")
        selected.update((item["id"], item) for item in matches)
    return list(selected.values())


def scopes(project, selectors):
    """Short IDs are meaningful only in a single known project."""
    if any(store.QUALIFIED.fullmatch(v) for v in selectors):
        groups = {}
        for value in selectors:
            name, key = store.local(project, value)
            groups.setdefault(name, []).append(key)
        return groups
    if project:
        return {project: selectors}
    require(not any(store.ID.fullmatch(v) for v in selectors), "qualify IDs with PROJECT:")
    return {folder.name: selectors for folder in paths.projects()}


def summaries(observations, selectors, run, origin, search, *, repair=False):
    if observations:
        sql = """SELECT o.id, o.path, o.title, o.source,
                        coalesce(a.verdict,'pending') assessment, a.reason assessment_reason,
                        a.priority, coalesce(a.id,0) version, l.finding, f.status,
                        (SELECT max(id) FROM finding_history WHERE finding=l.finding)
                            finding_version
                 FROM observations o LEFT JOIN links l ON l.observation=o.id
                 LEFT JOIN findings f ON f.id=l.finding
                 LEFT JOIN assessments a ON a.id=(
                     SELECT max(id) FROM assessments WHERE observation=o.id)"""
        key = "o.id"
    else:
        sql = """SELECT f.id, o.path, o.title, o.source, f.priority, f.status,
                        (SELECT max(id) FROM finding_history WHERE finding=f.id) version
                 FROM findings f """
        if repair and selectors:
            # One row per linked report. filter_items coalesces matching finding IDs.
            sql += """JOIN links linked ON linked.finding=f.id
                      JOIN observations o ON o.id=linked.observation"""
        else:
            sql += "JOIN observations o ON o.id=f.origin"
        key = "f.id"
    where, params = [], []
    if run or origin:
        terms = []
        if run:
            terms.append("assignment IN (SELECT id FROM assignments WHERE run=?)")
            params.append(run)
        if origin:
            terms.append("source=?")
            params.append(origin)
        ids = "SELECT id FROM observations WHERE " + " AND ".join(terms)
        if not observations:
            ids = f"SELECT finding FROM links WHERE observation IN ({ids})"
        where.append(f"{key} IN ({ids})")
    if selectors and not any(v.rstrip("/") == "." for v in selectors):
        ids = [int(v[2:]) for v in selectors if store.ID.fullmatch(v)]
        roots = [v.rstrip("/") for v in selectors if not store.ID.fullmatch(v)]
        terms = []
        if ids:
            terms.append(f"{key} IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(ids))
        if roots:
            terms.append("EXISTS (SELECT 1 FROM json_each(?) "
                         "WHERE o.path=value OR instr(o.path, value || '/')=1)")
            params.append(json.dumps(roots))
        where.append("(" + " OR ".join(terms) + ")")
    if search:
        where.append("instr(fold(o.title || char(10) || o.path || char(10) || o.description), ?)")
        params.append(search.casefold())
    if where:
        sql += " WHERE " + " AND ".join(where)
    return sql, params


def page(db, name, values, observations, run, origin, search, assessment, priority, closed,
         bounds, *, repair=False):
    sql, params = summaries(observations, values, run, origin, search, repair=repair)
    if search:
        db.create_function("fold", 1, str.casefold)
    filters = []
    args = list(params)
    if observations:
        if assessment not in (None, "all"):
            filters.append("assessment=?")
            args.append(assessment)
    else:
        filters.append("status=?")
        args.append("closed" if closed else "open")
    if priority == "default":
        filters.append("(priority!='low' OR id IN (SELECT value FROM json_each(?)))")
        args.append(json.dumps([int(v[2:]) for v in values if store.ID.fullmatch(v)]))
    elif priority not in (None, "all"):
        filters.append("priority=?")
        args.append(priority)
    source = f" FROM ({sql})"
    if filters:
        source += " WHERE " + " AND ".join(filters)
    statement = "SELECT *" + source + " ORDER BY id"
    count = None
    if bounds and not values:
        count = db.execute("SELECT count(*)" + source, args).fetchone()[0]
        statement += " LIMIT ? OFFSET ?"
        args.extend(reversed(bounds))
    rows = []
    prefix = "O-" if observations else "F-"
    for row in db.execute(statement, args):
        item = {k: v for k, v in dict(row).items() if v is not None}
        item.update(project=name, id=prefix + str(row["id"]))
        if item.get("finding"):
            item["finding"] = f"F-{item['finding']}"
        rows.append(item)
    if values:
        rows = filter_items(rows, values, allow_empty=True)
    if count is None:
        count = len(rows)
        if bounds:
            start, size = bounds
            rows = rows[start:start + size]
    return count, rows


def expand(db, items, observations):
    selected = {int(item["id"][2:]): item for item in items}
    ids = json.dumps(list(selected))
    key = "o.id" if observations else "l.finding"
    by_obs = {}
    for row in db.execute(
        f"""SELECT o.*, l.finding, f.origin, p.run, p.batch, p.report, p.imported AS complete,
                   d.mr, d.thread, d.head
            FROM observations o LEFT JOIN links l ON l.observation=o.id
            LEFT JOIN findings f ON f.id=l.finding
            LEFT JOIN assignments p ON p.id=o.assignment
            LEFT JOIN discussions d ON d.observation=o.id
            WHERE {key} IN (SELECT value FROM json_each(?)) ORDER BY o.id""", (ids,),
    ):
        obs = {k: v for k, v in dict(row).items()
               if k not in ("checkpoint", "provenance", "finding", "origin") and v is not None}
        obs.update(json.loads(row["provenance"]), id=f"O-{row['id']}", assessments=[])
        if observations:
            selected[row["id"]].update(obs)
        else:
            item = selected[row["finding"]]
            if "observations" not in item:
                item.update(observations=[], discussions=[], history=[])
            if row["id"] == row["origin"]:
                item.update(description=obs["description"], base=obs["base"])
            item["observations"].append(obs)
            if "mr" in obs:
                item["discussions"].append({k: obs[k] for k in ("mr", "thread", "head", "base")})
        by_obs[row["id"]] = obs
    for row in db.execute(
        """SELECT * FROM assessments WHERE observation IN (SELECT value FROM json_each(?))
           ORDER BY id""", (json.dumps(list(by_obs)),),
    ):
        decision = {k: v for k, v in dict(row).items() if v is not None and k != "observation"}
        decision["assessor"] = json.loads(row["assessor"])
        if row["duplicate_of"]:
            decision["duplicate_of"] = f"O-{row['duplicate_of']}"
        by_obs[row["observation"]]["assessments"].append(decision)
    if observations:
        return
    for row in db.execute(
        """SELECT h.*, a.observation, a.verdict, a.priority FROM finding_history h
           LEFT JOIN assessments a ON a.id=h.assessment
           WHERE h.finding IN (SELECT value FROM json_each(?)) ORDER BY h.id""", (ids,),
    ):
        item = selected[row["finding"]]
        event = {k: v for k, v in dict(row).items() if v is not None and k != "finding"}
        event["actor"] = json.loads(row["actor"])
        if row["observation"]:
            event["observation"] = f"O-{row['observation']}"
        if row["action"] == "close" and item["status"] == "closed":
            item["reason"] = row["reason"]
        item["history"].append(event)


def select(selectors, *, project=None, closed=False, titles_only=False, assessment=None,
           priority=None, run=None, window=None, origin=None, search=None, qualify=False,
           require_run=True, repair=False):
    require(run is None or store.text(run), "empty audit run ID")
    require(project is None or store.text(project), "empty project name")
    groups = scopes(project, selectors)
    keys = {v[0] for values in groups.values() for v in values if store.ID.fullmatch(v)}
    observations = assessment is not None or "O" in keys
    require(len(keys) <= 1 and not (observations and ("F" in keys or closed)),
            "query observations and findings separately")
    start, size = window or (0, None)
    total, items = 0, []
    found_run = False
    matched = set()
    for name, values in groups.items():
        with database.connect(name) as db:
            if db is not None and run:
                if not db.execute(
                    "SELECT 1 FROM runs WHERE id=? AND kind='audit'", (run,)
                ).fetchone():
                    continue
                found_run = True
            if db is None:
                require(not keys, f"no matching findings or observations in {name}")
                continue
            if values:
                sql, params = summaries(observations, values, run, None, None, repair=repair)
                prefix = "O-" if observations else "F-"
                known = [(prefix + str(r["id"]), r["path"]) for r in db.execute(sql, params)]
                for v in values:
                    if store.ID.fullmatch(v):
                        require(any(k == v for k, _ in known),
                                f"no matching findings or observations: {name}:{v}")
                    elif any(under(path, [v.rstrip("/")]) for _, path in known):
                        matched.add(v)
            bounds = (max(0, start - total), size - len(items)) if window else None
            count, rows = page(db, name, values, observations, run, origin, search,
                               assessment, priority, closed, bounds, repair=repair)
            total += count
            if rows and not titles_only:
                expand(db, rows, observations)
                if repair and values:
                    roots = [v.rstrip("/") for v in values if not store.ID.fullmatch(v)]
                    rows = [r for r in rows if r["id"] in values or any(
                        o["assessments"][-1]["verdict"] == "confirmed" and under(o["path"], roots)
                        for o in r["observations"])]
            if qualify:
                for item in rows:
                    item["id"] = name + ":" + item["id"]
            items.extend(rows)
    for value in selectors:
        if not (store.QUALIFIED.fullmatch(value) or store.ID.fullmatch(value)):
            require(value in matched, f"no matching findings or observations: {value}")
    require(not require_run or not run or found_run, "unknown audit or no saved passes")
    return (total, items) if window else items


def index_entry(item):
    title = textwrap.shorten(item["title"], width=100, placeholder="…")
    entry = dict(id=item["id"], path=item["path"], title=title)
    if item.get("assessment") == "rejected":
        entry["rejected"] = textwrap.shorten(item["assessment_reason"], width=160, placeholder="…")
    return entry


def index(project):
    rows = select([], project=project, titles_only=True, assessment="all")
    return [index_entry(row) for row in rows if row.get("status") != "closed"]


def snapshot_details(project, rows, snapshot, query=None):
    """Only original text is safe to fetch after dispatch. Decisions can change."""
    if not rows:
        return []
    selected = {store.number(row["id"], "O"): row for row in rows}
    with database.connect(project, snapshot=snapshot) as db:
        require(db is not None, "missing journal")
        records = db.execute(
            """SELECT id, title, description FROM observations
               WHERE id IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(selected)),),
        )
        matches = {}
        for record in records:
            row = selected[record["id"]]
            if query is None:
                row = dict(row, title=record["title"], description=record["description"])
            elif not any(
                query in field.casefold()
                for field in (row["path"], record["title"], record["description"])
            ):
                continue
            matches[record["id"]] = row
        if query is None:
            require(len(matches) == len(selected), "missing original observation")
    return [matches[key] for key in selected if key in matches]
