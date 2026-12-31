"""Read one project snapshot at a time, expanding evidence only for visible items."""

import hashlib
import json
import sqlite3
import textwrap

from ori.common.git import CheckError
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


def summaries(observations, selectors, run, origin, search, mr=None, *, repair=False):
    if observations:
        sql = """SELECT o.id, o.path, o.title, o.source,
                        coalesce(a.verdict,'pending') assessment, a.reason assessment_reason,
                        a.priority, coalesce(a.id,0) version, l.finding, f.status,
                        (SELECT max(id) FROM finding_history WHERE finding=l.finding)
                            finding_version
                 FROM observations o LEFT JOIN links l ON l.observation=o.id
                 LEFT JOIN findings f ON f.id=l.finding
                 JOIN observation_state v ON v.id=o.id
                 LEFT JOIN assessments a ON a.id=v.assessment"""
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
    if mr is not None:
        where.append("""o.id IN (SELECT d.observation FROM review_decisions d
                         JOIN review_samples s ON s.id=d.sample WHERE s.iid=?)""")
        params.append(mr)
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
         bounds, mr=None, *, repair=False):
    sql, params = summaries(observations, values, run, origin, search, mr, repair=repair)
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


def repair_decision(obs):
    """A verdict on a PR head cannot reassess the registered project branch."""
    if not obs.get("effective_assessment"):
        return {}  # A carried observation is still awaiting independent assessment.
    return next((row for row in reversed(obs["assessments"])
                 if "sample" not in row["assessor"]), {})


def measured_model(usage):
    """The assignment model is a request, never proof of which model ran."""
    if usage.get("model"):
        return usage["model"]
    models = usage.get("models") or []
    return models[0] if len(models) == 1 else "unknown"


def review_origins(db, observations):
    """One review sample can span several equivalent physical revisions."""
    rows = db.execute("""
        SELECT o.id, json_extract(o.provenance, '$.sample'), json_extract(a.context, '$.version')
        FROM observations o JOIN assignments a ON a.id=o.assignment
        WHERE o.id IN (SELECT value FROM json_each(?)) AND o.source='review'
    """, (json.dumps(list(observations)),))
    return {number: (sample, json.loads(version)) for number, sample, version in rows}


def reviews(db, observations):
    """Project the same revision and receipt history for a reviewer and a journal reader."""
    observations = list(observations)
    origins = review_origins(db, observations)
    rows = db.execute("""
        SELECT h.observation,h.scope,h.iid,h.sample,h.version,h.base,h.head,h.decision,
               h.discussion,h.root_note,h.verdict,a.id,a.verdict,a.reason,a.attribution,
               a.evidence,a.duplicate_of
        FROM review_history h LEFT JOIN assessments a ON a.id=h.assessment
        WHERE h.observation IN (SELECT value FROM json_each(?))
        ORDER BY h.observation,h.sample
    """, (json.dumps(list(observations)),))
    for row in rows:
        number, scope, iid, sample, version, base, head = row[:7]
        if number in origins and origins[number][0] == sample:
            pin = origins[number][1]
            version, base, head = str(pin["id"]), pin["base"], pin["head"]
        choice, discussion, root, verdict = row[7:11]
        decision = json.loads(choice) if choice else dict(status="pending")
        if root is not None:
            # The receipt may have arrived after the claim was retired.
            if decision["status"] == "confirmed":
                decision.update(status="published", discussion=discussion)
            decision.update(root_note=root, latest_verdict=verdict)
        entry = dict(scope=scope, iid=iid, sample=sample, version=version,
                     base=base, head=head, decision=decision)
        if row[11]:
            ident, action, reason, attribution, evidence, other = row[11:]
            entry["assessment"] = dict(id=ident, verdict=action, reason=reason,
                                       attribution=attribution, evidence=evidence,
                                       duplicate_of=f"O-{other}" if other else None)
        yield number, entry


def decision_version(row):
    """Pin an immutable decision without copying its evidence into the triage plan."""
    if row is None:
        return None
    decision = dict(row)
    if decision["assignment"]:
        # Assignment and observation identify a saved decision across journal imports.
        del decision["id"], decision["created"]
    return hashlib.sha256(json.dumps(decision, sort_keys=True).encode()).hexdigest()


def finding_event(db, observation, *, exclude=None):
    """Pin the last event and the priority setter, ignoring this import's own writes."""
    events = db.execute(
        """SELECT h.id, h.action, h.actor, h.reason, h.created, h.assignment,
                  o.assignment AS origin_assignment, o.checkpoint AS origin_checkpoint,
                  CASE WHEN o.assignment IS NULL THEN o.created END AS origin_created,
                  a.observation, a.verdict, a.priority, a.duplicate_of, a.attribution, a.evidence
           FROM links l JOIN finding_history h ON h.finding=l.finding
           JOIN findings f ON f.id=l.finding JOIN observations o ON o.id=f.origin
           LEFT JOIN assessments a ON a.id=h.assessment
           WHERE l.observation=? AND (? IS NULL OR h.assignment IS NOT ?)
           ORDER BY h.id DESC""", (observation, exclude, exclude),
    )
    latest = priority = events.fetchone()
    # Linking a confirmation records its proposed priority but keeps the existing one.
    while priority and (priority["action"] == "link" or priority["priority"] is None):
        priority = events.fetchone()
    return dict(latest=decision_version(latest), priority=decision_version(priority))


