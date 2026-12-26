"""Overall verdicts and native diagnostics in full report comparisons."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori_check.common import dump

from tests.check.compare_reports import compare, inventory, kunit_case, read


class VerdictTests(unittest.TestCase):
    def test_macro_coverage_limits_affect_comparability(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limits = dict(added=[], removed=[], changed=[], comparable=True)
        changes = dict(differences=[], changes=[], native_delta={}, coverage_limits=limits)
        audit = {"coccicheck": dict(comparison=changes)}
        with (patch("tests.check.compare_reports.inventory", return_value={}),
              patch("tests.check.compare_reports.audits", return_value=audit)):
            self.assertFalse(compare(folder, folder))
            limits["comparable"] = False
            self.assertTrue(compare(folder, folder))
            limits.update(comparable=True, changed=["different rule"])
            self.assertTrue(compare(folder, folder))

    def test_changed_rule_exclusions_make_two_audits_different(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        skipped = dict(added=[], removed=[])
        changes = dict(differences=[], changes=[], native_delta={}, skipped_rules=skipped)
        audit = {"coccicheck": dict(comparison=changes)}
        with (patch("tests.check.compare_reports.inventory", return_value={}),
              patch("tests.check.compare_reports.audits", return_value=audit)):
            self.assertFalse(compare(folder, folder))
            for key in skipped:
                with patch.dict(skipped, {key: ["rule.cocci"]}):
                    self.assertTrue(compare(folder, folder))

    def test_equal_skip_counts_cannot_hide_a_different_skipped_test(self):
        first = "    ok 1 alloc"
        second = "    ok 2 free"
        skip = " # SKIP no disk"
        self.assertNotEqual([kunit_case(first + skip), kunit_case(second)],
                            [kunit_case(first), kunit_case(second + skip)])
        self.assertEqual(kunit_case(first + skip), (4, "ok # SKIP no disk", "1", "alloc"))
        self.assertNotEqual(kunit_case(first + skip), kunit_case(first + " # SKIP"))
        self.assertEqual(kunit_case(first), kunit_case(first + " # time=0.1s"))

    def test_comparison_uses_stage_evidence_and_checks_ktap_inventory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        dump(root / "assignment.json", dict(remote="/vm"))
        dump(root / "input.json", dict(project="app"))
        raw = root / "kunit-run/guest"
        path = raw / "ktap/sample.ktap"
        path.parent.mkdir(parents=True)
        path.write_text("    ok 1 first\nok 1 sample\n")
        guest = dict(name="kunit-run", state="PASS", reports=["kunit-run/guest/ktap/sample.ktap"],
                     kunit=dict(status="PASS", suite_count=1, counts={"passed": 1}))
        command = dict(name="test-custom", state="PASS", result={"tests": 3})
        summary = dict(state="PASS", errors=[], stages=[guest, command])
        dump(root / "summary.json", summary)
        dump(raw / "result.json", {"suites": [{"name": "sample"}]})
        initial = inventory(root)
        dump(raw / "result.json", {"suites": ["sample"]})
        self.assertEqual(inventory(root), initial)
        path.write_text("    ok 1 second\nok 1 sample\n")
        self.assertNotEqual(inventory(root)["kunit.inventory"], initial["kunit.inventory"])
        command["result"]["tests"] += 1
        dump(root / "summary.json", summary)
        self.assertNotEqual(inventory(root)["test-custom.result"], initial["test-custom.result"])
        path.write_text("    ok 1 second\n")
        with self.assertRaisesRegex(ValueError, "top-level KTAP"):
            inventory(root)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "suite inventory"):
            inventory(root)

    def test_equal_stage_states_do_not_hide_a_failed_run(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        before, after = root / "before", root / "after"
        summary = dict(state="PASS", errors=[], stages=[
            dict(name="kunit-build", state="PASS", warnings=0),
            dict(name="sparse", state="PASS"),
        ])
        for folder in (before, after):
            folder.mkdir()
            dump(folder / "assignment.json", dict(remote="/vm/" + folder.name))
            dump(folder / "input.json", dict(snapshot="head",
                                              head="head", tree="tree",
                                              working_changes=[]))
            dump(folder / "summary.json", summary)

        def check(*expected):
            with (patch("tests.check.compare_reports.native_checks"),
                  patch("tests.check.compare_reports.audits", return_value={})):
                self.assertEqual(compare(before, after), bool(expected))
            self.assertEqual(read(after / "equivalence.json")["different"], sorted(expected))

        check()
        def errors(path):
            return [dict(kind="infrastructure", message=message)
                    for message in ("cleanup failed at /vm/" + path, "lost connection")]

        summary.update(state="FAIL", errors=errors("after"))
        dump(after / "summary.json", summary)
        check("run.state", "run.issues")
        dump(before / "summary.json", {**summary, "errors": errors("before")[::-1]})
        check()
        summary["stages"][1].update(evidence_lost=True, missing_artifacts=["sparse/console.log"])
        dump(after / "summary.json", summary)
        check("stage_evidence")
        dump(after / "harness-error.json", dict(reason="failed to finalize"))
        check("stage_evidence", "run.harness_error")
