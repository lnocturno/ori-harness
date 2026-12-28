import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from ori.check.bundle import build_runner
from ori.check.capabilities import managed_path
from ori.check.common import git, oid
from ori.check.history import verify_artifacts
from ori.check.project import ProjectChecks
from ori.check.worker import stage_environment
from ori.osak import analyzers
from projects import Project
from tests.check.check_fixtures import (
    KIT,
    fixture,
    osa_k_result,
    scan_only_validation,
    validation,
    write_response,
)
from tests.check.test_source import init


class Installation(unittest.TestCase):
    def test_worker_helper_loads_selected_project_without_local_binding(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = tmp / "ori-check"
        build_runner(runner, fixture("app"))
        root = tmp / "src"
        init(root)
        (root / "source.c").touch()
        git(root, "add", ".")
        git(root, "commit", "-qm", "snapshot")
        dest = tmp / "reports"
        dest.mkdir()
        drivers = tmp / "drivers/src"
        init(drivers)
        cli = drivers / "osa-k"
        cli.write_text("""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

if sys.argv[1:3] == ["project", "verify-commands"]:
    assert sys.argv[sys.argv.index("--expect-build") + 1] == "KUNIT_TEST=y"
    print(Path(sys.argv[sys.argv.index("--compile-manifest") + 1]).read_text())
    sys.exit(0)
db = Path(sys.argv[sys.argv.index("--output") + 1])
log = db.with_name("build.log")
assert sys.argv[1:] == ["project", "compile-commands", "--root", str(Path.cwd()),
                       "--project", "app", "--scope", "all", "--output", str(db),
                       "--build-log", str(log), "--format", "json"]
db.write_text(json.dumps([dict(directory=str(Path.cwd()), file="one.c",
                               arguments=["cc", f"-DCASE={i}", "-c", "one.c"]) for i in range(4)]))
log.write_text("compiler output")
print("worker diagnostics", file=sys.stderr)
data = dict(schema_version=1, project="app", state="complete", scope="all",
            database=str(db), build_log=str(log),
            sha256="d" * 64,
            targets={"module": "kernel", "cli": "userspace"},
            command_targets=["module", "cli"] * 2,
            total_commands=4, unique_sources=1, kernel_commands=2, userspace_commands=2)
cfg = json.loads((Path(__file__).parents[2] / "input.json").read_bytes())
data.update(sources=["one.c"] * 4, producer=dict(
    project=dict(commit=cfg["snapshot"], clean=True), kit=dict(commit=cfg["osa_k"], clean=True),
    metadata=dict(lib_commit=cfg["lib"]), variables={}, config_sha256="d" * 64))
data.update(json.loads(Path("changes.json").read_text()))
if data.pop("omit_log", False):
    log.unlink()
if data.pop("omit_field", False):
    del data["build_log"]
print(json.dumps(data))
sys.exit(int(data.get("exit_code", 0)))
""")
        cli.chmod(0o755)
        git(drivers, "add", ".")
        git(drivers, "commit", "-qm", "public CLI")
        command = [sys.executable, "-I", runner, "_shared_build"]
        invalid = subprocess.run([*command, "other", root, dest], capture_output=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn(b"unknown check project", invalid.stderr)
        self.assertEqual(list(dest.iterdir()), [])
        cfg = dict(osa_k_project=validation(), started_at_ns=1, snapshot=oid(root),
                   osa_k=oid(drivers), lib="b" * 40)
        (tmp / "input.json").write_text(json.dumps(cfg))
        self.enterContext(patch.dict(os.environ, KUNIT_TEST="y"))
        for change in ({}, {"extra": "preserved"}):
            with self.subTest(change=change):
                (root / "changes.json").write_text(json.dumps(change))
                directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
                subprocess.run([*command, "osak:app", root, directory],
                               check=True, capture_output=True)
                self.assertEqual((directory / "build.log").read_text(), "compiler output")
                stderr = (directory / "export.stderr").read_bytes()
                self.assertEqual(stderr, b"worker diagnostics\n")
                receipt = json.loads((directory / "shared.json").read_bytes())
                self.assertEqual(receipt["snapshot"], oid(root))
                self.assertEqual(receipt["build"], {"KUNIT_TEST": "y"})
                self.assertEqual(receipt["osa_k"], oid(drivers))
                export = json.loads((directory / "export.json").read_bytes())
                self.assertEqual(export["total_commands"], 4)
                self.assertEqual(export.get("extra"), change.get("extra"))
                self.assertEqual(export["build_log"], str(directory / "build.log"))
                self.assertFalse((directory / "compile_commands.json").stat().st_mode & 0o222)
        for change in (dict(scope="module"), dict(state="partial"),
                       dict(database="/other"), dict(schema_version=4), dict(exit_code=2),
                       dict(build_log="/other"), dict(omit_log=True), dict(omit_field=True),
                       dict(kernel_commands=4, userspace_commands=0)):
            with self.subTest(change=change):
                (root / "changes.json").write_text(json.dumps(change))
                directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
                result = subprocess.run([*command, "osak:app", root, directory],
                                        capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((directory / "shared.json").exists())
                if "exit_code" in change:
                    self.assertIn(b"worker diagnostics", result.stderr)
                    self.assertEqual((directory / "build.log").read_text(), "compiler output")
                    self.assertIn(b"worker diagnostics", (directory / "export.stderr").read_bytes())

    def test_packaged_worker_runs_a_project_with_only_scans(self):
        for tool in ("coccicheck", "checkpatch"):
            with self.subTest(tool=tool):
                self.run_source_scan(tool)

    def test_worker_keeps_unfinished_invocations_without_certifying_them(self):
        for status in (2, 143):
            with self.subTest(status=status):
                self.run_source_scan("checkpatch", status)

    def test_verified_findings_include_the_compact_preview(self):
        self.run_source_scan("checkpatch", 1)

    def run_source_scan(self, tool, status=0):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = tmp / "ori-check"
        build_runner(runner, fixture("lib"))
        binding = "osak:lib"
        src, drivers = tmp / "src", tmp / "drivers/src"
        init(src)
        (src / "scripts").mkdir()
        (src / "scripts/analyzers").symlink_to("../policies")
        (src / "policies").mkdir()
        (src / "policies/project.json").touch()
        git(src, "add", ".")
        git(src, "commit", "-qm", "snapshot")
        init(drivers)
        cli = drivers / "osa-k"
        limit = 3 if tool == "checkpatch" else 1
        inventory = dict(scan_only_validation(tool), project="lib")
        inventory["plan"]["project"] = "lib"
        inventory["plan"]["checks"][tool]["max_jobs"] = limit
        cli.write_text(f"""#!/usr/bin/env python3
import json
import os
import shutil
import sys
from pathlib import Path

root = Path(__file__).parents[2]
assert "KUNIT_TEST" not in os.environ and "KERNEL_BUILD" not in os.environ
if sys.argv[1:3] == ["project", "validate"]:
    assert "--check-ops" not in sys.argv
    assert "--config-dir" not in sys.argv
    data = json.loads((root / "input.json").read_bytes())["osa_k_project"]
    print(json.dumps(data))
elif sys.argv[1:3] == ["project", "plan"]:
    print(json.dumps(json.loads((root / "input.json").read_bytes())["osa_k_project"]["plan"]))
elif sys.argv[1:3] == ["report", "pack"]:
    import hashlib
    archive = Path(sys.argv[sys.argv.index("--output") + 1])
    raw = (Path(sys.argv[sys.argv.index("--run") + 1]) / "response.json").read_bytes()
    archive.write_bytes(raw)
    print(json.dumps(dict(schema_version=1, archive=str(archive), bytes=len(raw),
                          sha256=hashlib.sha256(raw).hexdigest())))
elif sys.argv[1:3] == ["report", "verify"]:
    assert "--expect-build" not in sys.argv
    assert sys.argv[sys.argv.index("--examples") + 1] == "3"
    assert all(flag in sys.argv for flag in
               ["--require-clean-worktrees", "--require-full", "--require-coverage"])
    print(Path(sys.argv[sys.argv.index("--run") + 1]).read_text())
    sys.exit({status})
else:
    assert os.environ["BUILD_JOBS"] == str({limit})
    directory = root / "reports" / {tool!r} / "invocation"
    assert sys.argv[1:] == ["run", {tool!r}, "--project", "lib", "--root", ".",
                            "--run-dir", str(directory),
                            "--require-coverage"]
    if {status} not in (0, 1):
        directory.mkdir()
        (directory / "partial.stderr").write_text("interrupted")
        sys.exit({status})
    shutil.copytree(root / "native", directory)
    sys.exit({status})
""")
        cli.chmod(0o755)
        git(drivers, "add", ".")
        git(drivers, "commit", "-qm", "public CLI")
        cfg = dict(project="lib", binding=binding, head=oid(src), snapshot=oid(src),
                   osa_k=oid(drivers),
                   tree=git(src, "rev-parse", "HEAD^{tree}").decode().strip(),
                   harness_sha256=hashlib.sha256(runner.read_bytes()).hexdigest(),
                   plan=[dict(name=tool, job=tool, component="analyzers", executor="scan",
                              max_jobs=limit, phase=None,
                              after=None, database=None)],
                   assigned=[tool], osa_k_project=inventory,
                   osa_k_config="policies",
                   options=dict(budget=dict(cpu_percent=800, memory_bytes=12 << 30),
                                timeout=30, only=None))
        (tmp / "input.json").write_text(json.dumps(cfg))
        result = osa_k_result(tool, cfg, cwd=str(tmp / f"work-{tool}"))
        result["config_dir"] = str(tmp / f"work-{tool}/policies")
        if status == 1:
            result.update(status=1, findings=3, diagnostics=dict(
                occurrences=dict(total=9, active=4, suppressed=5),
                examples=[dict(file="unit.c", external_file=None, line=4, column=7,
                               severity="warn", rule="rule", message="problem",
                               active_occurrences=2)]))
        (tmp / "native").mkdir()
        write_response(tmp / "native", result)

        summary = self.run_worker(tmp, runner, failed=bool(status))
        self.assertEqual(summary["state"], "FAIL" if status else "PASS")
        row, = summary["stages"]
        self.assertEqual((row["name"], row["exit_code"]), (tool, status))
        if status == 1:
            self.assertEqual(row["state"], "FAIL")
            self.assertIn("3 active finding(s)", row["reason"])
            self.assertEqual(row["examples"], ["unit.c:4:7 warn rule (2 active): problem"])
            self.assertEqual(row["occurrences"], result["diagnostics"]["occurrences"])
        elif status:
            self.assertEqual(row["state"], "INCOMPLETE")
            self.assertIn(f"{tool}/invocation/partial.stderr", row["reports"])
        self.assertNotIn("kunit", summary["options"])

    def test_worker_checks_each_policy_on_the_same_diff(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, runner = root / "src", root / "ori-check"
        init(src)
        for profile in ("sample", "tools"):
            rules = src / "rules" / profile
            (rules / "checkpatch").mkdir(parents=True)
            (rules / "project.json").write_text(json.dumps(dict(
                version=1, name=profile, analyzers=["checkpatch"], scopes=dict(src=[profile]))))
            (rules / "checkpatch/config.json").write_text(json.dumps(dict(
                scope="src", coverage="Sample sources", strict=True, max_line_length=100)))
            (src / profile).mkdir()
            (src / profile / "module.c").write_text("// SPDX-License-Identifier: GPL-2.0\n")
        git(src, "add", ".")
        git(src, "commit", "-qm", "base")
        base = oid(src)
        (src / "tools/module.c").write_text("// SPDX-License-Identifier: GPL-2.0\nint x=1;\n")
        git(src, "commit", "-qam", "tools spacing")
        manifest = root / "project.toml"
        manifest.write_text("""
[project]
name = "sample"
forge = "local"
base_branch = "main"
capabilities = ["check"]
[repository]
required_files = []
required_submodules = []
[check.checkpatch]
sample = "rules/sample"
tools = "rules/tools"
[check.commands.build-sample]
component = "build"
argv = ["sh", "-c", 'test "$MAKEFLAGS/$BUILD_JOBS/$PYTHON_CPU_COUNT/$j" = "-j3/3/3/3"']
""")
        project = Project.load(manifest, directory=root)
        build_runner(runner, project)
        (root / "drivers").mkdir()
        (root / "drivers/src").symlink_to(KIT)
        probes = project.checks.checkout_probes
        observations = json.loads(subprocess.check_output(
            [sys.executable, "-I", runner, "_probe_checkout", root, "sample", *probes]))
        plan = project.checks.plan("sample").resolve(None)
        cfg = dict(project="sample", binding="sample", head=oid(src), snapshot=oid(src),
                   tree=git(src, "rev-parse", "HEAD^{tree}").decode().strip(),
                   harness_sha256=hashlib.sha256(runner.read_bytes()).hexdigest(),
                   base=base, plan=plan.describe(), assigned=plan.tasks, osa_k=oid(KIT),
                   checkout_probe=observations,
                   options=dict(budget=dict(cpu_percent=400, memory_bytes=12 << 30),
                                timeout=30, only=None))
        (root / "input.json").write_text(json.dumps(cfg))
        summary = self.run_worker(root, runner, failed=True)
        rows = {r["name"]: r for r in summary["stages"]}
        self.assertEqual(rows["checkpatch"]["state"], "PASS")
        self.assertEqual(rows["build-sample"]["state"], "PASS")
        self.assertEqual(rows["build-sample"]["jobs"], 3)
        self.assertEqual(rows["lint"]["jobs"], 1)
        finding = rows["checkpatch-tools"]
        self.assertEqual(finding["state"], "FAIL", finding)
        self.assertIn("SPACING", str(finding["examples"]))
        self.assertEqual(finding["jobs"], 1)
        drivers = analyzers.analyzer_source()
        selected = [rows[name] for name in probes]
        verify_artifacts(src, root / "reports", selected, cfg, project, plan, drivers=drivers)
        for change in (dict(base=oid(src)), dict(osa_k="0" * 40), dict(checkout_probe={})):
            with self.subTest(change=change), self.assertRaises((ValueError, KeyError)):
                verify_artifacts(src, root / "reports", selected, dict(cfg, **change),
                                 project, plan, drivers=drivers)

    def test_unittest_worker_distinguishes_failure_from_interruption(self):
        for status, footer, expected in ((1, "FAILED (failures=1)", "FAIL"),
                                         (1, "", "INCOMPLETE"), (137, "", "INCOMPLETE"),
                                         (0, "OK", "PASS")):
            with self.subTest(status=status, footer=footer), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src, runner = root / "src", root / "ori-check"
                init(src)
                (src / "suite.py").write_text(
                    f"print('Ran 2 tests in 0.1s\\n{footer}')\nraise SystemExit({status})\n")
                git(src, "add", ".")
                git(src, "commit", "-qm", "test fixture")
                manifest = root / "project.toml"
                manifest.write_text(f"""
[project]
name = "sample"
forge = "local"
base_branch = "main"
capabilities = ["check"]
[repository]
required_files = []
required_submodules = []
[check.commands.unit]
argv = [{json.dumps(sys.executable)}, "suite.py"]
""")
                project = Project.load(manifest, directory=root)
                build_runner(runner, project)
                binding = project.name
                plan = project.checks.plan("sample").resolve(None)
                cfg = dict(project="sample", binding=binding, head=oid(src), snapshot=oid(src),
                           tree=git(src, "rev-parse", "HEAD^{tree}").decode().strip(),
                           harness_sha256=hashlib.sha256(runner.read_bytes()).hexdigest(),
                           base=oid(src), plan=plan.describe(), assigned=plan.tasks,
                           options=dict(budget=dict(cpu_percent=100, memory_bytes=12 << 30),
                                        timeout=30, only=None))
                (root / "input.json").write_text(json.dumps(cfg))
                summary = self.run_worker(root, runner, failed=bool(status))
                lint, row = summary["stages"]
                self.assertEqual((row["exit_code"], row["state"]), (status, expected))
                self.assertEqual((lint["name"], lint["state"]), ("lint", "PASS"))
                self.assertEqual(lint["checks"][0]["name"], "git diff --check")
                self.assertIn("lint/checks.json", lint["reports"])
                self.assertIn("lint/0.log", lint["reports"])
                self.assertIn("run_seconds", lint)

    def run_worker(self, tmp, runner, *, failed):
        # Keep the controller pipe open and control the host topology and systemd runtime.
        script = """
import contextlib, subprocess, sys
sys.path.insert(0, sys.argv.pop(1))
from ori.check import worker
from ori.check.main import worker_main
def execute(cmd, work, env, log, timeout, stop, memory, weight):
    with log.open("w") as stream:
        return subprocess.run(cmd, cwd=work, env=env, timeout=timeout,
                              stdout=stream, stderr=subprocess.STDOUT).returncode
worker.physical_cores = lambda: 3
worker.execute = execute
worker.run_slice = lambda *a, **kw: contextlib.nullcontext()
worker_main()
"""
        env = {k: v for k, v in os.environ.items() if k not in ("KUNIT_TEST", "KERNEL_BUILD")}
        with (tmp / "output").open("w+") as output, subprocess.Popen(
            [sys.executable, "-I", "-c", script, runner, "_worker", tmp],
            env=env, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
        ) as process:
            rc = process.wait(timeout=45)
            output.seek(0)
            self.assertEqual(rc, int(failed), output.read())
        summary = json.loads((tmp / "reports/summary.json").read_bytes())
        return summary

    def test_worker_reuses_managed_analyzers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp):
            directory = Path(tmp) / ".local/share/osa-k/bin"
            self.assertEqual(managed_path().split(os.pathsep)[0], str(directory))

    def test_clang_lookup_survives_the_change_to_a_stage_checkout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        stage = root / "work-analyzer-build"
        for directory in (root, stage):
            (directory / "bin").mkdir(parents=True)
            for name in ("bin/clang", "bin/clang-tidy", "local-tool"):
                (directory / name).touch(mode=0o755)
        with chdir(root), patch.dict(os.environ, HOME=str(root), PATH="bin::/usr/bin",
                                     CSA_CLANG="./bin/clang", CLANG_TIDY="clang-tidy"):
            env = stage_environment(root, ProjectChecks(), ("CSA_CLANG", "CLANG_TIDY"))
        with chdir(stage):
            self.assertEqual(env["CLANG_TIDY"], "clang-tidy")
            for tool, expected in ((env["CSA_CLANG"], "bin/clang"),
                                   (env["CLANG_TIDY"], "bin/clang-tidy"),
                                   ("local-tool", "local-tool")):
                self.assertEqual(Path(shutil.which(tool, path=env["PATH"])), root / expected)