def expand(db, items, observations, *, checkpoints):
    selected = {int(item["id"][2:]): item for item in items}
    ids = json.dumps(list(selected))
    key = "o.id" if observations else "l.finding"
    by_obs = {}
    effective = {}
    for row in db.execute(
        f"""SELECT o.*, l.finding, f.origin, p.run, p.batch, p.imported AS complete,
                   CASE WHEN o.source!='review' THEN p.report END report,
                   p.executor, t.usage, d.mr, d.thread, d.head, v.assessment AS current_id
            FROM observations o JOIN observation_state v ON v.id=o.id
            LEFT JOIN links l ON l.observation=o.id
            LEFT JOIN findings f ON f.id=l.finding
            LEFT JOIN assignments p ON p.id=o.assignment
            LEFT JOIN attempts t ON t.id=json_extract(o.provenance, '$.attempt')
            LEFT JOIN discussions d ON d.observation=o.id
            WHERE {key} IN (SELECT value FROM json_each(?)) ORDER BY o.id""", (ids,),
    ):
        effective[row["id"]] = row["current_id"]
        hidden = ("checkpoint", "provenance", "finding", "origin", "current_id")
        obs = {k: v for k, v in dict(row).items() if k not in hidden and v is not None}
        if checkpoints:
            obs["checkpoint"] = row["checkpoint"]
            if row["finding"]:
                obs["finding_event"] = finding_event(db, row["id"])
        obs.update(json.loads(row["provenance"]), id=f"O-{row['id']}", assessments=[])
        if row["assignment"]:
            usage = json.loads(obs.pop("usage", None) or "{}")
            obs["actual_model"] = measured_model(usage)
            if usage.get("agent"):
                obs["agent"] = usage["agent"]
        if row["source"] == "review":
            obs["evidence"] = json.loads(row["evidence"])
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
        by_obs[row["id"]] = selected[row["id"]] if observations else obs
    for row in db.execute(
        """SELECT * FROM assessments WHERE observation IN (SELECT value FROM json_each(?))
           ORDER BY id""", (json.dumps(list(by_obs)),),
    ):
        decision = {k: v for k, v in dict(row).items() if v is not None and k != "observation"}
        decision["assessor"] = json.loads(row["assessor"])
        if row["duplicate_of"]:
            decision["duplicate_of"] = f"O-{row['duplicate_of']}"
        obs = by_obs[row["observation"]]
        obs["assessments"].append(decision)
        if row["id"] == effective[row["observation"]]:
            obs["effective_assessment"] = decision
            if checkpoints:
                obs["assessment_version"] = decision_version(row)
    for number, review in reviews(db, by_obs):
        by_obs[number].setdefault("reviews", []).append(review)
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
           require_run=True, mr=None, repair=False, checkpoints=False):
    require(run is None or store.text(run), "empty audit run ID")
    require(project is None or store.text(project), "empty project name")
    groups = scopes(project, selectors)
    keys = {v[0] for values in groups.values() for v in values if store.ID.fullmatch(v)}
    observations = (assessment is not None or "O" in keys or mr is not None
                    or (origin == "review" and "F" not in keys))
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
                sql, params = summaries(observations, values, run, None, None, mr, repair=repair)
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
                               assessment, priority, closed, bounds, mr, repair=repair)
            total += count
            if rows and not titles_only:
                expand(db, rows, observations, checkpoints=checkpoints)
                if repair and values:
                    roots = [v.rstrip("/") for v in values if not store.ID.fullmatch(v)]
                    rows = [r for r in rows if r["id"] in values or any(
                        repair_decision(o).get("verdict") == "confirmed" and under(o["path"], roots)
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


def backlog():
    """Keep the transition from pending observation to open finding atomic per project."""
    findings, pending = [], []
    incomplete = False

    def unreadable(folder, error):
        nonlocal incomplete
        incomplete = True

    for folder in paths.projects(on_error=unreadable):
        try:
            with database.connect(folder.name) as db:
                if db is None:
                    continue
                options = dict(run=None, origin=None, search=None, priority=None,
                               closed=False, bounds=None)
                _, opened = page(db, folder.name, [], observations=False, assessment=None,
                                 **options)
                _, waiting = page(db, folder.name, [], observations=True, assessment="pending",
                                  **options)
        except (CheckError, OSError, ValueError, sqlite3.Error):
            incomplete = True
            continue
        findings.extend(opened)
        pending.extend(waiting)
    return findings, pending, incomplete


def index_entry(item):
    title = textwrap.shorten(item["title"], width=100, placeholder="…")
    entry = dict(id=item["id"], path=item["path"], title=title)
    if item.get("assessment") == "rejected":
        entry["rejected"] = textwrap.shorten(item["assessment_reason"], width=160, placeholder="…")
    return entry


def index(project):
    rows = select([], project=project, titles_only=True, assessment="all")
    return [index_entry(row) for row in rows if row.get("status") != "closed"]


def snapshot_details(project, rows):
    """Freeze the selected text before dispatch, without later decisions or provenance."""
    if not rows:
        return []
    ids = [store.number(row["id"], "O") for row in rows]
    with database.connect(project) as db:
        require(db is not None, "missing journal")
        records = db.execute(
            """SELECT id, title, description FROM observations
               WHERE id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),),
        )
        details = {n: dict(title=title, description=body) for n, title, body in records}
    require(all(n in details for n in ids), "missing original observation")
    return [dict(row, **details[n]) for row, n in zip(rows, ids, strict=True)]
