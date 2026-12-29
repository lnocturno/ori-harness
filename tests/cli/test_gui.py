"""Exercise browser status requests with an isolated local monitor."""

import json
import os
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

from ori.gui import lan, pairing, workspace
from ori.gui.cli import Handler
from ori.journal import database
from ori.mr import inventory, state
from ori.mr.dispatcher import store
from ori.mr.review.plan import FILE_ROUND_LIMIT
from ori.project.registry import LocalProject
from tests.cli.test_mr_monitor import FakeGitLab
from tests.fixture_projects import fixture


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
            self.assertEqual(queue["file_round_limit"], FILE_ROUND_LIMIT)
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
