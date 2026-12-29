"""Plan invariants independent of any particular build system."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ori.check import kunit, preview
from ori.check.commands import unittest_count
from ori.check.plan import Coverage, Job, RunPlan, SharedBuild, Stage
from ori.check.project import ProjectChecks, assignment_key
from ori.check.report import outcome
from ori.osak import analyzers
from ori.osak.plan import OsaKPlan
from projects import Project, manifest
from tests.check.check_fixtures import fixture, validation


def passed(name):
    return dict(name=name, state="PASS", exit_code=0, warnings=0)


class CheckPlanTest(unittest.TestCase):
    def test_every_project_has_a_single_mandatory_plan(self):
        for name, products in dict(app={"kernel", "cli", "plugin"},
                                   driver={"kernel", "userspace"},
                                   scst={"userspace"},
                                   **{"lib": {"kernel", "userspace"},
                                      "ori-harness": set(), "osa-k": set(),
                                      "sdk": set()}).items():
            with self.subTest(project=name):
                project = fixture(name)
                plan = project.checks.plan(name)
                run = plan.resolve(None)
                stages = products | {"kunit-build", "kunit-run"} if products else {"python"}
                if name == "scst":
                    stages.add("checkpatch")
                self.assertEqual(set(run.stages), stages | {"lint"})
                self.assertEqual(plan.needs_drivers(None), name == "scst")
                self.assertFalse(run.scans)
                self.assertIsNone(run.shared)
                self.assertEqual(run.guest, bool(products))
                self.assertEqual(run.dependencies, {"kunit-run": "kunit-build"} if products else {})
                self.assertEqual(plan.coverage.scope(None), "check")
                for only in (["lint"], ["test"], ["analyzers"], ["kunit"]):
                    with self.assertRaises(ValueError):
                        plan.resolve(only)
                if products:
                    drivers = project.for_osak()
                    self.assertEqual(assignment_key(drivers), "osak:" + name)
                    self.assertTrue(drivers.checks.plan(name).needs_drivers(None))
                else:
                    with self.assertRaisesRegex(ValueError, "does not support ori osak"):
                        project.for_osak()

    def test_unittest_evidence_may_precede_buffered_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            console = directory / "console.log"
            valid = "Ran 531 tests in 10.1s\n\nOK\n"
            console.write_text("Ran setup\n" + valid + "Ran migration\n")
            self.assertEqual(unittest_count(directory), 531)
            for log in ("", "OK", valid + valid, valid.replace("531", "0"),
                        valid.replace("OK", "OK (skipped=1)"), valid.replace("OK", "FAILED")):
                console.write_text(log)
                with self.subTest(log=log), self.assertRaises(ValueError):
                    unittest_count(directory)

    def test_unittest_failure_requires_a_matching_summary_and_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            console = directory / "console.log"
            for footer in ("failures=1", "errors=3", "failures=1, errors=2"):
                console.write_text(f"Ran 8 tests in 0.1s\n\nFAILED ({footer})\n")
                self.assertEqual(unittest_count(directory, 1), 8)
                for status in (0, 137, None):
                    with self.subTest(status=status), self.assertRaises(ValueError):
                        unittest_count(directory, status)
            for log in ("command not found", "Ran 8 tests in 0.1s\nOK\n"):
                console.write_text(log)
                with self.assertRaises(ValueError):
                    unittest_count(directory, 1)

    def test_incomplete_worker_is_distinct_from_a_compiler_failure(self):
        plan = RunPlan(Coverage(("build", "test")), (kunit.JOB,))
        stages = [dict(name="kunit-build", state="FAIL"), dict(name="kunit-run", state="BLOCKED")]
        self.assertEqual(outcome(plan, stages, "check", [])["state"], "FAIL")
        stages[0]["state"] = "INCOMPLETE"
        self.assertEqual(outcome(plan, stages, "check", [])["state"], "INCOMPLETE")

    def test_components_follow_the_shared_artifact_not_job_names(self):
        coverage = Coverage(("unit", "static", "style"))
        jobs = (Job("compile", "unit", (Stage("build"), Stage("execute"))),
                Job("scan", "static"), Job("format", "style"))
        shared = SharedBuild("compile", "build", frozenset({"scan"}))
        plan = RunPlan(coverage, jobs, shared)
        for stage, failing in (("build", {"unit", "static"}), ("execute", {"unit"}),
                               ("scan", {"static"}), ("format", {"style"})):
            with self.subTest(stage=stage):
                results = [passed(name) for name in plan.stages]
                next(row for row in results if row["name"] == stage).update(state="FAIL")
                report = outcome(plan, results, "check", [])
                self.assertEqual(report["state"], "FAIL")
                self.assertEqual(report["components"], {
                    name: "FAIL" if name in failing else "PASS" for name in coverage.components
                })

    def test_reject_inconsistent_jobs_and_shared_sources(self):
        coverage = Coverage(("scans",))
        jobs = (Job("compile", "scans"), Job("scan", "scans"))
        for source, stage, users in (("absent", "compile", {"scan"}),
                                     ("compile", "scan", {"scan"}),
                                     ("compile", "compile", {"absent"}),
                                     ("compile", "compile", {"compile"})):
            with self.subTest(source=source, users=users), self.assertRaises(ValueError):
                RunPlan(coverage, jobs, SharedBuild(source, stage, frozenset(users)))
        with self.assertRaisesRegex(ValueError, "duplicate stage"):
            RunPlan(coverage, (*jobs, Job("other", "scans", (Stage("scan"),))))

    def test_a_partial_or_duplicate_inventory_cannot_pass(self):
        job = Job("check", "unit", (Stage("compile"), Stage("run")))
        plan = RunPlan(Coverage(("unit",)), (job,))
        for names in (["compile"], ["run", "run"], ["compile", "unexpected"]):
            with self.subTest(names=names):
                result = outcome(plan, [passed(name) for name in names], "check", [])
                self.assertEqual(result["state"], "INCOMPLETE")
                self.assertEqual(result["components"], {"unit": "INCOMPLETE"})


class NamedChecks(unittest.TestCase):
    def test_external_commands_run_together_and_require_their_tools(self):
        commands = dict(unit=dict(argv=["python3", "tests.py"]),
                        compile=dict(argv=["make"], component="build", tools=["cc"]))
        project = Project("sample", "main", "local", ("check",), (), (), (),
                          check=manifest.check_settings({"commands": commands}))
        plan = project.checks.plan("sample")
        run = plan.resolve(None)
        self.assertEqual(set(run.tasks), {"lint", *commands})
        caps = dict(tools=dict(git=True, python3=True))
        self.assertTrue(plan.host_issues(caps, run.tasks))
        caps["tools"].update(make=True, cc=True)
        self.assertFalse(plan.host_issues(caps, run.tasks))

    def test_reject_ambiguous_names_and_uncontrolled_stage_settings(self):
        for name, changes in (
            ("../unit", {}), ("kunit-build", {}), ("test", {}), ("analyzers", {}),
            ("unit", dict(component="analyzers")), ("unit", dict(max_jobs=True)),
            ("unit", dict(max_jobs=0)), ("unit", dict(osa_k=1)), ("unit", dict(shell=True)),
            ("unit", dict(env={"OSA_K": "/other"})), ("unit", dict(env={"BUILD_JOBS": "9"})),
            ("unit", dict(env={"KUNIT_TEST": True})),
            ("unit", dict(description="  ")), ("unit", dict(description="a\nb")),
        ):
            commands = {name: dict(argv=["make"], **changes)}
            with self.subTest(commands=commands), self.assertRaises(ValueError):
                manifest.check_settings({"commands": commands})


class OsaKPlanTest(unittest.TestCase):
    def test_preview_uses_only_selected_inputs_and_shared_dependencies(self):
        project = fixture("osak:app")
        data = validation()
        checks = data["plan"]["checks"]
        checks["csa"]["targets"] = {"all": "all"}
        checks["cppcheck"]["targets"] = {"app": "cli"}
        planner = project.checks.plan(project.name, data)
        source = SimpleNamespace(commit="a" * 40, head="a" * 40)
        args = SimpleNamespace(ref="main", extended=True)

        def selected(*names):
            run = planner.resolve(list(names))
            meta = dict(scope="selected", plan=run.describe(), osa_k_project=data,
                        osa_k="b" * 40, osa_k_config="policy")
            result = preview.describe(project, source, args, meta, root=None, base=None)
            rows = {step["name"]: step for step in result["plan"]}
            self.assertEqual({name: row["after"] for name, row in rows.items() if row["after"]},
                             run.dependencies)
            return result["targets"], rows

        targets, rows = selected("sparse", "csa")
        self.assertEqual(targets, data["targets"])
        self.assertEqual(rows["csa"]["action"], checks["csa"]["description"])
        self.assertEqual(rows["sparse"]["family"], "kbuild")
        self.assertEqual(rows["analyzer-build"]["group"], "preparation")
        self.assertEqual(selected("cppcheck")[0], {"cli": "userspace"})
        targets, rows = selected("sparse")
        self.assertEqual((targets, set(rows)), ({}, {"sparse"}))

    def test_selected_consumers_depend_on_the_planned_export(self):
        data = validation()
        data["project"] = "sample"
        specs = data["capabilities"]
        data["analyzers"] = ["csa", "clang-tidy"]
        data["capabilities"] = {name: specs[name] for name in data["analyzers"]}
        plan = OsaKPlan("sample", data, ProjectChecks())
        full = plan.resolve(None)
        self.assertEqual(full.tasks, ["analyzer-build", "clang-tidy", "csa"])
        self.assertEqual(full.shared.consumers, {"csa", "clang-tidy"})
        self.assertEqual(plan.resolve(["csa"]).tasks, ["analyzer-build", "csa"])
        self.assertEqual(plan.resolve(["csa", "clang-tidy"]).shared, full.shared)
        del data["plan"]
        with self.assertRaisesRegex(ValueError, "missing OSA-K plan"):
            OsaKPlan("sample", data, ProjectChecks()).resolve(None)

    def test_scan_command_uses_the_bound_project(self):
        project = SimpleNamespace(name="sample", config_dir="scripts/analyzers")
        cmd = analyzers.command(project, "csa", Path("/kit"), Path("/reports"),
                                database=Path("/db"))
        self.assertEqual(cmd, ["/kit/osa-k", "run", "csa", "--project", "sample", "--root", ".",
                               "--run-dir", "/reports/csa/invocation",
                               "--compile-commands", "/db", "--compile-manifest", "/export.json",
                               "--require-coverage"])
