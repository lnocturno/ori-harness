"""Public OSA-K contracts exercised with the pinned kit."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from integrations import osa_k
from integrations.osa_k import cli, compilation, discovery
from integrations.osa_k import reports as evidence
from ori.check import controller, worker
from ori.check.common import dump, git, oid, read_object
from ori.check.profile import Host
from ori.check.report import analyzer_details
from ori.osak import analyzers
from ori.osak.inventory import inventory as host_inventory
from tests.check.check_fixtures import KIT, fixture, observation, probe, validation
from tests.check.test_source import init


class Environment(unittest.TestCase):
    def test_mixed_example_shares_a_relocatable_export_across_three_consumers(self):
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = shutil.copytree(KIT / "examples/mixed", stage / "project")
        init(root)
        git(root, "add", ".")
        git(root, "commit", "-qm", "example")
        name = "example-mixed"
        project = Mock(name="project", config_dir="scripts/analyzers")
        project.name = name
        project.checks = fixture("osak:lib").checks
        inventory = discovery.validate(KIT, root, name)
        data = analyzers.resolve_scans(project, inventory, KIT, root)
        run = project.checks.plan(name, data).resolve(None)
        self.assertEqual(run.shared.consumers, {"cppcheck", "clang-tidy", "csa"})
        output = stage / "worker"
        output.mkdir()
        database = output / "compile_commands.json"
        targets = data["targets"]
        with patch.dict(os.environ, CC="cc"):
            build = compilation.requested_build(data["build_variables"], os.environ)
            self.assertEqual(build, {"CC": "cc"})
            result = compilation.export(KIT, root, name, database, targets, build=build)
        self.assertGreater(result["total_commands"], result["unique_sources"])
        (output / "build.log").unlink()
        database = output.rename(stage / "copied") / database.name
        verified = compilation.verify_export(KIT, name, database, targets, build=build)
        self.assertEqual(verified, result)
        with self.assertRaisesRegex(ValueError, "CC"):
            compilation.verify_export(KIT, name, database, targets, build={"CC": ""})
        for tool in run.shared.consumers:
            cmd = analyzers.command(project, tool, KIT, stage, database=database)
            self.assertEqual(cmd[cmd.index("--compile-commands") + 1], str(database))
            self.assertEqual(cmd[cmd.index("--compile-manifest") + 1],
                             str(database.with_name("export.json")))
        original = database.read_bytes()
        database.write_bytes(original + b" ")
        with self.assertRaises(ValueError):
            compilation.verify_export(KIT, name, database, targets, build=build)
        database.write_bytes(original)
        manifest = database.with_name("export.json")
        changed = read_object(manifest)
        changed["command_targets"].reverse()
        dump(manifest, changed)
        with self.assertRaises(ValueError):
            compilation.verify_export(KIT, name, database, targets, build=build)

    def test_project_plan_owns_selected_targets_and_export_scope(self):
        data = validation()
        entry = data["plan"]["checks"]["csa"]
        entry["targets"] = {"all": "module"}
        expected = dict(data.pop("plan"), checks={"csa": entry}, consumers=["csa"],
                        export_scope="module")
        project = fixture("osak:app")
        with patch.object(cli, "verified", return_value=expected) as call:
            resolved = analyzers.resolve_scans(project, data, KIT, Path("/src"), ["csa"])
            self.assertEqual(resolved["plan"], expected)
            arguments = call.call_args.args[0]
            self.assertEqual(arguments[1:3], ["project", "plan"])
            self.assertEqual(arguments[-2:], ["--analyzer", "csa"])
        for change in (dict(schema_version=True), dict(export_scope="unknown"),
                       dict(consumers=[]), dict(checks={})):
            with self.assertRaises(ValueError):
                discovery.validate_plan(dict(expected, **change), data, {"csa"})

    def test_full_plan_requires_explicit_job_limits_and_build_declarations(self):
        data = validation()
        plan = data.pop("plan")
        names = data["analyzers"]
        with self.assertRaises(ValueError):
            discovery.validate_plan(plan, dict(data, build_variables="CC"), names)
        row = plan["checks"]["csa"]
        del row["max_jobs"]
        with self.assertRaisesRegex(ValueError, "max_jobs"):
            discovery.validate_plan(plan, data, names)
        for limit in (True, 0, -1, 1.5, "1"):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "max_jobs"):
                row["max_jobs"] = limit
                discovery.validate_plan(plan, data, names)

    def test_probe_requires_an_observation_and_resolved_headers(self):
        data = probe(["csa"])
        entry = data["analyzers"]["csa"]
        self.assertEqual(analyzers.checked_observation(data, "csa", "app"), "b" * 64)
        for edit in (dict(deferred=["header/declared.h"]), dict(observed_sha256=""),
                     dict(observed_sha256=None), dict(operations=["build_context"])):
            changed = dict(data, analyzers={"csa": dict(entry, **edit)})
            with self.assertRaises(ValueError):
                analyzers.checked_observation(changed, "csa", "app")
        invalid = dict(kind="configuration", state="invalid", name="project", message="broken")
        with self.assertRaisesRegex(ValueError, "configuration/invalid"):
            discovery.verify_probe(dict(data, errors=[invalid], analyzers={}, project=None),
                                   ["csa"], validation(), 2)
        for version in (True, 1.0, 2):
            with self.assertRaises(ValueError):
                discovery.verify_probe(dict(data, schema_version=version), ["csa"], validation())

    def test_reuse_needs_matching_observations_before_and_after_export(self):
        project = fixture("osak:app")
        host = Host("worker", 4, 8, None, None)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digest = "a" * 64
        receipt = dict(head="head", snapshot="head", options=dict(only=["cppcheck"], timeout=60),
                       osa_k="kit", osa_k_project=validation(), remote="/tmp/ori-check.old",
                       observations=observation(["cppcheck"]))
        dump(folder / "summary.json", dict(stages=[
            dict(name="analyzer-build", jobs=8),
            dict(name="cppcheck", jobs=4, compiler_observation=digest)]))

        def confirm():
            controller.confirm_environment(folder, folder, receipt, project, host, "osak")

        with (patch.object(analyzers, "analyzer_source") as kit,
              patch.object(controller, "workspace", return_value=nullcontext(receipt["remote"])),
              patch.object(controller, "sync"), patch.object(controller, "prepare_transfer"),
              patch.object(controller, "probe_scans",
                           return_value=observation(["cppcheck"])) as first,
              patch.object(controller.sp, "check_output") as second):
            kit.return_value.commit = "kit"
            second.return_value = json.dumps({"cppcheck": digest})
            confirm()
            second.return_value = json.dumps({"cppcheck": "f" * 64})
            with self.assertRaisesRegex(ValueError, "changed compiler"):
                confirm()
            second.reset_mock()
            first.return_value["cppcheck"]["observed_sha256"] = "d" * 64
            with self.assertRaisesRegex(ValueError, "changed OSA-K"):
                confirm()
            second.assert_not_called()

    def test_missing_checkpatch_dependency_blocks_the_scan(self):
        data = probe(["checkpatch"])
        row = data["analyzers"]["checkpatch"]
        row.update(observed_sha256=None, deferred=[], errors=[
            dict(kind="tool_dependency", state="missing", name="JSON::PP",
                 message="Perl cannot load the JSON encoder"),
        ])
        with self.assertRaisesRegex(ValueError, "tool_dependency/missing JSON::PP"):
            discovery.verify_probe(data, ["checkpatch"], {"project": "app"}, 2)

    def test_live_reprobe_reconstructs_the_producer_request_before_scanning(self):
        project = fixture("osak:app")
        for value in ("", None, "changed"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "src").mkdir()
                dump(root / "shared.json", dict(build={"KUNIT_LOG": "", "BUILD_JOBS": "8"}))
                dump(root / "inputs.json", dict(owner="kunit", jobs={"csa": 2}, build_jobs=8,
                                                build_variables=["KUNIT_LOG", "BUILD_JOBS"],
                                                overrides=[]))
                env = {} if value is None else {"KUNIT_LOG": value, "OTHER": "ignored"}
                with (patch.object(worker, "stage_environment", return_value=env),
                      patch.object(analyzers, "compiler_probe", return_value="digest") as probe):
                    if value == "":
                        self.assertEqual(worker.reprobe(root, project), {"csa": "digest"})
                        self.assertEqual(probe.call_args.args[-1]["BUILD_JOBS"], "2")
                    else:
                        with self.assertRaisesRegex(ValueError, "changed compiler build inputs"):
                            worker.reprobe(root, project)
                        probe.assert_not_called()

    def test_verification_diagnostics_survive_exit_two(self):
        failure = dict(analyzer="cppcheck", code="analysis_failed", message="command failed",
                       profile="ks", batch=2, input="module.c", native_status=7, log="batch.log")
        for state in ("invalid", "interrupted", "expectation_failed", "incomplete"):
            record = dict(schema_version=1, state=state, message="unconfirmed",
                          failures=[failure] if state == "incomplete" else [])
            proc = subprocess.CompletedProcess([], 2, json.dumps(record).encode(), b"")
            with patch.object(osa_k.sp, "run", return_value=proc), self.assertRaisesRegex(
                    ValueError, state) as error:
                cli.verified(["osa-k", "report", "verify"], status=2,
                             rejection=evidence.rejection)
            if state == "incomplete":
                for field in ("ks", "batch=2", "module.c", "native_status=7", "batch.log"):
                    self.assertIn(field, str(error.exception))

    def test_source_scan_ignores_unselected_project_operations(self):
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = shutil.copytree(KIT / "examples/source", stage / "project")
        init(root)
        path = root / "scripts/analyzers/project.json"
        config = read_object(path)
        config["ops"] = dict(commands=dict(build_context=dict(command=["./missing-context"])))
        dump(path, config)
        git(root, "add", ".")
        git(root, "commit", "-qm", "source-only check")
        name = config["name"]
        project = Mock(name="project", config_dir="scripts/analyzers")
        project.name = name
        project.checks = fixture("osak:lib").checks
        inventory = discovery.validate(KIT, root, name)
        data = analyzers.resolve_scans(project, inventory, KIT, root, ["checkpatch"])
        self.assertEqual(set(data["plan"]["checks"]), {"checkpatch"})
        self.assertEqual(data["plan"]["consumers"], [])
        spec = inventory["capabilities"]["checkpatch"]["requirements"]
        scans = {"checkpatch": spec}
        tool = host_inventory(os.environ, scans, versions=False)["checkpatch"]
        self.assertEqual(tool["state"], "READY")
        self.assertIsNone(tool["path"])
        cmd = discovery.probe_command(KIT / "osa-k", root, project, scans)
        proc = subprocess.run(cmd, cwd=root, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        discovery.verify_probe(json.loads(proc.stdout), scans, data)

    def test_findings_and_corrupt_archive_use_the_public_reader(self):
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = stage / "project"
        init(root)
        rules = root / "scripts/analyzers"
        (rules / "checkpatch").mkdir(parents=True)
        dump(rules / "project.json", dict(version=1, name="sample", analyzers=["checkpatch"],
                                          scopes=dict(src=["src"])))
        dump(rules / "checkpatch/config.json", dict(scope="src", coverage="All sample sources",
                                                   strict=True, max_line_length=100))
        (root / "src").mkdir()
        (root / "src/sample.c").write_text("// SPDX-License-Identifier: GPL-2.0\nint x=1;\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", "source")
        cfg = dict(project="sample", snapshot=oid(root), osa_k=oid(KIT))
        cmd = cli.command(KIT, "sample", "checkpatch", stage / "invocation")
        proc = subprocess.run(cmd, cwd=root, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        evidence.pack(KIT, stage)
        moved = (stage / evidence.ARCHIVE).rename(stage / "moved.tar.zst")
        report = evidence.verify_report(KIT, moved, "checkpatch", cfg, status=1)
        text, = evidence.examples(report["diagnostics"])
        self.assertIn("src/sample.c:2", text)
        self.assertIn("SPACING", text)
        for wrong in (dict(snapshot="0" * 40), dict(osa_k="0" * 40)):
            with self.assertRaises(ValueError):
                evidence.verify_report(KIT, moved, "checkpatch", dict(cfg, **wrong), status=1)
        with self.assertRaises(ValueError):
            evidence.verify_report(KIT, moved, "checkpatch", cfg, status=0)
        moved.write_bytes(moved.read_bytes()[:64])
        with self.assertRaises(ValueError):
            evidence.verify_report(KIT, moved, "checkpatch", cfg, status=1)

    def test_timings_show_occupancy_and_slowest_work_without_a_total(self):
        work = dict(workers=dict(jobs=4, tasks=9, slot_seconds=25, wall_seconds=10))
        timing = dict(invocation=dict(planning=dict(wall_seconds=2)), analyzer=work,
                      slowest_operations=[dict(kind="batch", name="cli batch 3", wall_seconds=7),
                                          dict(kind="rule", name="r4", wall_seconds=4)])
        text = "\n".join(analyzer_details(dict(
            osa_k_timing=timing, occurrences=dict(total=5, active=0, suppressed=5))))
        self.assertIn("5 total, 0 active, 5 suppressed", text)
        self.assertIn("2.5/4", text)
        self.assertIn("cli batch 3", text)
        self.assertIn("r4:", text)
        self.assertIn("planning 2.00s", text)
