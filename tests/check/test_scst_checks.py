"""Keep SCST style evidence separate from optional analysis."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.osa_k import compilation
from ori.check.common import dump
from ori.check.worker import base_environment, stage_environment
from ori.osak import analyzers
from tests.check.check_fixtures import DATABASE_USERS, validation
from tests.check.scst_fixtures import CHECKS, PROJECT


class SCSTPlan(unittest.TestCase):
    def test_guest_and_all_analyzers_are_independent(self):
        tests = CHECKS.plan("scst")
        self.assertEqual(set(tests.resolve(None).stages),
                         {"lint", "checkpatch", "userspace", "kunit-build", "kunit-run"})
        self.assertTrue(tests.needs_drivers(None))

        project = PROJECT.for_osak()
        data = validation("scst")
        planner = project.checks.plan("scst", data)
        plan = planner.resolve(None)
        self.assertEqual(plan.scans, set(data["analyzers"]))
        self.assertEqual(set(plan.stages), plan.scans | {"analyzer-build"})
        self.assertEqual(plan.shared.consumers, DATABASE_USERS)
        self.assertEqual(plan.coverage.scope(None), "osak")
        self.assertFalse(plan.guest)
        self.assertIsNone(planner.resolve(["smatch"]).shared)
        with self.assertRaises(ValueError):
            planner.validate_selection(["tests"])
        cmd = analyzers.command(project, "smatch", Path("/kit"), Path("/reports"))
        self.assertEqual(cmd[cmd.index("--config-dir") + 1], "scripts/policy")
        self.assertIn("--require-coverage", cmd)

    def test_scst_requires_all_kunit_sources_and_userspace_on_reuse(self):
        checks = PROJECT.for_osak().checks
        build = compilation.requested_build(["KUNIT_TEST", "KUNIT_LABEL"],
                                            checks.scans.environment("release"))
        self.assertEqual(build, {"KUNIT_TEST": "y", "KUNIT_LABEL": "ALL"})
        cfg = dict(snapshot="scst", osa_k="kit")
        producer = dict(variables=build, project=dict(commit="scst", clean=True),
                        kit=dict(commit="kit", clean=True))
        export = dict(kernel_commands=9, userspace_commands=4, producer=producer)
        analyzers.check_producer(export, cfg, checks.scans)
        for field in ("kernel_commands", "userspace_commands"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "userspace"):
                analyzers.check_producer({**export, field: 0}, cfg, checks.scans)
        for variables in ({}, dict(build, KUNIT_TEST="n"), dict(build, KUNIT_LABEL="TM")):
            producer["variables"] = variables
            with self.subTest(variables=variables), self.assertRaisesRegex(ValueError, "KUnit"):
                analyzers.check_producer(export, cfg, checks.scans)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "src"
        self.src.mkdir()
        self.log = self.root / "console.log"
        self.snapshot = "a" * 40

    def test_native_style_report_must_cover_the_selection_and_match_wrapper(self):
        from importlib import import_module
        evidence = import_module(PROJECT.check_adapter.__name__ + ".evidence")
        source = self.src / ".cache/lint/scs_lint.json"
        source.parent.mkdir(parents=True)
        files = ["scst/src/core.c", "scst/include/core.h"]
        report = dict(tool="scs_lint", outcome="clean", exit_code=0, remaining=0,
                      selected_files=files, checked_files=files, diagnostics=[])

        def result(status, **changes):
            dump(source, dict(report, **changes))
            evidence.collect_style(self.src, self.root, status)
            return evidence.style(self.root, status, self.snapshot)

        self.log.write_text("0 violation(s), 2 file(s) checked\n")
        self.assertEqual(result(0)["files"], 2)
        for edit in (dict(outcome="skipped"), dict(selected_files=[], checked_files=[]),
                     dict(checked_files=files[:1]), dict(remaining=False), dict(outcome="findings"),
                     dict(exit_code=2), dict(failures=["parse error"])):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                result(0, **edit)
        report.update(outcome="findings", remaining=1, exit_code=1,
                      diagnostics=[dict(native="core.c:1: error", rule="SCS.1")])
        with self.assertRaisesRegex(ValueError, "summary"):
            result(1)
        self.log.write_text("1 violation(s), 2 file(s) checked\n")
        self.assertEqual(result(1)["findings"], 1)
        with self.assertRaisesRegex(ValueError, "verdict"):
            result(0)

    def test_lint_tools_and_kernel_overrides_stay_on_the_worker(self):
        tools = {"bash", "sh", "shellcheck", "gofmt", "perl", "uv", "conform"}
        self.assertFalse(PROJECT.prerequisites.tools)
        self.assertEqual(set(CHECKS.lint_tools), tools)
        self.assertLessEqual(tools, set(CHECKS.worker_tools))
        self.assertFalse(PROJECT.for_osak().checks.lint_tools)
        self.assertFalse(PROJECT.lint.unset_env)
        for checks in (CHECKS, PROJECT.for_osak().checks):
            self.assertEqual(checks.kernel_tree_env, ("KDIR", "KVER"))
            self.assertFalse({"LK_BUILD_DIR", "LK_RHEL_SRC_DIR", "TARGET_DIST"}
                             .intersection(checks.worker_env))

    def test_scst_enables_all_suites_only_for_analyzer_inputs(self):
        checks = PROJECT.for_osak().checks
        with patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True):
            scans = stage_environment(self.root, checks)
            base = base_environment(self.root, checks)
        self.assertEqual(scans["KUNIT_TEST"], "y")
        self.assertEqual(scans["KUNIT_LABEL"], "ALL")
        self.assertNotIn("KUNIT_TEST", base)
        self.assertNotIn("KUNIT_LABEL", base)
