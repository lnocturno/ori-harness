import io
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from ori_check.worker import stage_environment

from tests.check.check_fixtures import fixture

INSTALLER = Path(__file__).resolve().parents[2] / "tools/install_analyzers.py"


class InstallerTest(unittest.TestCase):
    def test_driver_variant_matches_the_snapshot_and_leaves_other_scans_alone(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            root = Path(home)
            script = runpy.run_path(str(INSTALLER))
            script["BIN"].mkdir(parents=True)
            script["BUILDS"].mkdir()
            default = script["BIN"] / "smatch"
            default.touch(mode=0o755)
            checks = fixture("osak:driver").checks
            fix = root / "src/scripts/variant.patch"
            fix.parent.mkdir(parents=True)
            fix.write_bytes(b"first patch")

            def selected(policy, tool):
                env = stage_environment(root, policy, scans=[tool])
                return Path(shutil.which("smatch", path=env["PATH"])).resolve()

            def step(title, *args, cwd=None, **kwargs):
                if title == "smatch fetch":
                    args[-1].mkdir()
                elif title == "smatch patch":
                    self.assertEqual(args[-1].read_bytes(), b"first patch")
                elif title == "smatch compile":
                    (cwd / "smatch_data").mkdir()
                    (cwd / "smatch_data/kernel.unreachable.turn_off").touch()
                    (cwd / "smatch").touch(mode=0o755)

            with self.assertRaisesRegex(ValueError, "missing worker variant"):
                selected(checks, "smatch")
            build = script["build"]
            with patch.dict(build.__globals__, output=lambda *args: "rev", version=str):
                build("smatch", "rev", 2, Mock(step=step), patch=fix)
            self.assertTrue(selected(checks, "smatch").is_relative_to(script["BUILDS"]))
            self.assertEqual(selected(checks, "sparse"), default)
            self.assertEqual(selected(fixture("osak:app").checks, "smatch"), default)
            fix.write_bytes(b"new patch")
            with self.assertRaisesRegex(ValueError, "missing worker variant"):
                selected(checks, "smatch")

    def test_managed_link_selects_its_build_source(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            root = Path(home) / ".local/share/osa-k"
            src = root / "builds/sparse-sample/src"
            src.mkdir(parents=True)
            (src / "sparse").touch()
            (root / "bin").mkdir()
            (root / "bin/sparse").symlink_to(src / "sparse")

            script = runpy.run_path(str(INSTALLER))
            self.assertEqual(script["BIN"], root / "bin")
            self.assertEqual(script["source_dir"]("sparse"), src)

    def test_refresh_replaces_only_managed_links(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            installer = runpy.run_path(str(INSTALLER))
            directory = installer["BIN"]
            directory.mkdir(parents=True)
            selected = directory / "sparse"
            selected.symlink_to(Path(home) / "missing")
            binary = Path(home) / "sparse"
            binary.touch(mode=0o755)
            installer["link"]("sparse", binary)
            self.assertEqual(selected.readlink(), binary)
            selected.unlink()
            selected.write_text("local wrapper")
            with self.assertRaisesRegex(RuntimeError, "Refusing to replace"):
                installer["link"]("sparse", binary)
            self.assertEqual(selected.read_text(), "local wrapper")

    def test_install_requests_supported_cppcheck_before_linking(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            installer = runpy.run_path(str(INSTALLER))
            log = Mock()
            log.step.side_effect = RuntimeError("no matching package")
            with self.assertRaisesRegex(RuntimeError, "no matching package"):
                installer["install"](False, 1, log)
            self.assertIn("cppcheck >= 2.22", log.step.call_args.args)
            self.assertFalse(installer["BIN"].exists())

    def test_host_setup_uses_the_prepared_kernel_and_publishes_worker_links(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            installer = runpy.run_path(str(INSTALLER))
            script = Path(home) / "scripts/checkpatch.pl"
            script.parent.mkdir()
            script.touch(mode=0o755)
            rpm_bin = Path(home) / "usr/bin"
            rpm_bin.mkdir(parents=True)
            binaries = [rpm_bin / name for name in ("cppcheck", "clang", "clang-tidy")]
            for binary in binaries:
                binary.touch(mode=0o755)
            log = Mock()
            build = Mock()
            install = installer["install"]
            with patch.dict(install.__globals__, kernel_script=lambda: script, RPM_BIN=rpm_bin,
                            master_commit=lambda name: "a" * 40, version=lambda binary: "test",
                            build=build), patch("builtins.print"):
                install(False, 2, log)
            packages = log.step.call_args_list[0].args
            self.assertFalse(any(arg.startswith("kernel-devel") for arg in packages))
            for package in ("cppcheck >= 2.22", "clang", "clang-tools-extra", "python3-pyyaml"):
                self.assertIn(package, packages)
            upgrade = log.step.call_args_list[1].args
            self.assertCountEqual(upgrade[upgrade.index("upgrade") + 1:],
                                  ["cppcheck", "clang", "clang-tools-extra"])
            for binary in (*binaries, script):
                self.assertEqual((installer["BIN"] / binary.name).readlink(), binary)
            self.assertCountEqual([c.args[0] for c in build.call_args_list],
                                  ["smatch", "sparse", "spatch"])

    def test_missing_libyaml_stops_install_before_linking(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            install = runpy.run_path(str(INSTALLER))["install"]
            (Path(home) / "yaml.py").write_text("# PyYAML without the C extension\n")

            def run_probe(title, *args):
                if args[0] == sys.executable:
                    subprocess.run(args, env={**os.environ, "PYTHONPATH": home},
                                   capture_output=True, check=True)

            with patch.dict(install.__globals__, kernel_script=lambda: Path("checkpatch.pl")), \
                    self.assertRaises(subprocess.CalledProcessError) as error:
                install(False, 1, Mock(step=run_probe))
            self.assertIn(b"CSafeLoader", error.exception.stderr)
            self.assertFalse(install.__globals__["BIN"].exists())

    def test_check_updates_uses_package_names_and_distinguishes_dnf_failures(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            check = runpy.run_path(str(INSTALLER))["check_updates"]
            rpm_bin = Path(home)
            (rpm_bin / "cppcheck").touch()
            (rpm_bin / "clang-tidy").touch()
            listing = Mock(return_value="clang.x86_64")
            output = io.StringIO()
            with patch.dict(check.__globals__, URLS={}, RPM_BIN=rpm_bin, output=listing,
                            kernel_script=lambda: None, rpm_owner=lambda path: path.name), \
                    patch("subprocess.run") as query, redirect_stdout(output):
                query.side_effect = [subprocess.CompletedProcess([], rc, stdout="")
                                     for rc in (0, 100, 1)]
                check()
                self.assertEqual(listing.call_args.args[-3:], ("list", "--available", "clang"))
                self.assertEqual([call.args[0][-1] for call in query.call_args_list],
                                 ["cppcheck", "clang-tools-extra"])
                self.assertRegex(output.getvalue(), r"cppcheck\s+current")
                self.assertRegex(output.getvalue(), r"clang\s+missing")
                self.assertRegex(output.getvalue(), r"clang-tidy\s+update available")
                with self.assertRaises(subprocess.CalledProcessError):
                    check()

    def test_standalone_help(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = subprocess.check_output(
                [sys.executable, "-I", INSTALLER, "--help"], cwd=tmp, text=True
            )
        for action in ("install", "status", "check-updates", "rebuild"):
            self.assertIn(action, output)
