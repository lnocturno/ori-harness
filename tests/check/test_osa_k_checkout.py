"""Validate the OSA-K checkout on a worker without native analyzers."""

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from ori.check import controller
from ori.check.common import dump
from ori.check.profile import Host
from ori.osak import analyzers
from projects import description


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        self.command = description("osa-k").checks.commands["python"]
        self.stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.result = self.stage / "result.json"
        self.data = dict(schema_version=1, state="passed", status=0, tests=2, failures=0,
                         errors=0, skipped=0, expected_failures=0, unexpected_successes=0,
                         seconds=1.5, problems=[])

    def test_self_test_reuse_requires_the_correct_named_checkout_probe(self):
        project = description("osa-k")
        host = Host("worker", 4, 8, None, None, None)
        probes = {"python": {"sha256": {"fixture": "digest"}}}
        receipt = dict(head="head", snapshot="head", options=dict(only=None, timeout=60),
                       checkout_probe=probes)
        dump(self.stage / "summary.json", dict(stages=[dict(name="python")]))

        def confirm():
            controller.confirm_environment(self.stage, self.stage, receipt, project, host,
                                           "check")

        with (patch.object(analyzers, "analyzer_source") as kit,
              patch.object(controller, "workspace", return_value=nullcontext("/run")),
              patch.object(controller, "sync"), patch.object(controller, "prepare_transfer"),
              patch.object(controller.sp, "run") as call):
            call.return_value.returncode = 0
            call.return_value.stdout = json.dumps(probes)
            confirm()
            self.assertIn("_probe_checkout /run osa-k python", call.call_args.args[0][-1])
            kit.assert_not_called()
            call.return_value.stdout = '{"other": {}}'
            with self.assertRaisesRegex(ValueError, "incomplete project command probes"):
                confirm()
            call.return_value.stdout = '{"python": {}}'
            with self.assertRaisesRegex(ValueError, "changed checkout test dependencies"):
                confirm()

    def test_only_the_machine_result_can_certify_completion(self):
        (self.stage / "console.log").write_text("Ran 2 tests in 0.1s\nOK\n")

        def count(directory, status):
            return self.command.result(directory, status, "head")["tests"]

        with self.assertRaises(FileNotFoundError):
            count(self.stage, 0)
        dump(self.result, self.data)
        self.assertEqual(count(self.stage, 0), 2)
        with self.assertRaises(ValueError):
            count(self.stage, 1)
        for override in (
            dict(tests=0), dict(tests=True), dict(status=False), dict(state="incomplete"),
            dict(schema_version=True), dict(schema_version=2), dict(skipped=1), dict(errors=1),
            dict(state="interrupted", status=130), dict(expected_failures=1),
            dict(state="failed", failures=1, status=1), dict(unexpected_successes=1),
            dict(problems=[dict(kind="runner", test=None, reason="discovery")]),
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                dump(self.result, dict(self.data, **override))
                count(self.stage, override.get("status", 0))
        for kind in ("failures", "errors", "expected_failures", "unexpected_successes"):
            state, status = ("passed", 0) if kind == "expected_failures" else ("failed", 1)
            problem = dict(kind=kind, test="case", reason="diagnostic")
            dump(self.result, dict(self.data, state=state, status=status,
                                   problems=[problem], **{kind: 1}))
            self.assertEqual(count(self.stage, status), 2)

    def test_probe_uses_the_checkout_and_detects_changed_resources(self):
        asset = self.stage / "asset"
        asset.write_text("before")
        data = dict(schema_version=1, state="ready", errors=[], resources={"tool": str(asset)})
        with patch("subprocess.run") as call:
            proc = call.return_value
            proc.stdout, proc.returncode = json.dumps(data), 0
            before = self.command.hooks.checkout_probe(self.stage, {})
            call.assert_called_once_with(["./osa-k", "self-test", "--probe", "--format", "json"],
                                         cwd=self.stage, env={}, capture_output=True, timeout=60)
            asset.write_text("edited")
            self.assertNotEqual(before, self.command.hooks.checkout_probe(self.stage, {}))
            for status, change in ((0, dict(schema_version=2)), (0, dict(resources={})),
                                   (2, dict(state="incomplete", errors=["missing"]))):
                proc.stdout, proc.returncode = json.dumps(dict(data, **change)), status
                with self.assertRaises(ValueError):
                    self.command.hooks.checkout_probe(self.stage, {})
