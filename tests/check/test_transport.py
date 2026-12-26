import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.check import cli, controller, transport
from ori.check.bundle import build_runner
from ori.check.common import git, oid
from ori.check.controller import Node
from ori.check.fingerprint import fingerprint
from ori.check.profile import Host
from ori.check.project import bound_project
from ori.check.snapshot import select_source, snapshot
from ori.check.transport import prepare_transfer
from ori.cli import parse_args
from ori.osak import analyzers
from tests.check.check_fixtures import app_run, fixture
from tests.check.test_source import init


class TransportDeadlines(unittest.TestCase):
    def test_driver_worker_identity_follows_path_tools_and_prepared_kernel(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = fixture("osak:driver").checks.worker_tools
        self.assertIn("spatch", tools)
        self.assertNotIn("virtme-run", tools)
        check_tools = fixture("driver").checks.worker_tools
        self.assertTrue({"modinfo", "virtme-run"} <= set(check_tools))
        self.assertNotIn("spatch", check_tools)
        with (patch.object(Path, "home", return_value=root),
              patch.dict(os.environ, PATH=str(root), EXAMPLE_TREE=str(root))):
            before = fingerprint(tools)
            compiler = root / "spatch"
            compiler.write_text("first tool")
            compiler.chmod(0o755)
            installed = fingerprint(tools)
            self.assertNotEqual(before, installed)
            compiler.write_text("replacement tool")
            replaced = fingerprint(tools)
            self.assertNotEqual(installed, replaced)
            tree = ("EXAMPLE_TREE", "EXAMPLE_RELEASE")
            kernel = fingerprint(check_tools, tree_env=tree)
            (root / "Module.symvers").write_text("new exports\n")
            self.assertNotEqual(kernel, fingerprint(check_tools, tree_env=tree))

    def test_scope_and_build_overrides_invalidate_saved_results(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(Path, "home", return_value=Path(tmp)),
              patch("ori.check.fingerprint.shutil.which", return_value=None)):
            for key in ("EXAMPLE_SCOPE", "MAKEFLAGS"):
                with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                    original = fingerprint(extra_env=("EXAMPLE_SCOPE",))
                    os.environ[key] = "1"
                    self.assertNotEqual(original, fingerprint(extra_env=("EXAMPLE_SCOPE",)))

    def test_project_overrides_do_not_change_an_unrelated_fingerprint(self):
        with patch("ori.check.fingerprint.shutil.which", return_value=None):
            tree = ("EXAMPLE_TREE", "EXAMPLE_RELEASE")
            scope = ("EXAMPLE_FLAGS",)
            for key in (*tree, *scope):
                with self.subTest(key=key), patch.dict(os.environ, {key: "before"}):
                    plain = fingerprint()
                    selected = fingerprint(extra_env=scope, tree_env=tree)
                    os.environ[key] = "after"
                    self.assertEqual(plain, fingerprint())
                    self.assertNotEqual(selected, fingerprint(extra_env=scope, tree_env=tree))

    def test_container_identity_uses_running_worker_and_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "image"
            image.touch()
            host = Host("vm", 4, 8, 2, 2048, image)
            checks = fixture("sdk").checks
            with (patch.object(transport, "ssh", side_effect=lambda host, args: args) as ssh,
                  patch.object(transport, "bounded", return_value=(0, b"a" * 64)) as run):
                first = transport.environment_key(host, checks)
                command = ssh.call_args.args[1]
                self.assertEqual(command[-3], "fingerprint")
                self.assertIn(f"fingerprint(*({checks.worker_tools!r}, (), None))", command[-1])
                self.assertIn('exec "$name" python3 -c "$3"', command[2])
                run.return_value = (0, b"b" * 64)
                self.assertNotEqual(first, transport.environment_key(host, checks))
                run.return_value = (0, b"a" * 64)
                image.write_bytes(b"new")
                self.assertNotEqual(first, transport.environment_key(host, checks))
                run.side_effect = RuntimeError("stopped")
                with self.assertRaisesRegex(RuntimeError, "stopped"):
                    transport.environment_key(host, checks)
                self.assertEqual(run.call_count, 4)

    def test_managed_tool_identity_includes_entry_name_and_executability(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(Path, "home", return_value=Path(tmp)),
              patch("ori.check.fingerprint.shutil.which", return_value=None)):
            binary = Path(tmp) / "build"
            binary.touch(mode=0o755)
            link = Path(tmp) / ".local/share/osa-k/bin/sparse"
            link.parent.mkdir(parents=True)
            link.symlink_to(binary)
            before = fingerprint()
            renamed = link.rename(link.with_suffix(".off"))
            self.assertNotEqual(before, fingerprint())
            renamed.rename(link)
            self.assertEqual(before, fingerprint())
            binary.chmod(0o644)
            self.assertNotEqual(before, fingerprint())

    def test_workspace_bounds_partial_startup_and_stuck_cleanup(self):
        path = "/tmp/ori-check-runs-1/ori-check.abc"
        for phase in ("startup", "cleanup"):
            end = "\n" if phase == "cleanup" else ""
            script = f"import time; print({path!r}, end={end!r}, flush=True); time.sleep(10)"
            with (self.subTest(phase=phase),
                  patch.object(transport, "ssh", return_value=[sys.executable, "-c", script]),
                  patch.object(transport, "SETUP_TIMEOUT", 0.4),
                  self.assertRaisesRegex(RuntimeError, phase + " timed out")):
                with transport.workspace("vm", "/tmp") as actual:
                    self.assertEqual(phase, "cleanup")
                    self.assertEqual(actual, path)

    def test_workspace_releases_a_healthy_guardian(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(transport, "ssh", side_effect=lambda host, args: args)):
            with transport.workspace("vm", tmp) as actual:
                self.assertTrue(Path(actual).exists())
            self.assertFalse(Path(actual).exists())

    def test_container_probe_and_start_have_deadlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "image"
            image.touch()
            host = Host("vm", 4, 8, 2, 2048, image)
            for phase in ("probe", "start"):
                commands = [["sleep", "10"]]
                if phase == "start":
                    commands.insert(0, ["true"])
                with (self.subTest(phase=phase),
                  patch.object(transport, "ssh", side_effect=commands),
                      patch.object(transport, "SETUP_TIMEOUT", 0.2),
                      patch.object(transport, "TRANSFER_TIMEOUT", 0.2),
                      self.assertRaisesRegex(RuntimeError, "container " + phase + " timed out")):
                    transport.environment(host)

    def test_pack_upload_sets_idle_and_overall_deadlines(self):
        host = Host("vm", 4, 8, 2, 2048, None)
        node = Node(host, Path("."), "/work", [], {})
        with patch.object(transport, "run_transfer") as transfer:
            transport.send_packs(Path("packs"), node, threading.Event(), 600)
        _, commands, _, timeout = transfer.call_args.args
        self.assertIn("--timeout=90", commands[0])
        self.assertEqual(commands[0][-2:], ["packs/", "vm:/work/packs/"])
        self.assertEqual(timeout, 600)

    def test_auxiliary_rsync_obeys_absolute_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / "rsync"
            client.write_text("#!/bin/sh\nexec /bin/sleep 10\n")
            client.chmod(0o755)
            with (patch.dict(os.environ, PATH=tmp),
                  patch.object(transport, "TRANSFER_TIMEOUT", 0.2),
                  self.assertRaisesRegex(RuntimeError, "rsync .* timed out")):
                transport.sync("-az", "--", "vm:/reports/", "reports")


class GitDelivery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.root = self.tmp / "app"
        module = self.tmp / "module"
        init(module)
        (module / "value").write_text("original")
        git(module, "add", ".")
        git(module, "commit", "-qm", "module base")
        self.module_base = oid(module)
        git(module, "tag", "module-base")
        init(self.root)
        git(
            self.root,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            "--name",
            "lib",
            str(module),
            "app/lib",
        )
        self.child = self.root / "app/lib"
        git(self.root, "config", "harness.project", "app")
        git(self.root, "config", "harness.projectDir", fixture("app").directory)
        (self.root / "app/Makefile").touch()
        git(self.root, "add", "app/Makefile")
        git(self.root, "commit", "-qm", "use original module")
        self.base = oid(self.root)
        git(self.root, "tag", "-am", "release", "release")
        git(self.child, "config", "user.name", "Test")
        git(self.child, "config", "user.email", "test@localhost")
        (self.child / "value").write_text("later")
        git(self.child, "commit", "-qam", "module update")
        git(self.root, "commit", "-qam", "update gitlink")
        git(self.root, "tag", "unrelated-to-release")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        # Exercise the same SSH command lines and real rsync client/server locally.
        ssh = self.bin / "ssh"
        ssh.write_text(
            '#!/bin/sh\nwhile [ $# -gt 0 ] && [ "$1" != fixture ]; do shift; done\n'
            '[ $# -gt 0 ] || exit 2\nshift\nexec /bin/sh -c "$*"\n'
        )
        ssh.chmod(0o755)
        env = patch.dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)

    def deliver(self, send, name):
        run = self.tmp / name
        run.mkdir()
        build_runner(run / "ori-check", fixture("app"))
        node = Node(Host("fixture", 4, 8, 2, 2048, None), run, str(run), [], {})
        try:
            send(node, threading.Event(), 30)
        except Exception:
            print((run / "transfer.log").read_text())
            raise
        self.assertFalse((run / "packs").exists())
        return run / "src"

    def test_driver_checkout_comes_from_the_harness_gitlink(self):
        harness = self.tmp / "harness"
        init(harness)
        self.enterContext(patch.object(analyzers.osa_k, "harness_root", return_value=harness))
        with self.assertRaisesRegex(ValueError, "submodule update"):
            analyzers.analyzer_source()
        marker = self.root / "scripts/analyzers/project.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        git(self.root, "add", "scripts")
        git(self.root, "commit", "-qm", "use external drivers")
        source = select_source(self.root, "HEAD", self.tmp / "snapshot")
        drivers = harness / "vendor/osa-k"
        init(drivers)
        git(drivers, "symbolic-ref", "HEAD", "refs/heads/main")
        cli = drivers / "osa-k"
        cli.touch()
        cli.chmod(0o755)
        cli.write_text("main")
        git(drivers, "add", ".")
        git(drivers, "commit", "-qm", "working drivers")
        main = oid(drivers)
        git(harness, "update-index", "--add", "--cacheinfo", "160000", main, "vendor/osa-k")
        git(harness, "commit", "-qm", "pin driver")
        git(drivers, "switch", "-qc", "experiment")
        cli.write_text("experiment")
        git(drivers, "commit", "-qam", "other driver")
        with self.assertRaisesRegex(ValueError, "differs"):
            analyzers.analyzer_source()
        git(drivers, "checkout", "-q", "--detach", main)
        cli.write_text("uncommitted")
        with self.assertRaisesRegex(ValueError, "local edits"):
            analyzers.analyzer_source()
        git(drivers, "restore", "osa-k")
        selected = analyzers.analyzer_source()
        send = prepare_transfer(source, self.tmp / "packs", drivers=selected)
        checkout = self.deliver(send, "target-with-drivers")
        self.assertEqual(oid(checkout), source.commit)
        received = checkout.parent / "drivers/src"
        self.assertEqual(oid(received), main)
        self.assertEqual((received / "osa-k").read_text(), "main")

    def test_replaced_gitlink_cannot_be_restored_over_a_worktree_file(self):
        git(self.root, "submodule", "deinit", "-q", "-f", "--all")
        self.child.rmdir()
        original = oid(self.root)
        for kind in ("file", "link", "dangling"):
            if kind == "file":
                self.child.write_text("replacement")
            else:
                self.child.symlink_to(self.tmp / ("module" if kind == "link" else "absent"))
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ValueError, "submodule path.*lib"):
                    select_source(self.root, None, self.tmp / "wip")
                with self.assertRaisesRegex(ValueError, "submodule path.*lib"):
                    snapshot(self.root, self.tmp / kind)
                self.assertEqual(select_source(self.root, "HEAD", self.tmp / "wip").commit,
                                 original)
                self.assertTrue(os.path.lexists(self.child))
            self.child.unlink()

    def test_copied_files_in_an_uninitialized_module_prevent_reuse(self):
        git(self.root, "submodule", "deinit", "-q", "-f", "--all")
        head = oid(self.root)
        self.assertEqual(select_source(self.root, None, self.tmp / "wip").commit, head)
        (self.child / "local.h").write_text("uncommitted")
        args = parse_args(["check", "--repo", str(self.root), "--reuse",
                                        "--output", str(self.tmp / "reports")])
        with patch.object(cli, "prior_result", return_value=0) as saved:
            with self.assertRaisesRegex(ValueError, "uninitialized submodule.*lib"):
                cli.local(args)
            saved.assert_not_called()
        with self.assertRaisesRegex(ValueError, "uninitialized submodule.*lib"):
            select_source(self.root, None, self.tmp / "wip")
        self.assertEqual(select_source(self.root, "HEAD", self.tmp / "wip").commit, head)
        self.assertEqual((self.child / "local.h").read_text(), "uncommitted")

    def test_hidden_untracked_module_file_bypasses_reuse_and_enters_snapshot(self):
        git(self.child, "config", "status.showUntrackedFiles", "no")
        git(self.child, "config", "core.excludesFile", str(self.tmp / "excludes"))
        (self.tmp / "excludes").write_text("*.cache\n")
        (self.child / "local.cache").touch()
        self.assertEqual(cli.input_revision(self.root, None), (oid(self.root), False))
        (self.child / "local.h").write_text("new header")
        revision = cli.input_revision(self.root, None)
        self.assertEqual(revision, (oid(self.root), True))
        args = parse_args(["check", "--repo", str(self.root), "--reuse"])
        project = bound_project(self.root, revision[0])
        self.assertIsNone(cli.prior_result(args, self.root, self.tmp, revision, project))
        selected = select_source(self.root, None, self.tmp / "wip")
        module = selected.repo / "app/lib"
        self.assertEqual(git(module, "show", "HEAD:local.h"), b"new header")
        self.assertFalse((module / "local.cache").exists())
        self.assertEqual(cli.input_revision(self.root, "HEAD"), (oid(self.root), False))

    def test_hidden_submodule_edits_require_an_explicit_revision(self):
        git(self.child, "update-index", "--assume-unchanged", "value")
        (self.child / "value").write_text("hidden")
        with self.assertRaisesRegex(ValueError, "assume-unchanged.*lib/value"):
            select_source(self.root, None, self.tmp / "wip")
        source = select_source(self.root, "HEAD", self.tmp / "wip")
        self.assertEqual(source.commit, oid(self.root))

    def check_release(self):
        (self.root / "untracked").touch()
        (self.child / "value").write_text("dirty")
        source = select_source(self.root, "release", self.tmp / "wip")
        send = prepare_transfer(source, self.tmp / "packs")
        for name in ("first", "second"):
            dest = self.deliver(send, name)
            self.assertEqual(oid(dest), self.base)
            self.assertEqual(oid(dest / "app/lib"), self.module_base)
            self.assertEqual((dest / "app/lib/value").read_text(), "original")
            self.assertEqual(git(dest, "describe", "--exact-match"), b"release\n")
            self.assertEqual(git(dest, "tag", "--list"), b"release\n")
            self.assertFalse((dest / "untracked").exists())
            self.assertEqual(git(dest, "status", "--porcelain"), b"")
            self.assertTrue(
                git(dest, "submodule", "status").startswith(b" " + self.module_base.encode())
            )
            for repo in (dest, dest / "app/lib"):
                self.assertFalse((repo / ".git/objects/info/alternates").exists())
                git(repo, "fsck", "--connectivity-only")
        self.assertFalse((self.tmp / "wip").exists())

    def test_rsync_checks_the_selected_commit_on_two_targets(self):
        self.check_release()

    def test_collection_preserves_entire_native_reports_for_pass_and_fail(self):
        remote = self.tmp / "remote"
        reports = remote / "reports"
        rows = []
        for name, state in (("sparse", "PASS"), ("smatch", "FAIL")):
            stage = reports / name
            native = stage / "invocation/reports" / name
            for directory in ("artifacts", "logs"):
                (native / directory).mkdir(parents=True)
                (native / directory / "raw.json").touch()
            (native / "summary.log").touch()
            (stage / "console.log").touch()
            rows.append(dict(name=name, state=state, log=f"{name}/console.log",
                             reports=[f"{name}/invocation/reports/{name}/summary.log"]))
        summary = dict(snapshot="head", state="FAIL", stages=rows)
        (reports / "summary.json").write_text(json.dumps(summary))
        lines = "\n".join("@ori-check " + json.dumps(row) for row in rows)
        for keep in (False, True):
            with self.subTest(keep=keep):
                out = self.tmp / f"local-{keep}"
                folder = out / "host"
                folder.mkdir(parents=True)
                node = Node(Host("fixture", 4, 8, 2, 2048, None), folder, str(remote), [], {})
                node.assignment = app_run([row["name"] for row in rows])
                meta = dict(snapshot="head", keep_logs=keep)
                with patch.object(node, "command", return_value=["printf", "%s\\n", lines]):
                    issues = controller.collect(
                        node, meta, {"timeout": 30}, out,
                        threading.Event(), lambda *_: None,
                    )
                self.assertEqual(issues, ["fixture: worker result FAIL (exit 0)"])
                for row in rows:
                    for path in [row["log"], *row["reports"]]:
                        self.assertTrue((out / path).is_file())
                    for directory in ("artifacts", "logs"):
                        native = out / row["name"] / "invocation/reports" / row["name"]
                        raw = native / directory / "raw.json"
                        self.assertTrue(raw.is_file())

    def test_rsync_preserves_shallow_history_for_refs_and_dirty_snapshots(self):
        shallow = self.tmp / "shallow"
        git(self.tmp, "clone", "-q", "--depth=1", self.root.as_uri(), shallow)
        child = shallow / "app/lib"
        git(shallow, "clone", "-q", "--depth=1", self.child.as_uri(), child)
        for mode, ref in (("ref", "HEAD"), ("dirty", None)):
            with self.subTest(mode=mode):
                if ref is None:
                    (child / "value").write_text("shallow worktree")
                source = select_source(shallow, ref, self.tmp / "wip")
                send = prepare_transfer(source, self.tmp / (mode + "-packs"))
                dest = self.deliver(send, mode)
                self.assertEqual(oid(dest), source.commit)
                self.assertEqual((dest / "app/lib/value").read_bytes(),
                                 (child / "value").read_bytes())
                for repo, original in ((dest, shallow), (dest / "app/lib", child)):
                    self.assertEqual(git(repo, "rev-parse", "--is-shallow-repository"), b"true\n")
                    self.assertEqual(git(repo, "rev-list", "--max-parents=0", "HEAD").strip(),
                                     oid(original).encode())
                    git(repo, "fsck", "--strict")



    def test_dirty_submodule_is_captured_with_its_new_files(self):
        git(self.root, "config", "-f", ".gitmodules", "submodule.lib.ignore", "all")
        git(self.root, "commit", "-qam", "hide submodule changes in status")
        (self.child / "value").write_text("worktree")
        (self.child / "extra").touch()
        git(self.root, "config", "submodule.lib.ignore", "all")
        source = select_source(self.root, None, self.tmp / "wip")
        self.assertNotEqual(source.commit, oid(self.root))
        send = prepare_transfer(source, self.tmp / "packs")
        dest = self.deliver(send, "wip-target")
        self.assertEqual(oid(dest), source.commit)
        self.assertEqual(
            oid(dest / "app/lib"), git(dest, "rev-parse", "HEAD:app/lib").decode().strip()
        )
        self.assertEqual((dest / "app/lib/value").read_text(), "worktree")
        self.assertTrue((dest / "app/lib/extra").is_file())

    def test_plan_and_local_reuse_do_not_build_a_worker(self):
        args = ["--repo", str(self.root), "--base", self.base, "--ref", "HEAD"]
        with (patch.object(controller, "build_runner") as build,
              patch.object(cli, "prior_result", return_value=0)):
            self.assertEqual(cli.local(parse_args(["check", "plan", *args])), 0)
            self.assertEqual(cli.local(parse_args(["check", *args, "--reuse"])), 0)
            build.assert_not_called()

    def test_reuse_miss_checks_the_ref_resolved_before_lookup(self):
        git(self.root, "branch", "topic", self.base)
        reports = self.tmp / "reports"
        args = parse_args(["check", "--repo", str(self.root), "--output", str(reports),
                                        "--ref", "topic", "--base", self.base, "--reuse"])

        def miss(repo, parent, head, scope, **filters):
            self.assertEqual(head, self.base)
            git(repo, "branch", "-f", "topic", "HEAD")

        # Stop at host selection after the controller records the selected tree.
        with (patch.object(cli, "lookup", side_effect=miss) as lookup,
              patch.object(cli, "load_profile", return_value=("fast", [], 1)),
              patch.object(controller, "load_profile", return_value=("fast", [], 1)),
              patch.object(controller, "build_runner") as build):
            self.assertEqual(cli.local(args), 1)
        build.assert_not_called()
        lookup.assert_called_once()
        self.assertNotEqual(oid(self.root), self.base)
        manifest = json.loads(next(reports.glob("*/input.json")).read_bytes())
        self.assertEqual(manifest["ref"], "topic")
        self.assertEqual(manifest["head"], self.base)
        self.assertEqual(manifest["snapshot"], self.base)
        self.assertEqual(manifest["lib"], self.module_base)

    def test_failed_dirty_run_restores_the_checked_tree_after_the_caller_moves_on(self):
        (self.root / "untracked").write_text("checked root")
        (self.child / "value").write_text("checked child")
        original = oid(self.root)
        options = argparse.Namespace(ref=None, only=None, base="base", timeout=60,
                                     kunit_backend="qemu", keep_logs=False)
        out = self.tmp / "report"
        out.mkdir()
        with patch.object(controller, "load_profile", return_value=("fast", [], 1)):
            project = bound_project(self.root, self.base)
            self.assertEqual(controller.with_target(options, self.root, out, project=project), 1)
        manifest = json.loads((out / "input.json").read_bytes())
        (self.root / "untracked").write_text("new root edits")
        (self.child / "value").write_text("new child edits")
        task = self.tmp / "repair"
        cli = Path(__file__).resolve().parents[2] / "bin/ori"
        command = [sys.executable, "-B", cli, "snapshot", "restore", "--json", out, "--repository",
                   self.root, "--worktree", task]
        # A damaged report must not create a checkout.
        (out / "input.json").write_text(json.dumps({**manifest, "tree": original}))
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertFalse(task.exists())
        (out / "input.json").write_text(json.dumps(manifest))
        restored = json.loads(subprocess.check_output(command))
        self.assertEqual(restored["tree"], manifest["tree"])
        self.assertEqual(oid(task), manifest["snapshot"])
        self.assertEqual((task / "untracked").read_text(), "checked root")
        self.assertEqual((task / "app/lib/value").read_text(), "checked child")
        self.assertEqual(oid(task / "app/lib"), manifest["lib"])
        self.assertEqual(git(task, "status", "--porcelain"), b"")
        self.assertEqual((self.child / "value").read_text(), "new child edits")
        self.assertEqual((self.root / "untracked").read_text(), "new root edits")
        self.assertEqual(oid(self.root), original)
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)

    def test_planning_error_also_keeps_dirty_input(self):
        (self.root / "untracked").write_text("WIP")
        options = argparse.Namespace(ref=None, only=None, base="base", timeout=60,
                                     kunit_backend="qemu", keep_logs=False)
        out = self.tmp / "planning-error"
        out.mkdir()
        with (patch.object(controller, "load_profile", return_value=("fast", [], 1)),
              patch.object(fixture("app").checks.planner, "resolve",
                           side_effect=ValueError("invalid registry")),
              self.assertRaisesRegex(ValueError, "invalid registry")):
            project = bound_project(self.root, self.base)
            controller.with_target(options, self.root, out, project=project)
        self.assertTrue((out / "repair-packs/manifest.json").is_file())

    def test_ref_uses_local_module_storage_from_uninitialized_worktree(self):
        linked = self.tmp / "linked"
        git(self.root, "worktree", "add", "-q", "--detach", str(linked))
        git(self.root, "submodule", "deinit", "-q", "-f", "--all")
        source = select_source(linked, "release", self.tmp / "wip")
        self.assertFalse((linked / "app/lib/.git").exists())
        dest = self.deliver(prepare_transfer(source, self.tmp / "packs"), "linked-target")
        self.assertEqual(oid(dest / "app/lib"), self.module_base)

    def test_dirty_snapshot_uses_a_sibling_worktrees_only_module_store(self):
        clean = self.tmp / "clean"
        sibling = self.tmp / "sibling"
        git(self.tmp, "clone", "-q", "--", str(self.root), str(clean))
        git(clean, "worktree", "add", "-q", "--detach", str(sibling))
        git(sibling, "clone", "-q", "--", str(self.child), "app/lib")
        self.assertFalse((clean / ".git/modules/lib").exists())
        (clean / "wip").write_text("pending")
        source = select_source(clean, None, self.tmp / "snapshot")
        self.assertNotEqual(source.commit, source.head)
        self.assertEqual(oid(source.repo / "app/lib"), oid(self.child))
        self.assertFalse((clean / "app/lib/.git").exists())
        self.assertEqual((source.repo / "wip").read_text(), "pending")

    def test_missing_module_objects_fail_before_upload(self):
        git(self.root, "submodule", "deinit", "-q", "-f", "--all")
        shutil.rmtree(self.root / ".git/modules/lib")
        source = select_source(self.root, "release", self.tmp / "wip")
        with self.assertRaisesRegex(ValueError, self.module_base):
            prepare_transfer(source, self.tmp / "packs")
