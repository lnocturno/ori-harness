"""Private stage checkouts, guest admission and shared scan dispatch."""

import hashlib
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from ori.check import kunit, worker
from ori.check.common import dump, git, oid, read_object
from ori.check.project import ProjectChecks
from ori.osak import analyzers
from tests.check.check_fixtures import fixture, probe, validation
from tests.check.test_source import init


class Worker(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "src"
        init(self.src)
        (self.src / "data").write_text("committed")
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "import")

        child = self.src / "app/lib"
        init(child)
        (child / "data").write_text("committed")
        git(child, "add", ".")
        git(child, "commit", "-qm", "nested")

    def test_stage_checkout_shares_objects_but_keeps_files_and_indexes_private(self):
        work = self.root / "work"
        worker.prepare_checkout(self.src, work)
        for relative in (Path("."), Path("app/lib")):
            repo = work / relative
            store = repo / ".git/objects"
            self.assertEqual(list(store.iterdir()), [store / "info"])
            self.assertEqual(git(repo, "show", "HEAD:data"), b"committed")
            (repo / "data").write_text("edited")
            git(repo, "add", "data")
            self.assertEqual((self.src / relative / "data").read_text(), "committed")
            self.assertEqual(git(self.src / relative, "diff", "--cached"), b"")

    def test_guest_needs_a_completed_build_and_tolerates_warnings(self):
        policy = kunit.KUnit(Mock(), Mock(return_value=["make", "kunit-run"]), Mock())
        cfg = dict(options=dict(kunit=dict(cpus=2, memory_gib=4)))
        for state, rc, launch in (("PASS", 0, True), ("FAIL", 0, True), ("FAIL", 2, False),
                                  ("INCOMPLETE", 0, False), ("ERROR", None, False)):
            with self.subTest(state=state, rc=rc), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                guest = kunit.Guest(ProjectChecks(kunit=policy), cfg, "test", work)
                stage = Mock()
                blocked = []
                guest.build(stage, work, ["export"], 12)
                self.assertEqual(stage.call_args.args, ("kunit-build", work, ["export"], 12))
                built = dict(state=state, warnings=int(state == "FAIL" and not rc), exit_code=rc)
                if rc == 0:
                    stage.call_args.kwargs["verify"](work, built, [], rc)
                    self.assertNotIn("modules", built)
                policy.command.reset_mock()
                guest.run(stage, blocked.append, work, built)
                if launch:
                    self.assertFalse(blocked)
                    policy.command.assert_called_once_with(work / "kunit-run")
                    self.assertEqual(stage.call_args.args[0], "kunit-run")
                    command = stage.call_args.args[2]
                    self.assertIn("virtme-run", command)
                    self.assertEqual(command[command.index("--memory") + 1], "4096M")
                    self.assertEqual(command[command.index("--kimg") + 1], "/boot/vmlinuz-test")
                    self.assertEqual(command[command.index("--rodir") + 1], str(work))
                    self.assertEqual(stage.call_args.args[3], 2)
                    self.assertEqual(stage.call_args.kwargs["memory"], 5)
                else:
                    policy.command.assert_not_called()
                    self.assertEqual(stage.call_count, 1)
                    self.assertEqual([(r["name"], r["state"]) for r in blocked],
                                     [("kunit-run", "BLOCKED")])

    def test_a_failed_kunit_build_needs_the_terminal_make_diagnostic(self):
        log = self.root / "console.log"
        log.write_text("make: *** [Makefile:7: kunit-build] Error 2\n")
        kunit.verify_build(self.root, 2)
        log.write_text("interrupted\n")
        with self.assertRaisesRegex(ValueError, "build failure"):
            kunit.verify_build(self.root, 2)

    def dispatch(self, only, fail_export=False):
        root = self.root
        data = validation()
        plan = fixture("osak:app").checks.plan("app", data).resolve(only)
        binary = Path(__file__)
        options = dict(only=only, jobs=2, parallel=2, ram_gib=4, reserve_gib=0.5, timeout=60)
        dump(root / "input.json", dict(
            options=options, project="app", binding="osak:app",
            harness_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
            head=oid(self.src), snapshot=oid(self.src),
            tree=git(self.src, "rev-parse", "HEAD^{tree}").decode().strip(),
            lib=oid(self.src / "app/lib"),
            assigned=plan.tasks, plan=plan.describe(),
            osa_k="kit", osa_k_project=data, osa_k_config="scripts/analyzers",
        ))
        calls = []

        def execute(cmd, work, env, log, timeout, stop, memory):
            if "_stage_checkout" in cmd:
                self.assertEqual(env["BUILD_JOBS"], env["PYTHON_CPU_COUNT"])
                self.assertIsNone(memory)
                self.assertFalse(any(work.iterdir()))
                worker.prepare_checkout(Path(cmd[3]), work)
                cmd = cmd[4:]
            calls.append(cmd)
            for helper in ("_shared_build", "_consume_database"):
                if helper in cmd:
                    self.assertEqual(cmd[cmd.index(helper) + 1], "osak:app")
            if "_shared_build" in cmd:
                dump(Path(cmd[-1]) / "shared.json", {})
                return 2 if fail_export else 0
            shared = "_consume_database" in cmd
            tool = cmd[-2] if shared else cmd[2]
            stage = root / "reports" / tool
            (stage / "invocation").mkdir()
            (stage / worker.kit_reports.ARCHIVE).touch()
            if shared:
                dump(stage / "compiler-probe.json", probe([tool]))
            return 0

        def revision(path):
            return "kit" if path == root / "drivers/src" else oid(path)

        with ExitStack() as stack:
            threads = Mock(wraps=threading)
            threads.Thread = Mock()
            for name, value in dict(
                HERE=binary, assigned_project=fixture, oid=revision,
                signal=Mock(), threading=threads, execute=execute, say=Mock(),
                run_slice=Mock(return_value=nullcontext()),
            ).items():
                stack.enter_context(patch.object(worker, name, value))
            stack.enter_context(patch.object(os, "sched_getaffinity", return_value={0, 1}))
            stack.enter_context(patch.object(os, "umask"))
            validate = stack.enter_context(patch.object(
                worker.discovery, "validate", return_value=data))
            stack.enter_context(patch.object(analyzers, "resolve_scans", return_value=data))
            stack.enter_context(patch.object(worker.kit_reports, "pack", return_value="b" * 64))
            stack.enter_context(patch.object(
                analyzers, "verify_native_report",
                return_value=dict(invocation_id="a" * 32, findings=0, timing={},
                                  invocation_timing={}, slowest_operations=[],
                                  diagnostics=dict(occurrences=dict(total=0))),
            ))
            status = worker.worker(root)
            validate.assert_called_once()
        summary = read_object(root / "reports/summary.json")
        self.assertEqual(status, int(fail_export), summary)
        self.assertEqual(sum("_shared_build" in cmd for cmd in calls), int(bool(plan.shared)))
        self.assertFalse(any("virtme-run" in cmd for cmd in calls))
        consumers = [cmd[-3:] for cmd in calls if "_consume_database" in cmd]
        expected = plan.shared.consumers if plan.shared and not fail_export else ()
        self.assertCountEqual(
            consumers, [["analyzer-build", name, "analyzer-build"] for name in expected],
        )
        return summary, {r["name"]: r for r in summary["stages"]}

    def test_failed_export_blocks_only_consumers_even_with_a_receipt(self):
        _, rows = self.dispatch(None, fail_export=True)
        self.assertEqual(rows["analyzer-build"]["state"], "FAIL")
        blocked = {name for name, row in rows.items() if row["state"] == "BLOCKED"}
        self.assertEqual(blocked, {"csa", "clang-tidy", "cppcheck"})
        self.assertEqual(rows["smatch"]["state"], "PASS")

    def test_scan_dispatch_uses_one_export_and_records_waits_and_archives(self):
        summary, rows = self.dispatch(None)
        for name, stage in rows.items():
            self.assertIn(stage["jobs"], (1, 2))
            self.assertNotIn("cpu_seconds", stage)
            self.assertGreaterEqual(stage["run_seconds"], 0)
            self.assertAlmostEqual(
                stage["started_after_seconds"], summary["setup_seconds"]
                + stage["dependency_seconds"] + stage["queue_seconds"]
                + stage["memory_wait_seconds"], delta=0.003,
            )
            if name in {"csa", "clang-tidy", "cppcheck"}:
                self.assertAlmostEqual(stage["dependency_seconds"] + summary["setup_seconds"],
                                       rows["analyzer-build"]["finished_after_seconds"],
                                       delta=0.002)
            if name != "analyzer-build":
                self.assertIn(f"{name}/invocation.tar.zst", stage["reports"])

    def test_single_consumer_gets_the_full_budget(self):
        _, rows = self.dispatch(["csa"])
        self.assertEqual({name: row["jobs"] for name, row in rows.items()},
                         {"analyzer-build": 2, "csa": 2})

    def test_two_consumers_use_the_same_export(self):
        self.dispatch(["csa", "clang-tidy"])

    def test_standalone_scan_skips_the_export(self):
        self.dispatch(["smatch"])
