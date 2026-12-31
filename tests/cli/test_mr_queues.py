"""Exercise monitoring chats sharing registered GitLab and GitHub queues offline."""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ori import cli as ori_cli
from ori.common.git import CheckError, git
from ori.journal import database
from ori.mr import state
from ori.project import registry
from tests.cli.test_mr_github import VIEWER, Fixture
from tests.cli.test_mr_monitor import FakeGitLab
from tests.fixture_projects import bind_fixture, fixture


class RegisteredQueuesTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.home / "cache"),
                                     XDG_STATE_HOME=str(self.home)))
        self.config = self.home / "ori-harness/config.toml"
        self.config.parent.mkdir()
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home)))
        self.apis = {}
        for name in ("app", "lib", "sdk"):
            repo = self.home / name
            git(self.home, "init", "-q", str(repo))
            bind_fixture(repo, name)
            project = fixture(name)
            for marker in project.required_files:
                file = repo / marker
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            for module in project.required_submodules:
                git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1'*40},{module}")
            api = FakeGitLab()
            api.repo = repo
            api.project = f"team/{name}"
            api.scope = f"host/{name}/1"
            api.add(1, target_branch=project.base_branch, author={"id": api.user_id})
            self.apis[repo] = api
        self.forge = self.enterContext(patch("ori.mr.forge.bind.GitLab",
                                             side_effect=lambda repo, **kw: self.apis[repo]))
        self.app, self.library, self.kit = self.apis.values()
        self.config.write_text(f"""
[projects.app]
repository = "{self.app.repo}"
review = "all"
review_existing = true
[projects.lib]
repository = "{self.library.repo}"
review = "all"
review_existing = true
[projects.offline]
repository = "/missing"
""")

    def cli(self, *args, table=False, status="PASS"):
        group = "monitor" if args[0] in {"scan", "next", "release"} else "review"
        argv = ["mr", group, *args]
        if not table:
            argv.append("--json")
        with (patch.object(sys, "stdout", io.StringIO()) as out,
              patch.object(sys, "stderr", io.StringIO()) as err):
            code = ori_cli.main(argv)
        self.assertEqual(code, {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[status], out.getvalue())
        if table:
            return out.getvalue(), err.getvalue()
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], status)
        return result

    def issue(self, iid, *args):
        batch = self.cli("tasks", iid, *args)
        return {task["slot"]: task["attempt"] for task in batch["tasks"]}

    def test_status_separates_same_iid_and_preserves_initial_scan(self):
        self.app.add(2, draft=True)
        status = self.cli("status")
        self.assertFalse(any(g["errors"] for g in status["projects"]))
        self.assertEqual([(g["name"], r["iid"]) for g in status["projects"]
                          for r in g["merge_requests"]],
                         [("app", 1), ("lib", 1)])
        table, errors = self.cli("status", table=True)
        self.assertEqual(errors, "")
        self.assertRegex(table, r"Project\s+Author\s+MR\s+Age\s+Status\s+Open\s+Rounds\s+"
                                r"(?:Code|Cod|Checks)")
        self.assertEqual(table.count("!1"), 2)
        self.assertFalse((self.home / "ori/projects").exists())

    def test_review_order_and_group_labels_do_not_depend_on_the_active_claim(self):
        older = "2026-01-02T03:00:00+03:00"
        newer = "2026-01-02T01:00:00Z"
        author = dict(id=3, username="alice")
        self.app.items[1].update(author=dict(id=2, username="Bob"), created_at=older)
        for iid, created in ((2, newer), (8, older), (6, older), (5, None)):
            self.app.add(iid, author=author, created_at=created)
        self.library.items[1]["author"] = dict(id=2, username="Bob")
        for active in (False, True):
            if active:
                self.cli("start", "1", "--repo", str(self.app.repo))
            app, lib = self.cli("status")["projects"]
            self.assertEqual([r["iid"] for r in app["merge_requests"]], [6, 8, 2, 5, 1])
            self.assertEqual(lib["name"], "lib")
            output, _ = self.cli("status", table=True)
            lines = [line.split() for line in output.splitlines() if "!" in line]
            self.assertEqual([next(c for c in line if c.startswith("!")) for line in lines],
                             ["!6", "!8", "!2", "!5", "!1", "!1"])
            self.assertEqual(lines[0][:3], ["app", "alice", "!6"])
            self.assertEqual(lines[3][:4], ["!5", "—", "◷", "Pending"])
            self.assertEqual(lines[-2][:2], ["Bob", "!1"])
            self.assertEqual(lines[-1][:3], ["lib", "Bob", "!1"])
            self.assertEqual(output.count("alice"), 1)
            self.assertFalse(output.split("lib ", 1)[0].splitlines()[-1].strip())

    def test_watch_never_polls_the_forge_after_initial_refresh(self):
        with patch("ori.mr.status.time.sleep", side_effect=[None, KeyboardInterrupt]):
            with patch.object(sys, "stdout", io.StringIO()) as out:
                code = ori_cli.main(["mr", "review", "status", "--json", "--watch", "--refresh"])
        self.assertEqual(code, 0)
        first, second = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(first["status"], "PASS")
        self.assertEqual(second["status"], "PASS")
        self.assertEqual(self.forge.call_count, 2)
        self.assertFalse((self.home / "ori/projects").exists())

    def test_mixed_queue_honors_driver_opt_in_and_project_policy(self):
        repo = self.home / "fork"
        git(self.home, "init", "-q", str(repo))
        bind_fixture(repo, "driver")
        for marker in fixture("driver").required_files:
            path = repo / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        api = Fixture(repo)
        registry = self.config.read_text() + f"""
[projects.driver]
repository = "{repo}"
"""
        with patch("ori.mr.forge.bind.GitHub", return_value=api) as github:
            self.config.write_text(registry)
            self.cli("status")
            self.assertEqual(self.cli("next", "--all")["project_name"], "app")
            self.assertEqual(self.cli("next", "--all")["project_name"], "lib")
            idle = self.cli("next", "--all", "--include-own", "--review-existing")
            self.assertEqual(idle["reason"], "no_work")
            github.assert_not_called()

            self.config.write_text(registry + """
review = "others"
review_existing = false
""")
            status = self.cli("status")
            github.assert_called_once_with(repo, "example/driver", inventory=True)
            self.assertFalse(any(g["errors"] for g in status["projects"]))
            self.assertEqual([r["reference"] for g in status["projects"]
                              for r in g["merge_requests"]],
                             ["!1", "!1", "#1"])
            driver = status["projects"][-1]
            self.assertEqual((driver["review_language"], driver["report_language"]), ("en", "ru"))
            self.assertFalse(self.cli("next", "--all")["claimed"])
            api.pr["user"] = VIEWER
            self.assertFalse(self.cli("next", "--all", "--review-existing")["claimed"])
            claim = self.cli("next", "--all", "--include-own", "--review-existing")
            self.assertTrue(claim["claimed"])
            self.assertEqual(claim["review_language"], "en")
            self.assertEqual(claim["report_language"], "ru")
            self.assertEqual(claim["allowed_attributions"], ["introduced", "worsened"])
            self.assertEqual(claim["version"]["head"], "head")
            self.assertTrue(claim["guide"].endswith("/fixtures/driver/review.md"))
            self.assertFalse(api.writes)

    def test_workstation_language_applies_to_queue_and_claim(self):
        self.config.write_text('report_language = "ru"\n' + self.config.read_text())
        status = self.cli("status")
        for row in status["projects"]:
            self.assertEqual(row["report_language"], "ru")
        claim = self.cli("next", "--all")
        self.assertEqual(claim["report_language"], "ru")

    def test_three_queues_follow_the_claimed_projects_kernel_policy(self):
        with self.config.open("a") as stream:
            stream.write(f'[projects.sdk]\nrepository = "{self.kit.repo}"\n'
                         'review = "all"\nreview_existing = true\n')
        api = Fixture(self.kit.repo, "example/sdk")
        self.enterContext(patch("ori.mr.forge.bind.GitHub", return_value=api))
        status = self.cli("status")
        self.assertFalse(any(g["errors"] for g in status["projects"]))
        policies = {"app": True, "lib": True, "sdk": False}
        self.assertEqual({p["name"]: p["kernel_review"] for p in status["projects"]},
                         policies)
        cursor = []
        for name, enabled in policies.items():
            claim = self.cli("next", "--all", "--worker", "review-1", *cursor)
            self.assertEqual((claim["project_name"], claim["iid"]), (name, 1))
            self.assertIs(claim["kernel_review"], enabled)
            cursor = ["--cursor", claim["cursor"]]

        repo = ("--repo", str(self.kit.repo))
        token = claim["token"]
        self.assertIs(self.cli("show", "1", *repo)["kernel_review"], False)
        with patch("ori.mr.review.passes.changed_files",
                   return_value=[("driver.py", "driver.py")]) as changes:
            self.cli("plan-passes", "1", "kernel", "--token", token, *repo, status="FAIL")
            changes.assert_not_called()
            plan = self.cli("plan-passes", "1", "standard", "--token", token, *repo)
        self.assertEqual(plan["required"], ["code", "tests"])
        self.assertEqual(plan["ready_roles"], ["code", "tests"])
        attempts = self.issue("1", "--token", token, *repo)
        for role in ("code", "tests"):
            paths = plan["assigned_paths"][role]
            report = json.dumps(dict(ids=[], coverage=dict(reviewed=paths)))
            with patch.object(sys, "stdin", io.StringIO(report)):
                result = self.cli("record-pass", "1", attempts[role], role, "--token", token, *repo)
        self.assertEqual(result["next_action"], "reconcile")
        self.cli("release", "1", token, *repo)
        resumed = self.cli("start", "1", *repo)
        self.assertIs(resumed["kernel_review"], False)
        self.assertEqual(resumed["next_action"], "reconcile")

    def test_parallel_next_all_claims_the_same_iid_in_different_projects(self):
        waiting = threading.Event()
        resume = threading.Event()
        discussions = self.app.discussions

        def delayed(iid):
            waiting.set()
            self.assertTrue(resume.wait(timeout=10))
            return discussions(iid)

        # Nest the CLI captures while the first poll holds the App MR lock.
        with (patch.object(self.app, "discussions", side_effect=delayed),
              ThreadPoolExecutor(1) as pool):
            first = pool.submit(self.cli, "next", "--all", "--worker", "review-1")
            try:
                self.assertTrue(waiting.wait(timeout=10))
                library = self.cli("next", "--all", "--worker", "review-2")
            finally:
                resume.set()
            app = first.result()

        for claim, project, worker in ((app, "app", "review-1"),
                                       (library, "lib", "review-2")):
            self.assertEqual(claim["errors"], [])
            self.assertTrue(claim["claimed"])
            self.assertEqual((claim["project_name"], claim["iid"]), (project, 1))
            self.assertEqual(claim["review_plan"]["worker"], worker)
        self.assertNotEqual(app["token"], library["token"])
        self.assertEqual(self.cli("next", "--all", "--worker", "third")["reason"], "no_work")

    def test_rotation_release_and_skips_are_scoped_to_project_and_poll(self):
        self.app.add(2)
        cursor = []
        for name, iid in (("app", 1), ("lib", 1), ("app", 2)):
            result = self.cli("next", "--all", "--worker", "only", *cursor)
            self.assertTrue(result["claimed"])
            self.assertEqual(result["project_name"], name)
            self.assertEqual(result["project"], f"team/{name}")
            self.assertEqual(result["repository"], str(self.home / name))
            self.assertEqual(result["iid"], iid)
            self.assertTrue(result["guide"].endswith(f"/fixtures/{name}/review.md"))
            self.assertEqual(result["review_plan"]["worker"], "only")
            released = self.cli("release", str(iid), result["token"],
                                "--repo", result["repository"])
            self.assertTrue(released["released"])
            cursor = ["--cursor", result["cursor"]]
        self.assertEqual(self.cli("next", "--all", *cursor)["reason"], "no_work")
        self.assertEqual(self.cli("next", "--all")["iid"], 1)

    def test_failed_pass_does_not_repeat_until_the_next_poll(self):
        first = self.cli("next", "--all")
        repo = ("--repo", first["repository"])
        token = first["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("app.c", "app.c")]):
            self.cli("plan-passes", "1", "standard", "--token", token, *repo)
        attempts = self.issue("1", "--token", token, *repo)
        # A failed report leaves its role pending. A sibling can still finish.
        with patch.object(sys, "stdin", io.StringIO('{"findings":[]}')):
            self.cli("record-pass", "1", attempts["tests"], "tester", "--token", token,
                     *repo, status="FAIL")
        report = json.dumps(dict(ids=[], coverage=dict(reviewed=["app.c"])))
        with patch.object(sys, "stdin", io.StringIO(report)):
            self.cli("record-pass", "1", attempts["code"], "prod", "--token", token, *repo)
        self.assertTrue(self.cli("release", "1", token, *repo)["released"])

        other = self.cli("next", "--all", "--cursor", first["cursor"])
        self.assertEqual((other["project_name"], other["iid"]), ("lib", 1))
        self.cli("release", "1", other["token"], "--repo", other["repository"])
        self.assertEqual(self.cli("next", "--all", "--cursor", other["cursor"])["reason"],
                         "no_work")

        resumed = self.cli("next", "--all")
        self.assertEqual((resumed["project_name"], resumed["iid"]), ("app", 1))
        self.assertEqual(resumed["completed_roles"], ["code"])
        self.assertEqual(resumed["ready_roles"], ["tests"])
        self.assertNotEqual(resumed["token"], token)

    def test_retry_queues_only_skipped_paths_for_the_current_revision(self):
        repo = ("--repo", str(self.app.repo))
        start = self.cli("start", "1", *repo)
        args = ("--token", start["token"], *repo)
        paths = [("a.c", "a.c"), ("b.c", "b.c")]
        with patch("ori.mr.review.passes.changed_files", return_value=paths):
            self.cli("plan-passes", "1", "standard", *args)
        issued = self.issue("1", *args)

        def record(slot, **coverage):
            report = dict(ids=[], coverage=coverage)
            with patch.object(sys, "stdin", io.StringIO(json.dumps(report))):
                return self.cli("record-pass", "1", issued[slot], slot, *args)

        record("code", reviewed=["a.c"], skipped={"b.c": "missing context"})
        record("tests", reviewed=[])
        self.cli("retry", "1", *repo, status="FAIL")
        self.cli("complete", "1", "20", "--threads-at", start["threads_at"], *args)
        revision = self.app.items[1]["version"]
        revision["id"] = 21
        self.cli("retry", "1", *repo, status="FAIL")
        revision["id"] = 20
        queued = self.cli("retry", "1", *repo)
        self.assertTrue(queued["queued"])
        self.assertNotIn("token", queued)
        start = self.cli("start", "1", *repo)
        args = ("--token", start["token"], *repo)
        self.assertEqual(start["ready_roles"], ["code"])
        self.assertEqual(start["review_plan"]["passes"]["assigned_paths"]["code"], ["b.c"])
        issued = self.issue("1", *args)
        for _ in range(2):
            self.assertEqual(record("code", reviewed=["b.c"])["file_coverage"]["reviewed"], 2)
        with state.reader("app") as db:
            response, = db.execute(
                "SELECT response FROM attempts WHERE id=?", (issued["code"],)
            ).fetchone()
        self.assertEqual(json.loads(response)["coverage"]["reviewed"], ["b.c"])
        result = self.cli("complete", "1", "20", "--threads-at", start["threads_at"], *args)
        self.assertEqual(result["outcome"], "clean")

    def test_retry_only_the_interrupted_production_reviewer(self):
        repo = ("--repo", str(self.app.repo))
        self.app.add(2)
        for iid, stopped, reports in (("1", "kernel", ("tests", "code")),
                                      ("2", "code", ("kernel", "tests"))):
            with self.subTest(stopped=stopped):
                claim = self.cli("start", iid, *repo)
                args = ("--token", claim["token"], *repo)
                with patch("ori.mr.review.passes.changed_files", return_value=[("a.c", "a.c")]):
                    plan = self.cli("plan-passes", iid, "kernel", *args)
                attempts = self.issue(iid, *args)

                def submit(payload, command, *params, status="PASS"):
                    with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
                        return self.cli(command, iid, *params, *args, status=status)

                def record(role):
                    paths = plan["assigned_paths"][role]
                    report = dict(ids=[], coverage=dict(reviewed=paths))
                    return submit(report, "record-pass", attempts[role], role)

                record(reports[0])
                self.cli("interrupt", iid, attempts[reports[0]], *args, status="FAIL")
                self.assertEqual(record(reports[1])["next_action"], "wait")
                stopped_step = self.cli("interrupt", iid, attempts[stopped], *args)
                self.assertEqual(stopped_step["waived_roles"], [])
                self.assertEqual(stopped_step["next_action"], "stop")
                self.cli("complete", iid, "20", "--threads-at", claim["threads_at"],
                         *args, status="FAIL")
                self.cli("release", iid, claim["token"], *repo)
                resumed = self.cli("start", iid, *repo)
                self.assertEqual(resumed["ready_roles"], [stopped])
                args = ("--token", resumed["token"], *repo)
                attempts = self.issue(iid, *args)
                result = record(stopped)
                self.assertEqual(result["next_action"], "reconcile")
                self.assertEqual(result["pending_roles"], [])
                self.assertEqual(result["waived_roles"], [])
                self.assertIn(stopped, result["completed_roles"])
                self.cli("complete", iid, "20", "--threads-at", resumed["threads_at"], *args)
                self.assertFalse(self.cli("start", iid, *repo)["claimed"])

    def test_queue_failure_stays_with_its_clone(self):
        with patch.object(self.app, "list_open", side_effect=OSError("offline")):
            result = self.cli("next", "--all")
            self.assertEqual(result["project_name"], "lib")
            self.assertTrue(result["claimed"] and result["token"])
            self.assertEqual(result["errors"][0]["repository"], str(self.app.repo))
            end = self.cli("next", "--all", "--cursor", result["cursor"])
            self.assertEqual(end["reason"], "no_work")
            status = self.cli("status", status="INCOMPLETE")
            app, lib = status["projects"]
            self.assertEqual((app["name"], app["errors"]), ("app", ["offline"]))
            self.assertEqual((lib["name"], lib["merge_requests"][0]["iid"]), ("lib", 1))
            table, errors = self.cli("status", table=True, status="INCOMPLETE")
            self.assertIn("lib", table)
            self.assertIn("app  offline", table)
            self.assertFalse(errors)
            idle = self.cli("next", "--all", status="INCOMPLETE")
            self.assertFalse(idle["claimed"])
            self.assertEqual(idle["reason"], "incomplete_scan")

    def test_incomplete_checkpoint_does_not_hide_another_queue(self):
        with state.writer("app") as db, db:
            db.execute("INSERT INTO checkpoints VALUES (?, 1, 'reviewed', '{}')",
                       (self.app.scope,))
        app, lib = self.cli("status", status="INCOMPLETE")["projects"]
        self.assertIn("invalid review checkpoint", app["errors"][0])
        self.assertEqual(lib["merge_requests"][0]["iid"], 1)

    def test_corrupt_claim_does_not_hide_another_queue(self):
        self.cli("next", "--all")
        with state.reader("app") as db:
            plan = state.ReviewJournal(db, self.app.scope).current_claim(1)[1]
        for broken in ("{", '{"action":"full_review"}', json.dumps(dict(plan, passes={})),
                       json.dumps(dict(plan, passes={"results": []})),
                       json.dumps(dict(plan, passes={"results": {}})),
                       json.dumps(dict(plan, passes=dict(results={}, required=[],
                                                        interruptions=[])))):
            with state.writer("app") as db, db:
                db.execute("UPDATE claims SET plan=?", (broken,))
            app, lib = self.cli("status", status="INCOMPLETE")["projects"]
            self.assertIn("invalid review claim", app["errors"][0])
            self.assertEqual(lib["merge_requests"][0]["iid"], 1)

    def test_direct_review_rejects_a_replaced_checkout_before_opening_the_journal(self):
        repo = self.app.repo
        git(repo, "remote", "add", "origin", "https://git.example/team/app")
        registry.register("app", repo, "develop")
        git(repo, "remote", "set-url", "origin", "https://git.example/another/repo")
        for args in (("scan", "--project", "app"), ("start", "1", "--repo", str(repo))):
            result = self.cli(*args, status="FAIL")
            self.assertIn("another repository", result["errors"][0])
            self.assertFalse(database.path("app").exists())

    def test_writes_across_projects_share_the_remote_request_lock(self):
        @state.mr_write
        def enter(review, iid, action):
            return action()

        with state.writer("app") as first, state.writer("lib") as second:
            self.app.state = state.ReviewJournal(first, self.app.scope)
            self.library.scope = self.app.scope
            self.library.state = state.ReviewJournal(second, self.library.scope)

            def try_other_project():
                return enter(self.library, 1, lambda: True, skip_locked=True)

            self.assertIsNone(enter(self.app, 1, try_other_project))
            self.assertTrue(enter(self.app, 2, try_other_project))
            self.assertTrue(try_other_project())

    def test_one_unreadable_project_does_not_hide_another_queue(self):
        self.cli("next", "--all")
        file = database.path("app")
        file.write_bytes(b"damaged")
        result = self.cli("status", status="INCOMPLETE")
        app, lib = result["projects"]
        self.assertTrue(app["errors"])
        self.assertFalse(app["merge_requests"])
        self.assertEqual(lib["merge_requests"][0]["iid"], 1)
        claimed = self.cli("next", "--all")
        self.assertEqual(claimed["project_name"], "lib")
        self.assertEqual(claimed["errors"][0]["project_name"], "app")
        self.assertEqual(file.read_bytes(), b"damaged")

    def test_project_selection_cannot_be_overridden_by_a_database_argument(self):
        with self.assertRaises(CheckError):
            ori_cli.parse_args(["mr", "monitor", "next", "--all", "--database", "other"])

    def test_default_journal_finds_an_existing_claim(self):
        claim = self.cli("next", "--all", "--worker", "owner")
        result = self.cli("status", "--project", "app")
        row, = result["projects"][0]["merge_requests"]
        self.assertEqual(row["review"]["state"], "running")
        self.assertNotIn(claim["token"], json.dumps(result))
        self.assertNotIn("owner", json.dumps(result))

    def test_bad_binding_is_reported_before_network_and_does_not_hide_other_work(self):
        self.config.write_text(self.config.read_text().replace(
            str(self.app.repo), str(self.library.repo)))
        result = self.cli("next", "--all")
        self.forge.assert_called_once_with(self.library.repo, inventory=False)
        self.assertEqual(result["project_name"], "lib")
        self.assertIn("expected 'app'", result["errors"][0]["error"])

    def test_status_requires_a_registered_project_for_details(self):
        for args in (("1",), ("--project", "app", "0"), ("--project", "offline"),
                     ("--all",), ("--repo", str(self.app.repo))):
            self.cli("status", *args, status="FAIL")
        self.forge.assert_not_called()

    def test_baseline_and_own_mrs_are_opt_in(self):
        self.config.write_text(
            f'[projects.app]\nrepository = "{self.app.repo}"\nreview = "others"\n'
        )
        self.app.add(2)
        self.assertEqual(self.cli("next", "--all")["reason"], "no_work")
        self.assertEqual(self.cli("next", "--all", "--review-existing")["iid"], 2)
        self.assertEqual(self.cli("next", "--all", "--include-own")["iid"], 1)

    def test_reject_ambiguous_selection_before_claim(self):
        for args in (("next", "--repo", str(self.app.repo), "--all"),
                     ("next", "--all", "--skip-iid", "1"),
                     ("next", "--cursor", "app:1"),
                     ("next", "--all", "--cursor", "other:1")):
            with self.subTest(args=args):
                self.cli(*args, status="FAIL")
        self.forge.assert_not_called()

    def test_coordinator_procedures_stay_out_of_reviewer_assignments(self):
        repo = ("--repo", str(self.library.repo))
        preview = self.cli("show", "1", *repo)
        claim = self.cli("start", "1", *repo)
        expected = dict(agent_type="ori_personal_reviewer", fork_turns="none",
                        model="gpt-6.3-astra", reasoning_effort="xhigh")
        self.assertEqual(preview["reviewer"], expected)
        guide = Path(preview["guide"])
        coordinator = guide.with_name("review-coordinator.md")
        self.assertEqual(preview["coordinator_guide"], str(coordinator))
        self.assertEqual(claim["coordinator_guide"], str(coordinator))
        args = ("--token", claim["token"], *repo)
        with patch("ori.mr.review.passes.changed_files", return_value=[("lib.c", "lib.c")]):
            self.cli("plan-passes", "1", "standard", *args)
        tasks = self.cli("tasks", "1", *args)["tasks"]
        self.assertEqual(len(tasks), 2)
        for task in tasks:
            text = Path(task["prompt"]).read_text()
            self.assertEqual({key: task["dispatch"][key] for key in expected}, expected)
            self.assertTrue(text.startswith(guide.read_text().strip()))
            assignment = task["dispatch"]["message"] + "\n" + text
            self.assertNotIn(str(coordinator), assignment)
            self.assertNotIn(coordinator.read_text().strip(), assignment)

    def test_only_requested_extra_reviewer_uses_the_cli_executor(self):
        repo = ("--repo", str(self.library.repo))
        token = self.cli("start", "1", *repo)["token"]
        args = ("--token", token, *repo)
        with (patch("ori.mr.review.passes.changed_files", return_value=[("lib.c", "lib.c")]),
              patch("ori.agents.kimi.cli.latest_model", return_value="kimi-code/k2")):
            self.cli("plan-passes", "1", "standard", "--extra-reviewer", "delta=kimi",
                     *args, status="FAIL")
            self.cli("plan-passes", "1", "standard", "--extra-reviewer", "code=kimi", *args)
        batch = self.cli("tasks", "1", *args)["tasks"]
        extra, = [t for t in batch if t["executor"] == "kimi"]
        self.assertNotIn("dispatch", extra)
        self.assertEqual(sum("dispatch" in t for t in batch), 2)
        report = json.dumps(dict(ids=[], coverage=dict(reviewed=["lib.c"])))
        usage = dict(model="kimi-code/k2", effort="high", session="session_kimi")
        with patch("ori.agents.execution.invoke", return_value=(report, usage)) as invoke:
            step = self.cli("tasks", "1", "--run", extra["attempt"], *args)
            self.assertEqual(step["completed_roles"], ["code2"])
            self.assertEqual(step["next_action"], "wait")
            self.cli("tasks", "1", "--run", extra["attempt"], *args, status="FAIL")
            invoke.assert_called_once()
            settings = invoke.call_args.args[-1]
            self.assertEqual(settings["model"], usage["model"])
            self.assertEqual(settings["review_repository"], str(self.library.repo))
            prompt = invoke.call_args.args[1]
            self.assertIn("AGENTS.md", prompt)
            self.assertIn("pinned base and head Git objects", prompt)
            self.assertIn("static review only", prompt)
            self.assertIn("run tests", prompt)
            self.assertTrue(settings["read_only"])

    def test_reacquire_keeps_review_inputs_but_a_fresh_plan_starts_clean(self):
        repo = ("--repo", str(self.library.repo))
        first = self.cli("start", "1", *repo)
        token = first["token"]
        profiles = self.config.with_name("execution.toml")
        profiles.write_text('[review]\nmodel = "selected"\neffort = "high"\n')
        with patch("ori.mr.review.passes.changed_files", return_value=[("lib.c", "lib.c")]):
            self.cli("plan-passes", "1", "standard", "--token", token, *repo)
        inputs = dict(instructions="Check reads.\nReport only regressions.",
                      intent="Read the stored format.")
        with patch.object(sys, "stdin", io.StringIO(json.dumps(inputs))):
            self.cli("tasks", "1", "--input-stdin", "--token", token, *repo)
        self.cli("release", "1", token, *repo)
        profiles.write_text('[review]\nmodel = "other"\n')
        resumed = self.cli("start", "1", *repo)
        self.assertNotEqual(token, resumed["token"])
        self.assertEqual(resumed["review_plan"]["brief"], inputs)
        tasks = self.cli("tasks", "1", "--token", resumed["token"], *repo)
        for task in tasks["tasks"]:
            text = Path(task["prompt"]).read_text()
            self.assertIn(Path(first["guide"]).read_text().strip(), text)
            self.assertEqual(task["dispatch"]["model"], "selected")
            self.assertEqual(task["dispatch"]["reasoning_effort"], "high")
            self.assertIn(inputs["instructions"], text)
            self.assertIn(inputs["intent"], text)
            self.assertNotIn(token, text)
            self.assertNotIn(resumed["token"], text)
        self.cli("release", "1", resumed["token"], *repo)
        again = self.cli("start", "1", "--again", "--version", str(first["version"]["id"]), *repo)
        self.assertNotIn("brief", again["review_plan"])

    def test_role_files_and_journal_snapshots_are_bound_to_the_claim(self):
        repo = ("--repo", str(self.app.repo))
        thread = dict(id="old", status="resolved", notes=[
            dict(id=1, author=dict(id=2), body="private explanation")
        ])
        self.app.items[1]["discussions"] = [thread]
        token = self.cli("start", "1", *repo)["token"]
        args = ("--token", token, *repo)
        paths = ["prod.c", "tests/check.c", "mixed.c"]
        with patch("ori.mr.review.passes.changed_files", return_value=[(p, p) for p in paths]):
            preview = self.cli("plan-passes", "1", "kernel", *args)
        self.assertEqual(preview["assigned_paths"]["tests"], ["tests/check.c"])
        info = dict(instructions="Only regressions.", shared=["mixed.c"])
        with patch.object(sys, "stdin", io.StringIO(json.dumps(info))):
            result = self.cli("tasks", "1", "--input-stdin", *args)
        self.assertEqual(result["assigned_paths"]["kernel"], ["prod.c", "mixed.c"])
        self.assertEqual(result["assigned_paths"]["tests"], ["tests/check.c", "mixed.c"])
        self.assertEqual(result["assigned_paths"]["code"], result["assigned_paths"]["kernel"])
        self.assertCountEqual([t["role"] for t in result["tasks"]], ["code", "tests", "kernel"])
        for task in result["tasks"]:
            message = task["dispatch"]["message"]
            self.assertIn("app !1", message)
            self.assertIn(task["role"], message)
            self.assertIn(task["prompt"], message)
            self.assertNotIn(token, message)
            text = Path(task["prompt"]).read_text()
            self.assertTrue(text.startswith("# app review fixture\n\n## Your responsibility"))
            self.assertEqual(text.count("app review fixture"), 1)
            self.assertNotIn("known", json.loads(text.split("## Review evidence\n\n")[1]
                                                  .split("\n\n## Expected report")[0]))
            self.assertIn("Only regressions.", text)
            self.assertNotIn("private explanation", text)
            self.assertNotIn(token, text)
            self.assertEqual("review-core.md" in text, task["role"] == "kernel")
            self.assertEqual(task["dispatch"]["fork_turns"], "none")
        invalid = dict(ids=[], coverage=dict(reviewed=["prod.c"]))
        with patch.object(sys, "stdin", io.StringIO(json.dumps(invalid))):
            self.cli("record-pass", "1", result["tasks"][0]["attempt"], "a", *args,
                     status="FAIL")
        self.assertEqual(self.cli("tasks", "1", *args)["next_action"], "wait")
        thread["status"] = "open"
        updated = self.cli("tasks", "1", *args)

        def assignment(issued):
            text = Path(issued["tasks"][0]["prompt"]).read_text()
            data = json.loads(text.split("## Review evidence\n\n")[1].split("\n\n## Expected")[0])
            return data["assignment_file"]

        def lookup(path, expected=0):
            with patch.object(sys, "stdout", io.StringIO()) as out:
                code = ori_cli.main(["journal", "--assignment", path,
                                     "show", "T-old", "--json"])
            self.assertEqual(code, expected, out.getvalue())
            return json.loads(out.getvalue())

        original = assignment(result)
        self.assertEqual(lookup(original)["items"][0]["discussion"]["status"], "resolved")
        self.assertEqual(updated["tasks"], result["tasks"])
        discussion = lookup(assignment(updated))["items"][0]["discussion"]
        self.assertEqual(discussion["status"], "resolved")
        self.cli("release", "1", token, *repo)
        self.assertEqual(lookup(original, 2)["status"], "BLOCKED")
        self.assertFalse(any(Path(t["prompt"]).exists() for t in result["tasks"]))
