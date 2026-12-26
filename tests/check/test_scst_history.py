"""Collect and reuse complete SCST plans using only local synthetic reports."""

import tempfile
import unittest
from pathlib import Path

from ori_check.common import git, read_object
from ori_check.history import lookup, verify_collected

from tests.check.scst_fixtures import PROJECT, SUITE, ReportFixture


class SCSTHistory(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = tmp / "scst"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.org")
        git(self.repo, "commit", "-qm", "base", "--allow-empty")
        git(self.repo, "commit", "-qm", "snapshot", "--allow-empty")
        self.reports = ReportFixture(self.repo, tmp / "reports")

    def test_failed_scst_guest_requires_its_build_log_on_reuse(self):
        failed = self.reports.save(failed="kunit-run")
        (failed / "kunit-build/console.log").unlink()
        with self.assertRaises(OSError):
            lookup(self.repo, self.reports.root, self.reports.head, "check", project=PROJECT)

    def test_collection_and_reuse_require_native_ktap_and_style_reports(self):
        for path, stage in (
            (f"kunit-run/guest/ktap/{SUITE}.ktap", "kunit-run"),
            ("kunit-run/guest/result.json", "kunit-run"),
            ("lint/result.json", "lint"),
        ):
            with self.subTest(path=path):
                full = self.reports.save()
                (full / path).write_text("{}")
                with self.assertRaises((ValueError, KeyError)):
                    lookup(self.repo, self.reports.root, self.reports.head, "check",
                           project=PROJECT)
                summary = read_object(full / "summary.json")
                verify_collected(self.repo, full, summary, project=PROJECT)
                lost = [r["name"] for r in summary["stages"] if r.get("evidence_lost")]
                self.assertEqual(lost, [stage])
