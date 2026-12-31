"""Exercise browser status requests with an isolated local monitor."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ori.check import telemetry
from ori.check.hosts import Config, Host
from ori.gui import lan, pairing, workspace
from ori.gui.cli import Handler
from ori.investigation.workspace import read, save
from ori.journal import database, query
from ori.journal import store as journal
from ori.mr import inventory, state
from ori.mr.dispatcher import store
from ori.mr.review.plan import FILE_INTERRUPTION_LIMIT
from ori.project.registry import LocalProject
from tests.cli import test_audit as audit
from tests.cli.test_mr_monitor import FakeGitLab
from tests.fixture_projects import fixture


class WorkspaceTest(audit.InvestigationFixture):
    def test_project_diagnostics_must_match_the_registered_checkout_and_policy(self):
        (self.repo / "app/Makefile").touch()
        self.git("add", "app/Makefile")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},app/lib")
        self.git("commit", "-qm", "Complete the app checkout")
        self.git("branch", "stable")
        self.git("commit", "--allow-empty", "-qm", "Advance develop")
        tip = self.git("rev-parse", "develop")
        health = dict(repository=str(self.repo), ref="develop", revision=tip, status="READY",
                      forge=fixture("app").forge, adapter_digest=fixture("app").adapter.digest,
                      capabilities=list(reversed(fixture("app").capabilities)),
                      review="off", review_existing=False, autofix=False,
                      readiness={"check": "READY"}, issues=[dict(stage="checkout")])
        for phone in (False, True):
            for other in (dict(health, ref="stable", revision=self.git("rev-parse", "stable")),
                          dict(health, repository=str(self.home / "other")),
                          dict(health, autofix=True), dict(health, review="all"),
                          dict(health, review_existing=True), dict(health, forge="github"),
                          dict(health, capabilities=["review"])):
                diagnostic = dict(projects={"app": other})
                with patch.object(workspace, "installed", return_value=diagnostic):
                    result = workspace.projects(phone)
                self.assertTrue(result["incomplete"])
                row, = result["rows"]
                self.assertEqual((row["ref"], row["state"]), ("develop", "UNKNOWN"))
                self.assertIsNone(row["revision"])
                self.assertEqual(row["readiness"], {})
                self.assertEqual(row["issues"], [])
            with patch.object(workspace, "installed", return_value=dict(projects={"app": health})):
                refreshed = workspace.projects(phone)
            self.assertFalse(refreshed["incomplete"])
            row, = refreshed["rows"]
            self.assertEqual((row["state"], row["revision"]), ("READY", tip))
            self.assertEqual(row["readiness"], health["readiness"])

        # Only the serving worktree requires an additional tool.
        adapter = shutil.copytree(fixture("app").directory, self.home / "adapter")
        self.git("config", "harness.projectDir", str(adapter))
        with (adapter / "project.toml").open("a") as manifest:
            manifest.write('\n[setup]\ntools = ["missing-app-tool"]\n')
        with patch.object(workspace, "installed", return_value=dict(projects={"app": health})):
            result = workspace.projects(phone=False)
        self.assertTrue(result["incomplete"])
        row, = result["rows"]
        self.assertEqual((row["state"], row["readiness"]), ("UNKNOWN", {}))

    def test_completed_triage_without_a_journal_stays_visible_alongside_the_audit(self):
        run = self.seed(audit.TEST)
        triage = self.triage("--run", run["id"])
        done = self.submit(triage, self.decisions(triage, "confirmed"))
        self.assertEqual(done["status"], "completed")
        journal = database.path("app")
        journal.unlink()
        for empty in (False, True):
            with self.subTest(empty=empty):
                if empty:
                    journal.touch()
                result = workspace.read("/workspace/jobs", phone=False)
                self.assertFalse(result["incomplete"])
                rows = {r["kind"]: r for r in result["rows"]}
                self.assertEqual(rows["Audit"]["id"], run["id"])
                self.assertEqual(rows["Triage"]["id"], triage["id"])
                self.assertEqual(rows["Triage"]["status"], "pending")
                status = self.call("status", triage["id"], kind="triage")
                self.assertIn("restore the original project journal", status["error"])
                self.assertEqual(journal.exists(), empty)

    def test_jobs_isolates_damaged_plans_from_other_projects(self):
        run = self.seed(audit.TEST)
        triage = self.triage("--run", run["id"])
        damaged = database.path("other").parent / "runs/audit/broken/run.json"
        damaged.parent.mkdir(parents=True)
        delegate = dict(id="worker", status="running")
        for content in ('{"kind":', "[]", "{}", '{"kind":"audit","id":"broken"}'):
            with (self.subTest(content=content),
                  patch.object(workspace.delegation, "overview", return_value=[delegate])):
                damaged.write_text(content)
                result = workspace.jobs(phone=True)
                self.assertTrue(result["incomplete"])
                self.assertEqual([(r["kind"], r["id"]) for r in result["rows"]],
                                 [("Audit", run["id"]), ("Triage", triage["id"]),
                                  ("Delegate", "worker")])

    def test_jobs_keeps_readable_projects_when_run_discovery_fails(self):
        run = self.seed(audit.TEST)
        triage = self.triage("--run", run["id"])
        root = database.path("other").parent / "runs"
        (root / "audit").mkdir(parents=True)
        iterdir = Path.iterdir

        def listing(folder):
            if folder == blocked:
                raise PermissionError("cannot list runs")
            return iterdir(folder)

        for blocked in (root, root / "audit"):
            with self.subTest(blocked=blocked), patch.object(Path, "iterdir", listing):
                result = workspace.jobs(phone=False)
                self.assertTrue(result["incomplete"])
                self.assertEqual([(r["kind"], r["id"]) for r in result["rows"]],
                                 [("Audit", run["id"]), ("Triage", triage["id"])])
                with self.assertRaisesRegex(PermissionError, "cannot list runs"):
                    self.call("status")

        blocked = database.path("app").parent / "runs/audit"
        with patch.object(Path, "iterdir", listing):
            with self.assertRaisesRegex(PermissionError, "cannot list runs"):
                self.call("status")
            for action in ("status", "resume"):
                self.assertEqual(self.call(action, run["id"])["id"], run["id"])

    def test_jobs_distinguishes_unreadable_delegations_from_an_empty_index(self):
        run = self.seed(audit.TEST)
        self.assertFalse(workspace.jobs(phone=False)["incomplete"])
        root = workspace.delegation.job_root()
        folder = root / "abcdef012345"
        folder.mkdir(parents=True)
        save(folder / "job.json", dict(id=folder.name, status="ready",
                                      settings=dict(profile="kimi", model="test", effort="high")))
        iterdir = Path.iterdir

        def listing(path):
            if path == root:
                raise PermissionError("cannot list jobs")
            return iterdir(path)

        with patch.object(Path, "iterdir", listing):
            result = workspace.jobs(phone=False)
        self.assertTrue(result["incomplete"])
        row, = result["rows"]
        self.assertEqual((row["kind"], row["id"]), ("Audit", run["id"]))

    def test_jobs_keeps_running_delegations_visible_beside_a_damaged_receipt(self):
        root = workspace.delegation.job_root()
        running, damaged = root / "111111111111", root / "222222222222"
        running.mkdir(parents=True)
        damaged.mkdir()
        settings = dict(profile="kimi", model="test", effort="high")
        save(running / "job.json", dict(id=running.name, status="running", settings=settings,
                                        updated="2026-01-01T00:00:00+00:00", repository=None))
        newer = dict(status="ready", settings=settings,
                     updated="2026-01-02T00:00:00+00:00", repository=None)
        valid = dict(newer, id=damaged.name)
        for invalid in (newer, dict(newer, id=running.name), dict(valid, updated=None),
                        dict(valid, repository=["/work/app"]),
                        dict(valid, history=[{"seconds": 1e308}, {"seconds": 1e308}])):
            save(damaged / "job.json", invalid)
            for phone in (False, True):
                with self.subTest(invalid=invalid, phone=phone):
                    result = workspace.jobs(phone)
                    json.dumps(result, allow_nan=False)
                    self.assertTrue(result["incomplete"])
                    self.assertEqual([(r["id"], r["status"]) for r in result["rows"]],
                                     [(running.name, "running"), (damaged.name, "unreadable")])

    def test_jobs_warns_about_a_missing_controller_without_importing_checkpoints(self):
        run = self.call("run", *audit.DEFER, *audit.TASK, *audit.NATIVE)
        target = Path(run["folder"]) / "A-1"
        audit.record_findings(target / "work", audit.issue(audit.TEST))
        receipt = target / "job.json"
        save(receipt, dict(read(receipt), status="running"))
        self.assertEqual(self.discoveries(), [])
        for phone in (False, True):
            result = workspace.read("/workspace/jobs", phone)
            self.assertFalse(result["incomplete"])
            row, = result["rows"]
            self.assertEqual((row["kind"], row["id"]), ("Audit", run["id"]))
            self.assertEqual((row["status"], row["controller"]), ("running", "missing"))
            self.assertNotIn("private evidence", json.dumps(result))
            self.assertEqual(self.discoveries(), [])
        self.call("status")
        self.assertEqual(len(self.discoveries()), 1)


class BrowserStatusTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home), XDG_CACHE_HOME=str(self.home)))
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        self.server = server
        self.address = server.server_address
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

    def request(self, path, *, method="GET", headers=None, expected=200, content_type=None):
        with closing(HTTPConnection(*self.address, timeout=5)) as client:
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, expected, body[:300])
            if expected == 200:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            if content_type:
                self.assertEqual(response.headers.get_content_type(), content_type)
            return body

    def test_browser_reads_local_views_and_only_refreshes_on_request(self):
        api = FakeGitLab()
        api.add(1, author=dict(id=api.user_id), draft=True)
        api.add(2)
        entries = {"app": LocalProject(self.home, review="all")}
        headers = {"X-ORI-View": "1"}
        with (patch.object(inventory, "registered", return_value=entries),
              patch.object(inventory, "collect") as collect):
            def snapshot(*args, **kwargs):
                data = inventory.fetch(api, "app", everyone=True)
                return [("app", (self.home, fixture("app"), data), "offline")]

            collect.side_effect = snapshot
            changes = json.loads(self.request("/changes", headers=headers))
            self.assertTrue(collect.call_args.kwargs["local"])
            self.assertFalse(collect.call_args.kwargs["refresh"])
            self.assertEqual(changes["status"], "INCOMPLETE")
            group, = changes["projects"]
            self.assertEqual(group["errors"], ["offline"])
            self.assertEqual(group["inventory_error"], "offline")
            draft, = group["merge_requests"]
            self.assertEqual(draft["iid"], 1)
            self.assertIn("autofix", draft)
            self.assertEqual(draft["history"], [])

            queue = json.loads(self.request("/reviews", headers=headers))
            self.assertTrue(collect.call_args.kwargs["local"])
            self.assertTrue(collect.call_args.kwargs["queue"])
            self.assertEqual(queue["roles"], ["code", "tests", "kernel", "threads"])
            self.assertEqual(queue["file_interruption_limit"], FILE_INTERRUPTION_LIMIT)
            other, = queue["projects"][0]["merge_requests"]
            self.assertEqual(other["iid"], 2)
            self.assertNotIn("chat_url", other)
            self.assertIn("history", other)
            self.request("/reviews", method="POST", headers=headers)
            self.assertTrue(collect.call_args.kwargs["refresh"])
            self.assertFalse(collect.call_args.kwargs["local"])

    def test_busy_journals_return_only_visible_inventory_then_recover(self):
        api = FakeGitLab()
        api.add(1, author=dict(id=api.user_id), draft=True)
        api.add(2)
        data = inventory.fetch(api, "app", everyone=True)
        entries = {"app": LocalProject(self.home, review="all")}
        projects = [("app", (self.home, fixture("app"), data), "offline")]
        headers = {"X-ORI-View": "1"}
        with (patch.object(inventory, "registered", return_value=entries),
              patch.object(inventory, "collect", return_value=projects) as collect,
              store.ledger() as queue, state.writer("app") as project_db):
            for db, path, iid in ((project_db, "/changes", 1), (queue, "/reviews", 2)):
                with self.subTest(path=path):
                    with db:
                        db.execute("BEGIN EXCLUSIVE")
                        result = json.loads(self.request(path, headers=headers))
                        self.assertTrue(result["inventory_only"])
                        self.assertEqual(result["status"], "INCOMPLETE")
                        self.assertEqual(result["projects"][0]["inventory_error"], "offline")
                        row, = result["projects"][0]["merge_requests"]
                        self.assertEqual(row["iid"], iid)
                        self.assertEqual(row["draft"], iid == 1)
                        self.assertTrue({"review", "autofix", "history", "discussions",
                                         "chat_url"}.isdisjoint(row))
                    result = json.loads(self.request(path, headers=headers))
                    self.assertNotIn("inventory_only", result)
                    row, = result["projects"][0]["merge_requests"]
                    self.assertIn("review", row)
            self.assertTrue(all(call.kwargs["local"] for call in collect.call_args_list))

    def test_missing_checkout_diagnostics_stay_local_even_with_a_busy_ledger(self):
        entry = LocalProject(self.home / "missing", review="all")
        headers = {"X-ORI-View": "1"}
        device = self.server.pairing = pairing.Pairing("https://192.168.1.10:8765", "test")
        with patch("ori.gui.pairing.subprocess.check_output", return_value=b"qr"):
            cookie = device.redeem(device.invite()["code"]).split(";")[0]
        with (patch.object(inventory, "registered", return_value={"app": entry}),
              store.ledger() as queue):
            signatures = set()
            for path, busy in (("/changes", False), ("/reviews", False), ("/reviews", True)):
                with self.subTest(path=path, busy=busy), queue:
                    if busy:
                        queue.execute("BEGIN EXCLUSIVE")
                    desktop = json.loads(self.request(path, headers=headers))["projects"][0]
                    self.assertIn(str(entry.repository), desktop["inventory_error"])
                    self.assertIn(str(entry.repository), desktop["errors"][0])
                    with patch("ori.gui.cli.lan.PhoneServer", ThreadingHTTPServer):
                        data = self.request(path, headers=dict(headers, Cookie=cookie))
                    self.assertNotIn(str(entry.repository).encode(), data)
                    phone = json.loads(data)
                    self.assertEqual(phone.get("inventory_only", False), busy)
                    group, = phone["projects"]
                    self.assertIn("Inventory unavailable", group["errors"][0])
                    self.assertTrue(group["inventory_error"])
                    signatures.add(group["inventory_error"])
            self.assertEqual(len(signatures), 1)

    def test_damaged_journal_is_reported_for_the_affected_project_only(self):
        api = FakeGitLab()
        api.add(1)
        entries = {name: LocalProject(self.home, review="all") for name in ("app", "lib")}
        projects = []
        for name in entries:
            data = inventory.fetch(api, name, everyone=True)
            projects.append((name, (self.home, fixture(name), data), None))
        database.path("app").parent.mkdir(parents=True)
        database.path("app").write_bytes(b"not a database")
        with (patch.object(inventory, "registered", return_value=entries),
              patch.object(inventory, "collect", return_value=projects)):
            result = json.loads(self.request("/reviews", headers={"X-ORI-View": "1"}))
        self.assertNotIn("inventory_only", result)
        self.assertEqual(result["status"], "INCOMPLETE")
        damaged, healthy = result["projects"]
        self.assertIn("cannot read project journal", damaged["errors"][0])
        self.assertEqual(healthy["merge_requests"][0]["iid"], 1)

    def test_device_controls_survive_first_read_of_a_damaged_dispatch_queue(self):
        headers = {"X-ORI-View": "1"}
        device = pairing.Pairing("https://192.168.1.10:8765", "fingerprint")
        with patch("ori.gui.pairing.subprocess.check_output", return_value=b"qr"):
            cookie = device.redeem(device.invite()["code"]).split(";")[0]
        self.server.pairing = pairing.Pairing(device.url, device.fingerprint)
        with patch.object(inventory, "registered", return_value={}):
            store.path().parent.mkdir(parents=True, exist_ok=True)
            store.path().write_bytes(b"not a database")
            data = self.request("/reviews", headers=headers, expected=503)
            self.assertIn("cannot read MR state", json.loads(data)["error"])
            self.assertEqual(json.loads(data)["access"], "desktop")
            with patch("ori.gui.cli.lan.PhoneServer", ThreadingHTTPServer):
                phone = {**headers, "Cookie": cookie}
                data = self.request("/reviews", headers=phone, expected=503)
                self.assertEqual(json.loads(data)["access"], "phone")
                self.assertEqual(json.loads(data)["error"], "Request status unavailable")
                self.request("/disconnect", method="POST", headers=phone)
                self.request("/changes", headers=phone, expected=401)

    def test_browser_host_and_origin_omit_only_the_scheme_default_port(self):
        for scheme, port, host in (("http", 80, "127.0.0.1"), ("https", 443, "192.168.1.10")):
            server = ThreadingHTTPServer if scheme == "https" else lan.PhoneServer
            with (self.subTest(scheme=scheme), patch("ori.gui.cli.lan.PhoneServer", server),
                  patch.object(self.server, "server_address", (host, port))):
                headers = {"Host": host, "Origin": f"{scheme}://{host}"}
                self.request("/", headers=headers)
                self.request("/", headers={**headers, "Host": host + ":8765"}, expected=403)
                self.request("/", headers={**headers, "Origin": f"{scheme}://{host}:8765"},
                             expected=403)
            with (patch("ori.gui.cli.lan.PhoneServer", server),
                  patch.object(self.server, "server_address", (host, 8765))):
                self.request("/", headers=headers, expected=403)
                self.request("/", headers={"Host": host + ":8765",
                                           "Origin": f"{scheme}://{host}:8765"})

    def test_static_page_is_separate_from_private_data(self):
        with patch("ori.gui.cli.status.query") as query:
            self.assertIn(b"/app.js", self.request("/"))
            for module in Path(workspace.__file__).parent.glob("*.js"):
                with self.subTest(module=module.name):
                    body = self.request("/" + module.name, content_type="text/javascript")
                    self.assertEqual(body, module.read_bytes())
            self.request("/cli.py", expected=404)
            self.request("/changes", expected=403)
            self.request("/changes", method="POST", expected=403,
                         headers={"Origin": "https://example.org", "X-ORI-View": "1"})
            self.request("/reviews", expected=403,
                         headers={"Host": "example.org", "X-ORI-View": "1"})
            query.assert_not_called()

    def test_workspace_reads_project_journal_and_storage_without_exporting_paths(self):
        item = dict(path="file", title="Tracked", description="private evidence")
        journal.add("app", "a" * 40, item, "high", "Confirmed")
        with state.writer("app") as db, db:
            journal.observe(db, "review", "a" * 40, dict(item, title="New"), {})
        result = workspace.journal(phone=True)
        self.assertFalse(result["incomplete"])
        self.assertEqual([(r["id"], r["state"]) for r in result["rows"]],
                         [("app:F-1", "open"), ("app:O-2", "pending")])
        self.assertNotIn("private evidence", json.dumps(result))
        metrics = workspace.metrics(phone=True)
        role, = metrics["rows"]
        self.assertEqual((role["name"], role["pending"]), ("review", 1))
        self.assertNotIn("roles", metrics["dispatch"])
        desktop = workspace.storage(phone=False)
        self.assertEqual(desktop["rows"][0]["paths"][0]["path"], str(database.path("app")))
        phone = workspace.storage(phone=True)
        self.assertNotIn(str(self.home), json.dumps(phone))
        project, shared = phone["rows"]
        self.assertEqual(project["project"], "app")
        self.assertEqual(project["journal"] + shared["bytes"], phone["total"])

    def test_journal_keeps_only_complete_project_snapshots(self):
        item = dict(path="file", title="Tracked", description="private evidence")
        journal.add("app", "a" * 40, item, "high", "Confirmed")
        with state.writer("app") as db, db:
            journal.observe(db, "review", "a" * 40, dict(item, title="New"), {})
        damaged = database.path("broken")
        damaged.parent.mkdir(parents=True)
        damaged.write_bytes(b"not a database")
        for failure in ("open", "pending"):
            with self.subTest(failure=failure):
                if failure == "pending":
                    damaged.unlink()
                    journal.add("broken", "b" * 40, item, "normal", "Confirmed")
                    # The findings query succeeds, but observations cannot be read.
                    with database.connect("broken", write=True) as db:
                        db.execute("DROP VIEW observation_state")
                data = self.request("/workspace/journal", headers={"X-ORI-View": "1"})
                result = json.loads(data)
                self.assertTrue(result["incomplete"])
                self.assertEqual([r["id"] for r in result["rows"]], ["app:F-1", "app:O-2"])
                self.assertNotIn(str(self.home).encode(), data)

    def test_journal_shows_one_snapshot_during_confirmation(self):
        item = dict(path="file", title="Tracked", description="private evidence")
        with database.session("app", write=True, create=True) as db:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                journal.observe(db, "audit", "a" * 40, item, {})
        page = query.page

        def confirm_after_read(*args, **kwargs):
            result = page(*args, **kwargs)
            if confirm.call_count == 1:
                with database.connect("app", write=True) as writer:
                    journal.assess(writer, "O-1", "confirmed", "Verified", priority="high")
            return result

        with patch.object(query, "page", side_effect=confirm_after_read) as confirm:
            before, = workspace.journal(phone=True)["rows"]
        self.assertEqual((before["id"], before["state"]), ("app:O-1", "pending"))
        after, = workspace.journal(phone=True)["rows"]
        self.assertEqual((after["id"], after["state"], after["priority"]),
                         ("app:F-1", "open", "high"))

    def test_workspace_uses_fixed_read_and_inspection_routes(self):
        headers = {"X-ORI-View": "1"}
        config = Config("worker", {"worker": Host("worker", "admin@host")}, {})
        with (patch.object(workspace, "load_config", return_value=config),
              patch.object(workspace.history, "recent", return_value=[]),
              patch.object(workspace.host_live, "sample") as sample):
            self.request("/workspace/hosts", expected=403)
            hosts = json.loads(self.request("/workspace/hosts", headers=headers))
            self.assertEqual(hosts["rows"][0]["target"], "admin@host")
            self.request("/workspace/live", headers=headers, expected=404)
            for path in ("hosts", "doctor?host=override", "check", "live/worker"):
                self.request("/workspace/" + path, headers=headers, method="POST", expected=404)
            with workspace.probe_lock:
                self.request("/workspace/doctor", headers=headers, method="POST", expected=503)
            sample.assert_not_called()
            sample.return_value = dict(status="PASS", hosts=[dict(name="worker", runs=[])])
            moved = Host("worker", "admin@other")
            changed = Config("worker", {"worker": moved}, {})
            with patch.object(workspace, "load_config", side_effect=[changed]):
                raw = self.request("/workspace/live", headers=headers, method="POST")
            sample.assert_called_once()
            self.assertEqual(list(sample.call_args.args[1]), [moved])
            current = json.loads(raw)["inventory"]
            self.assertNotEqual(current["revision"], hosts["revision"])
            self.assertEqual(current["rows"][0]["target"], moved.target)

    def test_phone_requires_grant_for_workspace_and_omits_local_diagnostics(self):
        self.server.pairing = pairing.Pairing("https://192.168.1.10:8765", "fingerprint")
        headers = {"X-ORI-View": "1"}
        host = dict(name="worker", target="admin@host", projects={"app": "BLOCKED"},
                    runtime="READY", access="online",
                    issues=[dict(requirement="tool", detail="private checkout")])
        config = Config("worker", {"worker": Host("worker", "admin@host")}, {})
        with (patch("ori.gui.cli.lan.PhoneServer", ThreadingHTTPServer),
              patch.object(workspace, "load_config", return_value=config),
              patch.object(workspace.host_doctor, "inspect",
                           return_value=dict(status="FAIL", hosts=[host])) as command):
            self.request("/workspace/projects", headers=headers, expected=401)
            self.request("/workspace/doctor", headers=headers, method="POST", expected=401)
            command.assert_not_called()
            with patch("ori.gui.pairing.subprocess.check_output", return_value=b"qr"):
                code = self.server.pairing.invite()["code"]
            headers["Cookie"] = self.server.pairing.redeem(code).split(";")[0]
            raw = self.request("/workspace/doctor", headers=headers, method="POST")
            self.assertNotIn(b"admin@host", raw)
            self.assertNotIn(b"private checkout", raw)
            report = json.loads(raw)
            self.assertFalse(report["incomplete"])
            self.assertEqual(report["rows"][0]["issues"], [dict(requirement="tool")])
            command.assert_called_once()
            self.assertIs(command.call_args.args[1], config)
            self.assertEqual(list(command.call_args.args[2]), list(config.hosts.values()))
            self.assertEqual(report["inventory"], workspace.hosts(phone=True))

    def test_runs_distinguish_verified_success_from_a_lost_stage_log(self):
        passed = dict(name="lint", state="PASS", warnings=0, exit_code=0)
        lost = dict(passed, name="tests", evidence_lost=True, missing_artifacts=["private.log"])
        report = dict(project="app", scope="check", snapshot="a" * 40, host="worker",
                      target="admin@host", started_at_ns=time.time_ns(), seconds=1,
                      state="INCOMPLETE", statistics=dict(worker={}, phases_seconds={}),
                      stages=[passed, lost])
        telemetry.save(self.home, report, None)
        path = self.home / telemetry.FILENAME
        with patch.object(workspace.history, "folders", return_value=[path]):
            row, = workspace.runs(phone=True)["rows"]
            self.assertEqual([s["state"] for s in row["stages"]], ["PASS", "INCOMPLETE"])
            self.assertNotIn("private.log", json.dumps(row))
            record = read(path)
            del record["stages"][1]["verdict"]
            save(path, record)
            row, = workspace.runs(phone=False)["rows"]
            self.assertEqual(row["stages"][1]["state"], "UNKNOWN")

    def test_workspace_reports_are_local_scoped_and_tolerate_corrupt_records(self):
        now = time.time()
        record = dict(version=1, project="app", scope="check", snapshot="a" * 40,
                      target="admin@host", started_at=now - 50, seconds=30, state="FAIL",
                      stages=[dict(name="lint", state="FAIL", log="private output")])
        corrupt = deepcopy(record)
        corrupt["stages"][0]["peak_memory_bytes"] = "unknown"
        paths = []
        for name, data in [("today", record), ("old", dict(record, started_at=now - 8 * 86400)),
                           ("corrupt", corrupt), ("bad", {})]:
            path = self.home / name / "telemetry.json"
            path.parent.mkdir()
            path.write_text(json.dumps(data))
            paths.append(path)
        with (patch.object(workspace.history, "folders", return_value=paths),
              patch.object(workspace, "host_names", return_value={"admin@host": "worker"})):
            result = workspace.runs(phone=True)
            self.assertEqual(result["skipped"], 2)
            row, = result["rows"]
            self.assertEqual(row["host"], "worker")
            self.assertEqual(row["failed_stages"], ["lint"])
            self.assertNotIn("target", row)
            self.assertNotIn("report", row)
            self.assertNotIn("log", row["stages"][0])
            self.assertEqual(workspace.runs(phone=False)["rows"][0]["report"],
                             str(paths[0].parent))

    def test_stats_retain_run_configurations_and_anonymous_workers(self):
        start = time.time() - 60
        guest = dict(cpus=2, memory_gib=4)
        paths = []
        for i, (target, stage, weight, outcome) in enumerate([
            ("admin@old", "csa", 100, "PASS"), ("admin@old", "smatch", 150, "FAIL"),
            ("admin@other", "lint", 100, "FAIL"), ("worker", "build", 100, "PASS"),
        ]):
            record = dict(version=1, project="app", scope="osak", snapshot="a" * 40,
                          target=target, started_at=start, seconds=30, state=outcome,
                          worker_started_at=start, worker_elapsed_seconds=25, worker_seconds=20,
                          cpu_seconds=10, cpu_percent=100, cpu_weight=weight, memory_bytes=1024,
                          peak_memory_bytes=512, kunit=guest,
                          stages=[dict(name=stage, state=outcome)])
            path = self.home / str(i) / "telemetry.json"
            path.parent.mkdir()
            path.write_text(json.dumps(record))
            paths.append(path)
        with (patch("ori.host.stats.folders", return_value=paths),
              patch.object(workspace.history, "folders", return_value=paths)):
            config = Config("worker", {"worker": Host("worker", "admin@other")}, {})
            for phone, names in ((True, {}), (True, {"admin@other": "worker"}),
                                 (False, {"admin@other": "worker"})):
                with (self.subTest(phone=phone, names=names),
                      patch.object(workspace, "host_names", return_value=names)):
                    data = workspace.usage(phone)
                    runs = workspace.runs(phone)
                    self.assertFalse(data["incomplete"])
                    labels = {row["host_id"]: row["name"] for row in data["rows"]}
                    self.assertEqual(len(set(labels.values())), 3)
                    if phone:
                        self.assertNotIn("admin@", json.dumps([data, runs]))
                    else:
                        self.assertEqual(set(labels.values()),
                                         {"admin@old", "worker", "worker (retired)"})
                    for row in runs["rows"]:
                        self.assertEqual(labels[row["host_id"]], row["host"])
                    if names:
                        current, = workspace.host_list(phone, config)["rows"]
                        self.assertEqual(labels[current["host_id"]], "worker")
                        self.assertEqual([r["id"] for r in runs["rows"]
                                          if r["host_id"] == current["host_id"]], ["2"])
                    groups = [g for row in data["rows"] for g in row["groups"]]
                    self.assertEqual(sum(g["count"] for g in groups), 4)
                    self.assertEqual(sum(g["failed"] for g in groups), 2)
                    self.assertEqual([(g["plan"], g["cpu_weight"], g["kunit"])
                                      for g in groups[:2]],
                                     [(("csa",), 100, guest), (("smatch",), 150, guest)])

    def test_offline_checkout_keeps_its_registered_automation(self):
        entry = LocalProject(self.home / "offline", review="all",
                             review_existing=True, autofix=True)
        target = workspace.inventory.Target("app", entry)
        with (patch.object(workspace.inventory, "targets", return_value=[target]),
              patch.object(workspace, "installed", return_value=dict(projects={}))):
            for phone in (False, True):
                row, = workspace.projects(phone)["rows"]
                self.assertEqual(row["state"], "BLOCKED")
                self.assertEqual(row["review"], "all")
                self.assertTrue(row["review_existing"])
                self.assertTrue(row["autofix"])
                if phone:
                    self.assertNotIn(str(entry.repository), json.dumps(row))

    def test_delegation_without_a_controller_keeps_its_running_receipt(self):
        folder = workspace.delegation.job_root() / "abcdef012345"
        folder.mkdir(parents=True)
        job = dict(id=folder.name, status="running", repository="/private/app",
                   settings=dict(profile="kimi", model="test", effort="high"))
        (folder / "job.json").write_text(json.dumps(job))
        for phone in (False, True):
            row, = workspace.jobs(phone)["rows"]
            self.assertEqual(row["kind"], "Delegate")
            self.assertEqual(row["status"], "running")
            self.assertEqual(row["controller"], "missing")
            self.assertNotIn("/private", json.dumps(row))

    def test_project_inventory_remains_visible_without_installed_doctor(self):
        profile = dict(repository="/private", origin="git/app", ref="main", checks=[])
        target = workspace.inventory.Target("app", LocalProject(self.home))
        with (patch.object(workspace.inventory, "targets", return_value=[target]),
              patch.object(workspace.inventory, "overview",
                           return_value=dict(projects={"app": profile})),
              patch.object(workspace, "installed", side_effect=FileNotFoundError)):
            result = workspace.projects(phone=True)
            self.assertTrue(result["incomplete"])
            row, = result["rows"]
            self.assertEqual(row["state"], "UNKNOWN")
            self.assertEqual(row["ref"], "main")
            self.assertNotIn("repository", row)
            self.assertNotIn("origin", row)

    def test_device_grant_is_required_before_query_or_refresh(self):
        headers = {"X-ORI-View": "1"}
        self.server.pairing = pairing.Pairing("https://192.168.1.10:8765", "fingerprint")
        with patch("ori.gui.pairing.subprocess.check_output", side_effect=FileNotFoundError):
            invitation = json.loads(self.request("/pair", method="POST", headers=headers))
        self.assertNotIn("qr", invitation)
        row = dict(chat_url="dev", review=dict(reason="error", last_error="Missing /local/review"),
                   autofix=dict(chat_url="fix", reason="Cannot read /local/autofix"),
                   history=[dict(chat_url="job", result="published", detail="See /local/attempt")])
        result = dict(projects=[dict(merge_requests=[row])])
        with patch("ori.gui.cli.status.query", return_value=deepcopy(result)):
            desktop = json.loads(self.request("/changes", headers=headers))
            self.assertEqual(desktop["projects"][0]["merge_requests"], [row])
        # Exercise the phone routes on the fixture server without a system certificate.
        with (patch("ori.gui.cli.lan.PhoneServer", ThreadingHTTPServer),
              patch("ori.gui.cli.status.query", return_value=result) as query):
            self.request("/changes", headers=headers, expected=401)
            self.request("/reviews", method="POST", headers=headers, expected=401)
            query.assert_not_called()
            with closing(HTTPConnection(*self.address, timeout=5)) as client:
                client.request("POST", "/pair",
                               headers={**headers, "X-ORI-Code": invitation["code"]})
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                cookie = response.headers["Set-Cookie"]
                self.assertIn(f"Max-Age={90 * 86400}", cookie)
                self.assertIn("HttpOnly", cookie)
                self.assertIn("Secure", cookie)
                self.assertIn("SameSite=Strict", cookie)
                headers["Cookie"] = cookie.split(";")[0]
            data = self.request("/changes", headers=headers)
            self.assertNotIn(b"chat_url", data)
            self.assertNotIn(b"/local/", data)
            phone, = json.loads(data)["projects"][0]["merge_requests"]
            self.assertEqual(phone["review"]["last_error"], "Request details unavailable")
            self.assertEqual(phone["autofix"]["reason"], "See desktop for details")
            self.assertEqual(phone["history"], [dict(result="published")])
            self.request("/disconnect", method="POST", headers=headers)
            self.request("/changes", headers=headers, expected=401)
            query.assert_called_once()

    def test_phone_can_return_after_restart_until_desktop_revocation(self):
        def restart():
            self.server.pairing = pairing.Pairing("https://192.168.1.10:8765", "fingerprint")

        restart()
        with patch("ori.gui.pairing.subprocess.check_output", return_value=b"qr"):
            code = self.server.pairing.invite()["code"]
        original = self.server.pairing.redeem(code).split(";")[0]
        headers = {"X-ORI-View": "1", "Cookie": original}
        restart()
        with (patch("ori.gui.cli.lan.PhoneServer", ThreadingHTTPServer),
              patch("ori.gui.cli.status.query", return_value=dict(projects=[])),
              patch("ori.gui.pairing.time.time", return_value=time.time() + 86400),
              closing(HTTPConnection(*self.address, timeout=5)) as client):
            client.request("GET", "/changes", headers=headers)
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(f"Max-Age={90 * 86400}", response.headers["Set-Cookie"])
            response.read()
        self.request("/disconnect", method="POST", headers={"X-ORI-View": "1"})
        restart()
        with patch("ori.gui.cli.lan.PhoneServer", ThreadingHTTPServer):
            self.request("/changes", headers=headers, expected=401)


class PhonePairingTest(unittest.TestCase):
    url = "https://192.168.1.10:8765"

    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home, XDG_CACHE_HOME=home))
        self.enterContext(patch("ori.gui.pairing.subprocess.check_output", return_value=b"qr"))
        self.clock = self.enterContext(patch("ori.gui.pairing.time.time", return_value=1000))
        self.device = pairing.Pairing(self.url, "fingerprint")

    def connect(self):
        code = self.device.invite()["code"]
        grant = self.device.redeem(code)
        self.assertIsNone(self.device.redeem(code))
        return grant.split(";")[0]

    def test_private_grant_survives_restart_but_invitation_does_not(self):
        token = self.connect()
        path = self.device.path
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        shared, = workspace.storage(phone=False)["rows"]
        self.assertEqual(shared["paths"][0]["path"], str(path.parent))
        self.assertNotIn(token.split("=")[1], path.read_text())
        pending = self.device.invite()["code"]
        restarted = pairing.Pairing(self.url, "fingerprint")
        self.assertIsNone(restarted.redeem(pending))
        self.assertEqual(restarted.authorize(token), (True, None))
        for url, cert in ((self.url, "other"), ("https://192.168.1.11:8765", "fingerprint")):
            self.assertEqual(pairing.Pairing(url, cert).authorize(token), (False, None))
        path.write_text("invalid")
        self.assertEqual(restarted.authorize(token), (False, None))

    def test_replacement_and_disconnect(self):
        first = self.connect()
        second = self.connect()
        self.assertEqual(self.device.authorize(first, disconnect=True), (False, None))
        self.assertEqual(self.device.authorize(second), (True, None))
        allowed, clear = self.device.authorize(second, disconnect=True)
        self.assertTrue(allowed)
        self.assertIn("Max-Age=0", clear)
        self.assertFalse(self.device.path.exists())
        self.assertEqual(self.device.authorize(second), (False, None))

    def test_renewal_extends_both_ends_and_expiry_is_final(self):
        token = self.connect()
        self.clock.return_value += 5
        self.assertEqual(self.device.authorize(token), (True, None))
        self.clock.return_value += pairing.LIFETIME - 6
        allowed, renewal = self.device.authorize(token)
        self.assertTrue(allowed)
        self.assertEqual(renewal.split(";")[0], token)
        self.assertIn(f"Max-Age={pairing.LIFETIME}", renewal)
        self.clock.return_value += 1
        restarted = pairing.Pairing(self.url, "fingerprint")
        self.assertEqual(restarted.authorize(token), (True, None))
        self.clock.return_value += pairing.LIFETIME - 1
        self.assertEqual(restarted.authorize(token), (False, None))

    def test_code_expires_on_timeout_exhaustion_or_revocation(self):
        with patch("ori.gui.pairing.time.monotonic", return_value=100) as now:
            code = self.device.invite()["code"]
            now.return_value += 300
            self.assertIsNone(self.device.redeem(code))
        code = self.device.invite()["code"]
        for _ in range(5):
            self.assertIsNone(self.device.redeem(""))
        self.assertIsNone(self.device.redeem(code))
        code = self.device.invite()["code"]
        self.device.disconnect()
        self.assertIsNone(self.device.redeem(code))

    def test_lan_requires_a_specific_private_address_with_a_prefix(self):
        self.assertEqual(str(lan.interface("192.168.1.10/24").network), "192.168.1.0/24")
        for value in ("0.0.0.0/0", "127.0.0.1/8", "192.168.1.10", "192.168.1.10/8"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                lan.interface(value)
