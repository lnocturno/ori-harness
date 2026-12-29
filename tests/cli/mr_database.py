"""Open a disposable project journal for MR unit tests."""

import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from ori.investigation import journal as private
from ori.investigation import runner
from ori.journal import database
from ori.mr.review import passes, planner, workspace


@contextmanager
def journal(file=":memory:", *, timeout=5):
    with closing(sqlite3.connect(file, timeout=timeout)) as db:
        with db:
            database.ensure(db, "app", create=True)
        yield db


def submit(review, iid, token, *, role, findings=None, ids=None, **report):
    """Simulate a reviewer with a private grant in tests that omit prompt preparation."""
    _, plan = review.state.current_claim(iid)
    issued = plan.setdefault("issued", {})
    if ids is not None or role in issued:
        if ids is None:
            ids = list(plan["receipts"][role])
        return review.review_passes(iid, token, attempt=issued[role]["attempt"], ids=ids, **report)

    passes.validate_findings(findings)
    with tempfile.TemporaryDirectory() as tmp:
        with review.db:
            task = issued[role] = planner.start(review.db, plan, role)
            attempt = task["attempt"]
            folder = Path(tmp) / attempt
            (folder / "observations").mkdir(parents=True)
            task["assignment"] = str(private.issue(folder, "reviewer", attempt))
            private.write(folder / "snapshot.json", dict(follow_up=plan["action"] == "follow_up"))
            ids = [workspace.request(folder, "add", finding=f)["id"] for f in findings]
            review.state.save_plan(iid, token, plan)
        try:
            return review.review_passes(iid, token, attempt=attempt, ids=ids, **report)
        except ValueError:
            with review.db:
                _, saved = review.state.current_claim(iid)
                saved["issued"].pop(role)
                runner.finish(review.db, attempt, time.time())
                review.state.save_plan(iid, token, saved)
            raise
