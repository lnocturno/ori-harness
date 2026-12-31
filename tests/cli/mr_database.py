"""Open a disposable project journal for MR unit tests."""

import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from ori.investigation import journal as private
from ori.investigation import runner, selection
from ori.journal import database
from ori.mr.review import passes, planner, publication, triage, workspace
from tests.fixture_projects import fixture


@contextmanager
def journal(file=":memory:", *, timeout=5):
    with closing(sqlite3.connect(file, timeout=timeout)) as db:
        with db:
            database.ensure(db, "app", create=True)
        yield db


def submit(review, iid, token, *, role, findings=None, ids=None, **report):
    """Simulate a reviewer with a private grant in tests that omit prompt preparation."""
    def finish(task):
        for tid, verdict in (report.pop("thread_verdicts", None) or {}).items():
            workspace.request(Path(task["assignment"]).parent, "verdict", tid, verdict)
        return review.review_passes(iid, token, attempt=task["attempt"], ids=ids, **report)

    _, plan = review.state.current_claim(iid)
    issued = plan.setdefault("issued", {})
    if ids is not None or role in issued:
        if ids is None:
            ids = list(plan["receipts"][role])
        return finish(issued[role])

    passes.validate_findings(findings)
    with tempfile.TemporaryDirectory() as tmp:
        with review.db:
            task = issued[role] = planner.start(review.db, plan, role)
            attempt = task["attempt"]
            folder = Path(tmp) / attempt
            (folder / "observations").mkdir(parents=True)
            task["assignment"] = str(private.issue(folder, "reviewer", attempt))
            private.write(folder / "snapshot.json", dict(follow_up=plan["action"] == "follow_up",
                                                         threads=task.get("threads", {})))
            ids = [workspace.request(folder, "add", finding=f)["id"] for f in findings]
            review.state.save_plan(iid, token, plan)
        try:
            return finish(task)
        except ValueError:
            with review.db:
                _, saved = review.state.current_claim(iid)
                saved["issued"].pop(role)
                runner.finish(review.db, attempt, time.time())
                review.state.save_plan(iid, token, saved)
            raise


def transport(review, iid, token, inspected, payload):
    """Isolate forge transport from the approval tested by the workflow suite."""
    with patch.object(publication, "authorize"):
        return publication._deliver(review, iid, token, inspected, payload)


def assess(review, token, decisions=None, *, iid=1):
    """Run a fresh independent assignment with scripted observation verdicts."""
    with tempfile.TemporaryDirectory() as tmp, patch.object(
        review.state, "directory", review.state.directory or Path(tmp)
    ):
        prepared = triage.prepare(review, iid, token, fixture("app"))
        if "task" not in prepared:
            return prepared
        task = prepared["task"]
        folder = Path(task["assignment"]).parent
        for key in sorted(task["versions"], key=lambda k:
                          bool((decisions or {}).get(k, {}).get("duplicate_of"))):
            row = (decisions or {}).get(key, {})
            verdict = row.get("verdict", "confirmed")
            attribution = row.get("attribution", "introduced") if verdict == "confirmed" else None
            selection.assess(folder, [(
                key, verdict, None, row.get("reason", "checked the caller"),
                row.get("duplicate_of"), attribution, "head:a.c:4",
            )], task["attempt"], review=True, discussion=row.get("discussion"))
        return triage.record(review, iid, token, task["attempt"],
                             "/root/" + task["dispatch"]["task_name"])
