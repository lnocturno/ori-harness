"""Read cumulative review measurements without contacting the forge or opening chat logs."""

import json
from collections import Counter, defaultdict

from ori.common.git import CheckError
from ori.mr import activity, inventory, state
from ori.mr.review.plan import role_of
from ori.storage import paths


def attempts(db, project, scope, iid, roles):
    totals = Counter(attempts=0, interrupted=0, blocked=0, measured=0)
    if db is None:
        return totals
    where = """WHERE t.kind='review' AND a.ended IS NOT NULL
               AND (? IS NULL OR t.project=?) AND (? IS NULL OR t.scope=?)
               AND (? IS NULL OR t.iid=?)"""
    params = project, project, scope, scope, iid, iid
    totals["attempts"], totals["interrupted"], totals["blocked"] = db.execute(f"""
        SELECT count(*), count(a.reason), count(*) FILTER (WHERE a.reason='cyber_policy')
        FROM attempts a JOIN tasks t ON t.id=a.task {where}
    """, params).fetchone()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='review_runs'").fetchone():
        return totals
    seen = set()
    for name, account, request, version, data in db.execute(f"""
        SELECT t.project,t.scope,t.iid,json_extract(a.spec,'$.version'),r.turns
        FROM attempts a JOIN tasks t ON t.id=a.task JOIN review_runs r ON r.attempt=a.id
        {where} ORDER BY a.id
    """, params):
        totals["measured"] += 1
        for turn in json.loads(data):
            role = role_of(turn["role"])
            stats = roles[role]
            blocked = turn["outcome"] == "cyber_policy"
            stats["runs"] += 1
            stats["blocked"] += blocked
            stats["errors"] += turn["outcome"] not in ("idle", "cyber_policy")
            key = name, account, request, version, role
            if key not in seen:
                stats["first_runs"] += 1
                stats["first_blocked"] += blocked
                seen.add(key)
            stats["seconds"] += turn["seconds"]
            if "input_tokens" in turn:
                stats["metered"] += 1
                for field in ("input_tokens", "cached_input_tokens", "output_tokens"):
                    stats[field] += turn.get(field, 0)
    return totals


def report(journals, ledger, scope=None, iid=None, *, project=None):
    roles = defaultdict(lambda: Counter(runs=0, blocked=0, errors=0, first_runs=0, first_blocked=0,
                                        reports=0, candidates=0, published=0, blockers=0, solo=0,
                                        solo_blockers=0, rejected=0, metered=0))
    dispatch = attempts(ledger, project, scope, iid, roles)
    reviews = Counter(plans=0, finished=0, published=0, blockers=0, unattributed=0)
    overlap, verdicts = Counter(), Counter()
    for db in journals:
        where = "WHERE (? IS NULL OR s.scope=?) AND (? IS NULL OR s.iid=?)"
        params = scope, scope, iid, iid
        for finished, reports in db.execute(
            f"SELECT finished,reports FROM review_samples s {where}", params
        ):
            reviews["plans"] += 1
            reviews["finished"] += finished is not None
            for counts in json.loads(reports).values():
                if "candidates" not in counts:
                    continue
                stats = roles[counts["role"]]
                stats["reports"] += 1
                for field in ("candidates", "rejected", "duplicate", "reviewed", "skipped"):
                    stats[field] += counts.get(field, 0)
        for group, carried, blocker, verdict in db.execute(f"""
            SELECT f.roles,f.carried,f.blocker,f.verdict
            FROM finding_stats f JOIN review_samples s ON s.id=f.sample
            JOIN finding_publications p ON p.marker=f.marker
            {where} AND p.discussion IS NOT NULL
        """, params):
            reviews["published"] += 1
            reviews["blockers"] += blocker
            verdicts[verdict or "unknown"] += 1
            if not group:
                reviews["unattributed"] += 1
                continue
            overlap[group] += 1
            for role in group.split(","):
                stats = roles[role_of(role)]
                stats["published"] += 1
                stats["blockers"] += blocker
                if group == role and (not carried or carried == role):
                    stats["solo"] += 1
                    stats["solo_blockers"] += blocker
    return dict(status="PASS", dispatch=dispatch, reviews=reviews, roles=dict(roles),
                overlap=overlap, verdicts=verdicts)


def journals(project):
    for folder in paths.projects(project):
        with state.reader(folder.name) as db:
            yield db


def run(args):
    scope = None
    if args.iid is not None and (not args.project or args.iid < 1):
        raise CheckError("a positive request number requires --project NAME")
    if args.project:
        entries = inventory.registered(args.project)
        _, result, error = next(inventory.collect(entries, required=True, local=True))
        if not result:
            raise CheckError(error)
        scope = result[2]["scope"]
    with activity.reader() as ledger:
        return report(journals(args.project), ledger, scope, args.iid, project=args.project)
