"""Issue a pinned assignment and retain the history of its executor attempts."""

import json
import shlex
from dataclasses import dataclass
from pathlib import Path

from ori.agents import tasks
from ori.common.task_tree import require
from ori.journal import database

from . import journal


@dataclass(frozen=True)
class Run:
    project: str
    id: str
    kind: str
    request: str
    started: float
    deadline: float | None = None

    def register(self, db):
        values = (self.id, self.kind, self.request, self.started, self.deadline)
        db.execute("INSERT INTO runs VALUES (?,?,?,?,?) ON CONFLICT(id) DO NOTHING", values)
        saved = db.execute("SELECT * FROM runs WHERE id=?", (self.id,)).fetchone()
        require(tuple(saved) == values, "run does not match the saved request")


@dataclass(frozen=True)
class Assignment:
    run: Run
    slot: str
    batch: int
    role: str
    base: str
    context: dict
    scope: list
    executor: str
    model: str
    effort: str
    timeout: int | None

    @property
    def id(self):
        return f"{self.run.id}:{self.slot}:{self.batch}"

    @property
    def deadline(self):
        return self.run.deadline if self.role == "auditor" else None

    def register(self, db):
        self.run.register(db)
        fields = "run,slot,batch,role,base,context,scope,executor,model,effort,timeout"
        values = (self.run.id, self.slot, self.batch, self.role, self.base,
                  json.dumps(self.context, sort_keys=True), json.dumps(self.scope),
                  self.executor, self.model, self.effort, self.timeout)
        db.execute(
            f"""INSERT INTO assignments(id,{fields},status)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ready') ON CONFLICT(id) DO NOTHING""",
            (self.id, *values),
        )
        saved = db.execute(
            f"SELECT {fields} FROM assignments WHERE id=?", (self.id,)
        ).fetchone()
        require(tuple(saved) == values, "assignment does not match the pinned snapshot or model")

    def start(self, db, attempt, started):
        """Issue one external attempt inside the caller's journal transaction."""
        self.register(db)
        row = db.execute(
            """UPDATE assignments SET status='waiting' WHERE id=? AND status IN ('ready','paused')
               RETURNING id""", (self.id,),
        ).fetchone()
        require(row, "assignment already started or completed")
        number = db.execute(
            "SELECT count(*)+1 FROM attempts WHERE assignment=?", (self.id,)
        ).fetchone()[0]
        save_attempt(db, self.id, number, dict(id=attempt, started=started), "waiting")

    def sync(self, job):
        """Reconcile the workspace receipt on resume, including a lost CLI controller."""
        history = job.get("history", [])
        with database.connect(self.run.project, write=True, create=True) as db:
            self.register(db)
            previous = db.execute(
                """SELECT id,number,status FROM attempts
                   WHERE assignment=? ORDER BY number DESC LIMIT 1""", (self.id,),
            ).fetchone()
            if previous:
                n = previous["number"]
                require(n <= len(history) and history[n - 1]["id"] == previous["id"],
                        "stale assignment history")
                if previous["status"] in ("paused", "completed"):
                    require(previous["status"] == history[n - 1].get("status"),
                            "cannot replace a finished attempt")
                    if previous["status"] == "completed":
                        require(n == len(history) and job["status"] == "completed",
                                "cannot restart a completed assignment")
            # An interrupted attempt and its replacement are saved together.
            for number, attempt in enumerate(history, 1):
                if previous and number < previous["number"]:
                    continue
                save_attempt(db, self.id, number, attempt, job["status"])
            db.execute("UPDATE assignments SET status=?,report=? WHERE id=?",
                       (job["status"], job.get("result"), self.id))

    def verify_workspace(self, folder, job):
        """Match a restored workspace to its pinned assignment before using its output."""
        settings = job["settings"]
        primary = self.run.project if self.context else "."
        snapshots = {primary: self.base, **self.context}
        require(
            job["id"] == self.id and job["base"] == self.base
            and job["workspace"] == str(folder / "work")
            and all(settings["repositories"].get(k) == v for k, v in snapshots.items())
            and all(settings[k] == getattr(self, k)
                    for k in ("role", "executor", "model", "effort", "timeout"))
            and settings.get("deadline") == self.deadline,
            "workspace does not match the pinned assignment",
        )

    def advance(self, folder, job, args, stdin, *, submit, validate_report=None,
                retry=None, collect=None):
        """The caller holds the assignment lock across preparation and collection."""
        self.verify_workspace(folder, job)

        def issue(saved):
            primary = self.run.project if self.context else "."
            attempt = saved["history"][-1]["id"]
            prefix = primary + "/" if self.context else ""
            return journal.issue(folder, self.role, attempt, prefix=prefix, base=self.base)

        self.sync(job)
        if args.action == "submit":
            require(args.assignment == self.id, "stale or unknown assignment")
            if job["status"] in ("completed", "paused"):
                result = replay(job, args, stdin)
                if collect:
                    collect(job)
                return result
        elif job["status"] in ("waiting", "completed"):
            if collect and job["status"] == "completed":
                collect(job)
            if job["status"] == "waiting":
                # Collection can stop between revocation and saving the final answer.
                if not journal.grant_path(folder, job["history"][-1]["id"]).exists():
                    issue(job)
            return tasks.report(job)

        def start(saved, prompt):
            self.sync(saved)
            path = issue(saved)
            return (
                "For every ori journal command below, insert "
                f"--assignment {shlex.quote(str(path))} immediately after 'ori journal'. "
                "Use only that private journal.\n\n" + prompt
            )

        def revoke(saved):
            journal.revoke(journal.grant_path(folder, saved["history"][-1]["id"]))

        if job["status"] in ("running", "paused"):
            revoke(job)
        context = retry(job) if retry and job["status"] in ("running", "paused") else ""
        try:
            return tasks.run(
                folder, job, args, stdin, submit=[*submit, "--assignment", self.id],
                validate_report=validate_report, retry_context=context, on_start=start,
                on_finish=revoke,
            )
        finally:
            # A failed workspace write must not advance the journal past its receipt.
            saved = json.loads((folder / "job.json").read_bytes())
            if saved["status"] == "paused":
                revoke(saved)
            self.sync(saved)
            if collect and saved["status"] in ("paused", "completed"):
                collect(saved)


