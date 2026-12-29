"""Collect and reuse complete SCST plans using only local synthetic reports."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.check.common import dump, git, read_object
from ori.check.history import lookup, verify_collected
from tests.check.scst_fixtures import PROJECT, SUITE, ReportFixture


class SCSTHistory(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(tmp / "state")))
        self.repo = tmp / "scst"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.org")
        rules = self.repo / "scripts/policy"
        (rules / "checkpatch").mkdir(parents=True)
        dump(rules / "project.json", dict(version=1, name="scst", analyzers=["checkpatch"],
                                          scopes=dict(src=["scst/src"])))
        dump(rules / "checkpatch/config.json", dict(scope="src", coverage="Core sources",
                                                   strict=True, max_line_length=100))
        (self.repo / "scst/src").mkdir(parents=True)
        (self.repo / "scst/src/scst_main.c").write_text("int scst;\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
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
            ("checkpatch/invocation.tar.zst", "checkpatch"),
        ):
            with self.subTest(path=path):
                full = self.reports.save()
                (full / path).write_text("{}")
                with self.assertRaises((ValueError, KeyError)):
                    lookup(self.repo, self.reports.root, self.reports.head, "check",
                           project=PROJECT)
                summary = read_object(full / "summary.json")
                verify_collected(self.repo, full, summary, project=PROJECT,
                                 drivers=self.reports.kit)
                lost = [r["name"] for r in summary["stages"] if r.get("evidence_lost")]
                self.assertEqual(lost, [stage])
