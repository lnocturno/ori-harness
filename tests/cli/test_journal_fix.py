"""Repair accepted findings from private assignments in a disposable clone."""

import io
from pathlib import Path
from unittest.mock import patch

from ori import cli as ori_cli
from ori.agents import execution
from ori.common.git import CheckError, git
from ori.investigation import cli
from ori.journal import repair
from tests.cli.test_audit import NATIVE, OTHER, SECOND, TEST, InvestigationFixture, commit_series


class JournalFix(InvestigationFixture):
    def test_only_the_coordinator_can_start_or_continue_journal_repairs(self):
        with self.assertRaises(CheckError):
            ori_cli.parse_args(["audit", "fix", "plan"])
        self.journal(self.repo, "add", TEST, "--title", "Manual", text="Context")
        job = self.fix(*NATIVE)
        task = job["passes"]["A-1"]["task"]
        self.assertEqual(task["submit"][:5], ["ori", "journal", "fix", "submit", job["id"]])
        grant, = Path(task["workspace"]).parent.glob("*.grant")
        for action in (["run"], ["resume", job["id"]], task["submit"][3:] + ["--agent", "a"]):
            args = ori_cli.parse_args(["journal", "--assignment", str(grant), "fix", *action])
            with self.assertRaisesRegex(CheckError, "private journal"):
                cli.dispatch(self.repo, args, io.StringIO("invalid"))
        self.assertEqual(self.call("status", job["id"], fix=True), job)

    def test_freeze_linked_claims_and_reasons_from_all_sources_on_the_registered_base(self):
        self.accepted(TEST)
        self.git("commit", "-qm", "manual base", "--allow-empty")
        manual = self.git("rev-parse", "HEAD")
        self.journal(self.repo, "add", SECOND, "--title", "Manual", "--finding", "F-1",
                     "--reason", "Separate trace", "--evidence", "example", text="More evidence")
        self.entry("assess", "O-2", "confirmed", "--reason", "Reproduced",
                   "--evidence", "Checked fixture")
        self.git("commit", "-qm", "review base", "--allow-empty")
        reviewed = self.git("rev-parse", "HEAD")
        head = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "review head")
        mr = "https://git.example/app/-/merge_requests/9"
        self.journal(self.repo, "add", TEST, "--title", "Review", "--finding", "F-1",
                     "--mr", mr, "--thread", "d1", "--head", head, "--base", reviewed,
                     "--reason", "Deferred to the project", text="Related discussion")
        self.git("commit", "-qm", "advance", "--allow-empty")
        job = self.fix("app:F-1", *NATIVE)
        self.assertEqual(job["base"], self.git("rev-parse", "develop"))
        self.entry("assess", "O-1", "rejected", "--reason", "Incorrect first report")
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        row, = self.journal(work, "show")["items"]
        claims = row["observations"]
        self.assertEqual([o["source"] for o in claims], ["audit", "manual", "mr"])
        self.assertEqual([o["base"] for o in claims], [self.base, manual, reviewed])
        self.assertEqual(claims[2]["head"], head)
        self.assertEqual(claims[1]["description"], "More evidence")
        self.assertEqual(claims[1]["evidence"], "example")
        self.assertEqual(claims[1]["assessment"],
                         dict(reason="Reproduced", evidence="Checked fixture"))
        self.assertEqual((claims[2]["mr"], claims[2]["thread"]), (mr, "d1"))
        self.assertEqual(self.close(job)["findings"][0]["action"], "finding-changed")
        selected, = self.full_plan(fix=True)["known"]
        self.assertEqual(selected["observations"], claims[1:])
        job = self.fix("F-1", *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        listing, = self.journal(work, "list")["items"]
        self.assertEqual((listing["path"], listing["title"]), (SECOND, "Manual"))
        self.assertEqual(self.journal(work, "show", SECOND)["items"], [selected])

    def test_only_clean_private_base_can_supply_closure_evidence(self):
        self.journal(self.repo, "add", TEST, "--title", "Manual", text="Context")
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        grant, = work.parent.glob("*.grant")
        close = ("close", "F-1", "--reason", "Resolved")
        args = ori_cli.parse_args(["journal", "--assignment", str(grant), *close])
        with (
            patch.object(Path, "cwd", return_value=self.repo),
            self.assertRaisesRegex(CheckError, "assigned repository"),
        ):
            args.handler(args)
        (work / TEST).write_text("repair")
        self.assertIn("clean checkout", self.journal(work, *close, ok=False))
        head = commit_series(work, [TEST])
        self.assertIn("clean checkout", self.journal(work, *close, ok=False))
        done = self.submit(job, "Prepared")
        self.assertEqual(done["head"], head)
        self.assertEqual(done["findings"], [])
        self.assertEqual(len(self.findings()), 1)
        self.git("merge", "--ff-only", done["branch"])
        verified = self.close(self.fix(*NATIVE))
        self.assertEqual(verified["findings"][0]["action"], "close")
        closed, = self.findings("--closed")
        self.assertEqual(closed["history"][-1]["actor"]["base"], head)

    def test_collision_pins_the_prepared_tip_across_private_and_registered_changes(self):
        self.journal(self.repo, "add", TEST, "--title", "Manual", text="Context")
        job = self.fix("--branch", "topic", *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("requested")
        prepared = commit_series(work, [TEST])
        self.git("branch", "topic")
        with self.assertRaisesRegex(CheckError, "already exists"):
            self.submit(job, "Prepared")
        status = self.call("status", job["id"], fix=True)
        self.assertEqual(status["status"], "undelivered")
        self.assertEqual(status["prepared_head"], prepared)
        self.assertEqual(status["workspace"], str(work))
        self.assertNotIn("branch", status)
        (work / TEST).write_text("later work")
        git(work, "commit", "-qam", "unrelated")
        self.git("commit", "-qm", "advance", "--allow-empty")
        with patch.object(execution, "native_task", side_effect=AssertionError):
            done = self.call("resume", job["id"], "--branch", "free", fix=True)
            self.assertEqual(self.call("resume", job["id"], fix=True), done)
        self.assertEqual(self.git("rev-parse", "topic"), self.base)
        self.assertEqual(self.git("rev-parse", "free"), prepared)
        self.assertEqual(self.git("show", "free:" + TEST), "requested")
        self.assertEqual((Path(done["workspace"]) / TEST).read_text(), "later work")
        self.assertIn("registered base changed", " ".join(done["warnings"]))
        self.assertEqual(len(self.findings()), 1)

    def test_unrelated_private_head_is_retained_without_delivery(self):
        self.journal(self.repo, "add", TEST, "--title", "Manual", text="Context")
        job = self.fix("--branch", "topic", *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("unrelated")
        git(work, "commit", "-qam", "unrelated")
        with patch.object(repair.records, "record", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.submit(job, "Unfinished")
        git(work, "switch", "--detach", self.base)
        done = self.call("resume", job["id"], fix=True)
        self.assertNotIn("branch", done)
        self.assertFalse(self.git("branch", "--list", "topic"))
        self.assertEqual(Path(done["workspace"]), work)
        self.assertEqual(len(self.findings()), 1)

    def test_interrupted_pin_never_imports_a_newer_tip_or_writes_to_another_owner(self):
        self.journal(self.repo, "add", TEST, "--title", "Manual", text="Context")
        job = self.fix("--branch", "topic", *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("requested")
        prepared = commit_series(work, [TEST])
        with patch.object(repair, "save", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.submit(job, "Prepared")
        (work / TEST).write_text("later work")
        git(work, "commit", "-qam", "unrelated")
        self.git("remote", "add", "origin", "https://git.example/another/repo")
        with self.assertRaisesRegex(ValueError, "another repository"):
            self.call("resume", job["id"], fix=True)
        self.assertFalse(self.git("branch", "--list", "topic"))
        self.git("remote", "remove", "origin")
        done = self.call("resume", job["id"], fix=True)
        self.assertEqual(self.git("rev-parse", "topic"), prepared)
        self.assertEqual(done["workspace"], str(work))

    def test_confirmed_path_outside_a_submodule_remains_editable(self):
        self.accepted(TEST)
        self.journal(self.repo, "add", OTHER, "--title", "Current", "--finding", "F-1",
                     "--reason", "Same cause", text="Still present")
        self.entry("assess", "O-1", "rejected", "--reason", "Unrelated")
        self.git("rm", "-r", "app/parser")
        self.git("update-index", "--add", "--cacheinfo", "160000", self.base, "app/parser")
        self.git("commit", "-qm", "move component to submodule")
        plan = self.full_plan("F-1", fix=True)
        self.assertEqual(plan["context_only"], [])
        self.assertEqual(plan["targets"], [OTHER])
