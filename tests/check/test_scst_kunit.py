"""SCST KUnit contracts with a synthetic checkout, no kernel or VM."""

import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.check.capabilities import kernel_facts
from ori.check.common import dump, read_object
from ori.check.history import verify_artifacts
from tests.check.scst_fixtures import PROJECT, SUITE, GuestFixture

kunit = PROJECT.check_adapter.kunit

SNAPSHOT = "a" * 40


class Planning(unittest.TestCase):
    def test_project_check_runs_the_full_native_plan(self):
        plan = PROJECT.checks.plan("scst")
        self.assertEqual(plan.coverage.scope(None), "check")
        self.assertTrue(plan.resolve(None).guest)
        with self.assertRaises(ValueError):
            plan.resolve(["kunit"])

    def test_native_autorun_control_and_modular_or_builtin_kunit(self):
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tree / "Module.symvers").touch()
        caps = dict(kernel_devel=str(tree), kunit_module=None)
        config = tree / ".config"
        base = "CONFIG_INFINIBAND=m\nCONFIG_KUNIT_DEBUGFS=y\nCONFIG_KUNIT=y\n"
        config.write_text(base)
        with self.assertRaisesRegex(ValueError, "autorun"):
            kunit.probe(dict(caps, **kernel_facts(tree)))
        config.write_text(base + "# CONFIG_KUNIT_AUTORUN_ENABLED is not set\n")
        kunit.probe(dict(caps, **kernel_facts(tree)))
        config.write_text(config.read_text().replace("KUNIT=y", "KUNIT=m"))
        with self.assertRaisesRegex(ValueError, "loadable"):
            kunit.probe(dict(caps, **kernel_facts(tree)))
        kunit.probe(dict(caps, kunit_module="kunit.ko", **kernel_facts(tree)))


class GuestEvidence(GuestFixture, unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prepare(root, dict(snapshot=SNAPSHOT, remote=str(root),
                                started_at_ns=123, kernel="release",
                                options=dict(kunit=dict(cpus=2, memory_gib=4))))

    def test_build_and_guest_use_separate_budgets_and_the_native_targets(self):
        cmd = self.stage.call_args.args[2]
        self.assertEqual(cmd[:3], ["make", "-j6", "kunit-build"])
        self.assertIn("KVER=release", cmd)
        self.assertIn("KUNIT_LABEL=ALL", cmd)
        self.guest.run(self.stage, self.fail, self.work, self.built)
        _, _, guest, jobs = self.stage.call_args.args
        self.assertEqual(jobs, 2)
        for arg in ("virtme-run", "kunit.enable=1", "kunit.autorun=0", "oops=panic"):
            self.assertIn(arg, guest)
        args = shlex.split(guest[-1])
        self.assertEqual(args[-2:], ["scst-kunit", str(self.run)])
        self.assertIn('make kunit-run KUNIT_LABEL=ALL', args[-3])
        self.assertIn('--config /dev/null --output $dest', args[-3])

    def saved(self, collecting=False):
        with patch.object(kunit, "native", side_effect=AssertionError("ran SCST on reuse")):
            verify_artifacts(self.work, self.root, [self.built, self.row], self.cfg, PROJECT,
                             self.plan, drivers=None, collecting=collecting)

    def test_make_failure_needs_a_matching_native_failure(self):
        self.receipt()
        with self.assertRaisesRegex(ValueError, "verdict"):
            kunit.verify(self.run, self.cfg, 2, fields=self.row, work=self.work)

    def test_selection_must_be_complete_unique_and_backed_by_ktap(self):
        self.receipt()
        for suites in ([], [SUITE, SUITE], [SUITE], [SUITE, "scst-other"]):
            with self.subTest(suites=suites), self.assertRaises(ValueError):
                dump(self.directory / "result.json", dict(self.result, expected_suites=suites))
                self.live()
        dump(self.directory / "result.json", self.result)
        (self.directory / "ktap" / f"{SUITE}.ktap").unlink()
        with self.assertRaisesRegex(ValueError, "KTAP"):
            self.live()

    def test_raw_ktap_and_kernel_logs_remain_bound_to_the_worker_verdict(self):
        self.receipt()
        self.live()
        self.saved()
        self.assertEqual(self.row["kunit"]["counts"]["skipped"], 1)
        for path in (self.directory / "ktap" / f"{SUITE}.ktap", self.run / "dmesg.log",
                     self.run / "console.log", self.directory / "messages.log"):
            original = path.read_bytes()
            path.write_text("changed")
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "evidence"):
                self.saved()
            path.write_bytes(original)
        (self.build / "console.log").write_text("warning: build diagnostic\n")
        with self.assertRaisesRegex(ValueError, "warnings"):
            self.saved()

    def test_verified_failure_requires_intact_evidence_on_collection_and_reuse(self):
        self.receipt(failed=True)
        self.live()
        self.saved()
        (self.directory / "kernel.log").unlink()
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.saved()
        self.saved(collecting=True)
        self.assertEqual(self.row["state"], "INCOMPLETE")

    def test_evidence_must_come_from_the_same_run_and_kernel(self):
        self.receipt()
        self.live()
        for field, altered in (("started_at_ns", 456), ("kernel", "other"),
                               ("remote", "/other/run"), ("snapshot", "b" * 40)):
            with self.subTest(field=field), patch.dict(self.cfg, {field: altered}):
                with self.assertRaises(ValueError):
                    self.saved()

    def test_a_guest_panic_without_a_native_verdict_is_incomplete(self):
        self.receipt(failed=True)
        (self.directory / "result.json").unlink()
        (self.run / "console.log").write_text("[  0.123] Kernel panic - not syncing: test\n")
        self.saved(collecting=True)
        self.assertEqual(self.row["state"], "INCOMPLETE")
        self.assertIn("result.json", self.row["reason"])

    def test_guest_must_match_selection_cleanup_and_raw_parser(self):
        self.receipt()
        for change in (dict(labels=["IO"]), dict(module_state="retained"),
                       dict(kunit_state="retained"), dict(not_run_suites=[SUITE]),
                       dict(started_suites=[]), dict(kernel="other"), dict(diagnostics=["BUG:"]),
                       dict(counts=dict(self.parsed["counts"], passed=0))):
            dump(self.directory / "result.json", {**self.result, **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.live()
        dump(self.directory / "result.json", self.result)
        self.parsed["parse_errors"] = ["incomplete KTAP"]
        with self.assertRaisesRegex(ValueError, "raw KTAP"):
            self.live()

    def test_serial_diagnostics_outside_the_runner_window_invalidate_the_receipt(self):
        self.receipt()
        scripts = self.work / "scripts/kunit"
        scripts.mkdir(parents=True)
        (scripts / "run.py").write_text(
            "def kernel_diagnostics(lines): return [s for s in lines if 'BUG:' in s]\n"
            "def analyse(*args): raise AssertionError('missed serial diagnostics')\n")
        (self.run / "console.log").write_text("[  0.123] BUG: after unload\n")
        with self.assertRaisesRegex(ValueError, "after unload"):
            kunit.verify(self.run, self.cfg, 0, fields=self.row, work=self.work)
        self.assertNotIn("kunit", self.row)
        self.assertEqual(read_object(self.directory / "result.json")["status"], "PASS")
