"""SCST KUnit contracts with a synthetic checkout, no kernel or VM."""

import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori_check.common import dump, read_object
from ori_check.history import verify_artifacts

from tests.scst_fixtures import PROJECT, SUITE, GuestFixture

kunit = PROJECT.check_adapter.kunit

SNAPSHOT = "a" * 40


class Planning(unittest.TestCase):
    def test_project_check_uses_the_entire_native_inventory(self):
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
            kunit.probe(caps)
        config.write_text(base + "# CONFIG_KUNIT_AUTORUN_ENABLED is not set\n")
        kunit.probe(caps)
        config.write_text(config.read_text().replace("KUNIT=y", "KUNIT=m"))
        with self.assertRaisesRegex(ValueError, "loadable"):
            kunit.probe(caps)
        kunit.probe(dict(caps, kunit_module="kunit.ko"))


class GuestEvidence(GuestFixture, unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prepare(root, dict(snapshot=SNAPSHOT, container=False, remote=str(root),
                                started_at_ns=123, kernel="release",
                                options=dict(guest_cpus=2, memory=4096)))

    def test_build_and_guest_use_their_own_budgets_and_the_whole_inventory(self):
        self.build_modules()
        cmd = self.stage.call_args.args[2]
        self.assertEqual(cmd[:3], ["make", "-j6", "kunit-build"])
        self.assertIn("KVER=release", cmd)
        self.assertIn("KUNIT_LABEL=ALL", cmd)
        self.assertEqual(self.built["modules"], list(kunit.MODULES))
        self.guest.run(self.stage, self.fail, self.work, self.built)
        _, _, guest, jobs = self.stage.call_args.args
        self.assertEqual(jobs, 2)
        for arg in ("virtme-run", "kunit.enable=1", "kunit.autorun=0", "oops=panic"):
            self.assertIn(arg, guest)
        self.assertIn("scripts/kunit/run.py --config /dev/null", guest[-1])
        # Only the output path and label cross the kernel command line.
        args = shlex.split(guest[-1])
        self.assertEqual(args[args.index("scst-kunit") + 1:], [str(self.run), "ALL"])
        for path in kunit.MODULES:
            self.assertNotIn(path, guest[-1])

    def test_incomplete_or_replaced_build_cannot_start_a_guest(self):
        self.paths.write_text("\n".join(kunit.MODULES[:-1]))
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.build_modules()
        self.paths.write_text("\n".join(kunit.MODULES))
        self.modules[0]["git_commit"] = "b" * 12
        with self.assertRaisesRegex(ValueError, "commit"):
            self.build_modules()
        self.modules[0]["git_commit"] = SNAPSHOT[:12]
        self.build_modules()
        (self.work / kunit.MODULES[-1]).unlink()
        blocked = []
        self.guest.run(self.stage, blocked.append, self.work, self.built)
        self.assertEqual(blocked[0]["state"], "BLOCKED")
        self.assertEqual(self.stage.call_count, 1)

    def test_fcst_sources_require_the_extended_build_and_guest_inventory(self):
        source = self.work / "fcst/kunit/ft_response_test.c"
        source.parent.mkdir(parents=True)
        source.touch()
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.build_modules()

        paths = list(kunit.MODULES_WITH_FCST)
        index = paths.index("fcst/fcst.ko")
        module = self.work / paths[index]
        module.touch()
        self.modules.insert(index, dict(name="fcst", path=str(module), vermagic="release SMP",
                                        suites=["scst-FCST-response"],
                                        selected_suites=["scst-FCST-response"]))
        self.inventory["order"].insert(index, "fcst")
        self.paths.write_text("\n".join(paths))
        self.receipt()
        self.live()
        self.saved()
        self.assertEqual(self.built["modules"], paths)
        self.built["modules"] = list(kunit.MODULES)
        with self.assertRaisesRegex(ValueError, "build outputs"):
            kunit.verify_build(self.build, self.cfg, 0, self.built)

    def test_fcst_inventory_rejects_an_extra_or_misplaced_module(self):
        paths = list(kunit.MODULES_WITH_FCST)
        self.paths.write_text("\n".join(paths))
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.build_modules()
        source = self.work / "fcst/kunit/ft_response_test.c"
        source.parent.mkdir(parents=True)
        source.touch()
        paths.append(paths.pop(paths.index("fcst/fcst.ko")))
        self.paths.write_text("\n".join(paths))
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.build_modules()

    def test_worker_compares_each_module_with_its_source_before_selection(self):
        scripts = self.work / "scripts/kunit"
        scripts.mkdir(parents=True)
        (scripts / "inventory.py").write_text(
            "def source_suites(paths): return {p.stem: p.read_text() for p in paths}\n")
        (scripts / "run.py").write_text(
            "def module_info(path):\n"
            "    return dict(name=path.stem, labels={'scst-VDISK-io': 'VDISK'})\n"
            "def load_composites(): return {'IO': {'labels': ['VDISK']}}\n"
            "def select_modules(modules, labels, composites):\n"
            "    assert labels == ['IO'] and labels[0] in composites\n"
            "    return modules\n")
        source = self.work / f"scst/src/dev_handlers/kunit/vdisk/{SUITE}.c"
        source.parent.mkdir(parents=True)
        source.write_text("VDISK")
        args = dict(paths=["scst/src/dev_handlers/scst_vdisk.ko"], group="IO")
        data = kunit.native(self.work, "inventory", **args)
        self.assertEqual(data["order"], ["scst_vdisk"])
        self.assertEqual(data["composite_labels"], {"IO": {"labels": ["VDISK"]}})
        source.write_text("USER")
        with self.assertRaisesRegex(ValueError, "source registrations"):
            kunit.native(self.work, "inventory", **args)

    def saved(self, collecting=False):
        with patch.object(kunit, "native", side_effect=AssertionError("ran SCST on reuse")):
            verify_artifacts(self.work, self.root, [self.built, self.row], self.cfg, PROJECT,
                             self.plan, drivers=None, collecting=collecting)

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

    def test_inventory_must_come_from_the_same_run_and_kernel(self):
        self.receipt()
        self.live()
        for field, altered in (("started_at_ns", 456), ("kernel", "other"),
                               ("remote", "/other/run")):
            with self.subTest(field=field), patch.dict(self.cfg, {field: altered}):
                with self.assertRaises(ValueError):
                    self.saved()

    def test_a_dependency_without_its_own_suites_cannot_replace_a_suite_owner(self):
        self.modules[0]["suites"] = []
        with self.assertRaisesRegex(ValueError, "suite ownership"):
            self.build_modules()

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
                       dict(kunit_state="retained"), dict(commands=self.result["commands"][:-1]),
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
