"""ProjectOps discovery, immutable shared builds and the public evidence boundary."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations import osa_k
from integrations.osa_k import compilation
from integrations.osa_k import reports as kit_reports
from ori.check.common import dump, read_object
from ori.osak import analyzers
from tests.check.check_fixtures import (
    DATABASE_USERS,
    KIT,
    archive,
    fixture,
    read_export,
    read_response,
    resolved,
    scan_only_validation,
    validation,
    write_scans,
)


def scan_checks():
    return fixture("osak:lib").checks


class Discovery(unittest.TestCase):
    def test_discovery_rejects_unusable_inventory(self):
        data = validation()
        for change in (dict(schema_version=3), dict(schema_version=1.0), dict(config_version=True),
                       dict(project="other"), dict(analyzers=["sparse"]),
                       dict(compile_scopes="all"),
                       dict(capabilities=dict(data["capabilities"], csa={}))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture("osak:app").checks.plan("app", dict(data, **change))

    def test_checkpatch_needs_no_operations_targets_or_export(self):
        data = dict(scan_only_validation("checkpatch"), project="sample")
        planner = scan_checks().plan("sample", resolved(data))
        for selected in (None, ["checkpatch"]):
            plan = planner.resolve(selected)
            self.assertEqual(plan.tasks, ["checkpatch"])
            self.assertEqual(plan.coverage.scope(selected), "selected" if selected else "osak")
            self.assertIsNone(plan.shared)

    def test_plan_follows_the_entire_enabled_inventory(self):
        checks = scan_checks()
        data = dict(scan_only_validation(), project="sample")
        self.assertEqual(checks.plan("sample", resolved(data)).resolve(None).tasks,
                         ["coccicheck"])
        data["analyzers"].append("checkpatch")
        data["capabilities"].update(scan_only_validation("checkpatch")["capabilities"])
        plan = checks.plan("sample", resolved(data))
        self.assertEqual(plan.resolve(None).tasks, ["checkpatch", "coccicheck"])
        self.assertEqual(plan.resolve(["coccicheck"]).tasks, ["coccicheck"])
        data["capabilities"]["checkpatch"]["selectors"] = ["base"]
        with self.assertRaisesRegex(ValueError, "checkpatch does not support full analysis"):
            checks.plan("sample", resolved(data)).resolve(None)

    def test_kbuild_scans_can_target_a_different_kernel_without_export(self):
        data = dict(scan_only_validation("checkpatch"), project="sample")
        for tool in ("sparse", "smatch"):
            data["analyzers"].append(tool)
            data["capabilities"][tool] = validation()["capabilities"][tool]
        plan = scan_checks().plan("sample", resolved(data))
        full = plan.resolve(None)
        self.assertEqual(full.scans, {"checkpatch", "sparse", "smatch"})
        self.assertIsNone(full.shared)
        tools = dict.fromkeys(("git", "python3", "gcc", "sparse", "smatch",
                               "make"), True)
        caps = dict(tools=tools, python_zstd=True, kernel_devel="matching",
                    analyzers={name: dict(state="READY") for name in full.scans},
                    private_mounts=False)
        self.assertFalse(plan.host_issues(caps, full.tasks))
        self.assertFalse(plan.host_issues(dict(caps, kernel_devel=None), full.tasks))
        host = dict(caps, tools=dict(tools, make=None))
        self.assertTrue(plan.host_issues(host, ["sparse", "smatch"]))
        self.assertFalse(plan.host_issues(host, ["checkpatch"]))

    def test_plan_shares_one_export_only_for_the_enabled_consumers(self):
        checks = scan_checks()
        data = dict(validation(), project="sample")
        data["analyzers"].append("checkpatch")
        data["capabilities"].update(scan_only_validation("checkpatch")["capabilities"])
        planner = checks.plan("sample", resolved(data))
        run = planner.resolve(None)
        self.assertEqual(run.scans, set(data["analyzers"]))
        self.assertEqual(run.tasks.count("analyzer-build"), 1)
        self.assertEqual(run.shared.consumers, DATABASE_USERS)
        with self.assertRaises(ValueError):
            planner.resolve(["analyzers"])
        self.assertIsNone(planner.resolve(["checkpatch"]).shared)
        self.assertEqual(planner.resolve(["cppcheck"]).tasks, ["analyzer-build", "cppcheck"])

    def test_scan_names_cannot_shadow_jobs_or_name_paths(self):
        checks = scan_checks()
        for name in ("kunit", "analyzer-build", "kunit-run"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "unknown checks"):
                checks.plan("sample").validate_selection([name], pending=True)
        for name in ("kunit", "analyzer-build", "../unexpected"):
            data = dict(scan_only_validation(), project="sample")
            data.update(analyzers=[name], capabilities={name: data["capabilities"]["coccicheck"]})
            with self.subTest(name=name), self.assertRaises(ValueError):
                checks.plan("sample", resolved(data)).resolve(None)


class SharedContext(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(kit_reports, "verified", read_response))
        self.enterContext(patch("integrations.osa_k.compilation.verified", read_export))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = dict(project="app", snapshot="f" * 40, started_at_ns=123)
        self.project = fixture("osak:app")
        self.build = self.root / "analyzer-build"
        write_scans(self.root, self.cfg, {"analyzer-build", *DATABASE_USERS})
        self.receipt = read_object(self.build / "shared.json")
        self.export = self.build / "export.json"

    def verify(self, name="csa"):
        archive(self.root / name)
        analyzers.verify_native_report(self.project, name, self.root / name, self.cfg,
                                       drivers=KIT, database_stage="analyzer-build")

    def test_transferred_pair_is_sufficient_and_each_consumer_requires_it(self):
        (self.build / "build.log").unlink()
        for name in DATABASE_USERS:
            self.verify(name)
        self.export.unlink()
        for name in DATABASE_USERS:
            with self.subTest(name=name), self.assertRaises(FileNotFoundError):
                self.verify(name)

    def test_verify_passes_the_exact_producer_request(self):
        inputs = {"KUNIT_LOG": "", "KUNIT_LABEL": "A=B"}
        path = self.root / "csa/invocation/response.json"
        response = read_object(path)
        response["compilation"]["producer"]["variables"] = inputs
        dump(path, response)
        for directory in (self.build, self.root / "csa"):
            dump(directory / "shared.json", dict(self.receipt, build=inputs))
        with (patch.object(kit_reports, "verified", wraps=read_response) as verify,
              patch.object(compilation, "verified", wraps=read_export) as pair):
            self.verify()
            for check in (pair, verify):
                check.assert_called_once()
                args = check.call_args.args[0]
                values = [args[i + 1] for i, arg in enumerate(args) if arg == "--expect-build"]
                self.assertEqual(values, ["KUNIT_LABEL=A=B", "KUNIT_LOG="])
                self.assertEqual(args[args.index("--compile-manifest") + 1], str(self.export))

    def test_export_consumers_require_verified_compilation_for_the_selected_scope(self):
        path = self.root / "csa/invocation/response.json"
        response = read_object(path)
        for compilation_info in (None, dict(response["compilation"], scope="module")):
            dump(path, dict(response, compilation=compilation_info))
            with self.assertRaisesRegex(ValueError, "compilation scope"):
                self.verify()

    def test_reverify_the_pair_once_per_offline_pass(self):
        with patch.object(compilation, "verify_export", wraps=compilation.verify_export) as check:
            for _ in range(2):
                verified = set()
                for name in DATABASE_USERS:
                    archive(self.root / name)
                    analyzers.verify_native_report(
                        self.project, name, self.root / name, self.cfg, drivers=KIT,
                        database_stage="analyzer-build", verified=verified,
                    )
            self.assertEqual(check.call_count, 2)

    def test_same_size_manifest_with_swapped_labels_is_not_reusable(self):
        original = self.export.read_bytes()
        data = json.loads(original)
        data["command_targets"].reverse()
        dump(self.export, data)
        self.assertEqual(len(original), self.export.stat().st_size)
        with self.assertRaisesRegex(ValueError, "context mismatch"):
            self.verify()

    def test_snapshot_kit_and_build_attempt_are_pinned(self):
        for change in (dict(started_at_ns=122), dict(snapshot="b" * 40), dict(osa_k="b" * 40)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                analyzers.verify_pair(KIT, self.build, self.receipt, dict(self.cfg, **change),
                                      self.project.checks.scans)


class Reports(unittest.TestCase):
    def test_audit_baseline_uses_the_public_cli_and_preserves_unobserved_declarations(self):
        data = dict(schema_version=1, analyzer="csa", project="app", comparison={},
                    native_declarations=[dict(matches=None, state="unobservable")])
        with patch.object(osa_k.sp, "run") as invoke:
            invoke.return_value.returncode = 0
            invoke.return_value.stdout = json.dumps(data)
            self.assertEqual(kit_reports.audit(Path("/kit"), "app", "csa", Path("/new"),
                                              baseline=Path("/old")), data)
            self.assertEqual(invoke.call_args.args[0], [
                "/kit/osa-k", "policy", "audit", "csa", "--run", "/new",
                "--baseline", "/old", "--format", "json",
            ])
            invoke.return_value.stdout = json.dumps(dict(data, schema_version=2))
            with self.assertRaisesRegex(ValueError, "v1"):
                kit_reports.audit(Path("/kit"), "app", "csa", Path("/new"))