def finish(db, attempt, ended, *, report=None, response=None, usage=None):
    """Close exactly the outstanding attempt, preserving all earlier receipts."""
    row = db.execute(
        "SELECT assignment,number,started,usage FROM attempts WHERE id=? AND status='waiting'",
        (attempt,),
    ).fetchone()
    require(row, "stale or unknown attempt")
    assignment, number, started, saved = row
    status = "completed" if report is not None else "paused"
    result = json.dumps(report) if report is not None else None
    save_attempt(db, assignment, number, dict(
        id=attempt, started=started, seconds=max(0, ended - started),
        result=json.dumps(response) if response is not None else result,
        usage=usage or json.loads(saved or "{}"),
    ), status)
    db.execute("UPDATE assignments SET status=?,report=?,imported=? WHERE id=?",
               (status, result, report is not None, assignment))


def save_attempt(db, assignment, number, attempt, status):
    usage = attempt.get("usage", {})
    db.execute(
        """INSERT INTO attempts(id,assignment,number,status,started,elapsed_seconds,
                                execution_seconds,usage,response,error)
           VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(assignment,number) DO UPDATE SET
               status=excluded.status, elapsed_seconds=excluded.elapsed_seconds,
               execution_seconds=excluded.execution_seconds, usage=excluded.usage,
               response=excluded.response, error=excluded.error
           WHERE attempts.status IN ('running','waiting')""",
        (attempt["id"], assignment, number, attempt.get("status", status), attempt["started"],
         attempt.get("seconds"), usage.get("execution_seconds"), json.dumps(usage),
         attempt.get("response") or attempt.get("result"), attempt.get("error")),
    )


def replay(job, args, stdin):
    """A lost acknowledgement can be retried only with the same complete receipt."""
    attempt = job["history"][-1]
    usage = attempt.get("usage", {})
    require(
        attempt["id"] == args.attempt and attempt.get("result")
        and args.paused == (job["status"] == "paused")
        and all(getattr(args, key) == usage.get(key)
                for key in ("agent", "model", "effort", "tokens", "execution_seconds"))
        and Path(attempt["result"]).read_bytes() == stdin.read().encode(),
        "stale or conflicting submission",
    )
    return tasks.report(job)
