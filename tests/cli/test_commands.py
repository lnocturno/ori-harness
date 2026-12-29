"""Exercise the public command tree without a project, transport or forge."""

import unittest

from ori.cli import execute, parse_args
from ori.common.git import CheckError
from ori.ui.console import console, text
from ori.ui.table import grid


class Commands(unittest.TestCase):
    def test_singular_host_and_mr_have_separate_handlers(self):
        for name in ("host", "mr"):
            args = parse_args([name, "status", "--json"])
            self.assertTrue(args.json)
            self.assertTrue(args.handler.__module__.startswith(f"ori.{name}."))
        for name in ("hosts", "worker"):
            with self.assertRaises(CheckError):
                parse_args([name, "status"])

    def test_check_and_scan_options_are_scoped_in_both_modes(self):
        for mode in ([], ["plan"]):
            with self.subTest(mode=mode):
                checks = parse_args(["check", *mode, "--base", "main"])
                scans = parse_args(["osak", *mode, "--only", "csa,sparse"])
                self.assertEqual((checks.osak, checks.base), (False, "main"))
                self.assertEqual((scans.osak, scans.only), (True, ["csa", "sparse"]))
                self.assertEqual(hasattr(checks, "json"), bool(mode))
                self.assertEqual(hasattr(scans, "json"), bool(mode))
                with self.assertRaises(CheckError):
                    parse_args(["check", *mode, "--only", "csa"])
                with self.assertRaises(CheckError):
                    parse_args(["osak", *mode, "--base", "main"])

    def test_plans_and_runs_reject_ambiguous_source_selectors(self):
        for command in ("check", "osak"):
            for mode in ([], ["plan"]):
                with self.subTest(command=command, mode=mode), self.assertRaises(CheckError):
                    parse_args([command, *mode, "--project", "demo", "--repo", "."])

    def test_checkout_selection_is_exclusive_across_workflows(self):
        for command in (
            "report verify --head sha", "snapshot restore report --worktree task",
            "branch deliver --worktree task --base a --head b --branch topic",
            "mr review show 3", "mr monitor next", "mr publish prepare --source topic",
            "delegate run", "audit plan --prompt question", "audit run --prompt question",
        ):
            with self.subTest(command=command):
                args = command.split()
                self.assertEqual(parse_args([*args, "--project", "app"]).project, "app")
                self.assertEqual(str(parse_args([*args, "--repo", "tree"]).repo), "tree")
                with self.assertRaises(CheckError):
                    parse_args([*args, "--project", "app", "--repo", "tree"])

    def test_ambiguous_or_removed_sources_are_rejected(self):
        for command in (
            "delegate run --no-repo --project app", "mr monitor next --all --project app",
            "mr review show 3 --repository tree", "report verify --project app",
            "audit register app tree", "audit projects",
        ):
            with self.subTest(command=command), self.assertRaises(CheckError):
                parse_args(command.split())
        result = execute(parse_args(["mr", "publish", "prepare", "--project", "app"]))
        self.assertIn("--source", result["errors"][0])

    def test_only_config_selects_project_settings(self):
        for action in (["list"], ["show", "app"], ["config", "--git"]):
            with self.subTest(action=action), self.assertRaises(CheckError):
                parse_args(["project", *action])

    def test_remote_execution_accepts_only_the_named_host_interface(self):
        for command in (["check"], ["osak"], ["report", "verify", "--head", "abc"]):
            self.assertEqual(parse_args([*command, "--host", "lab"]).host, "lab")
            for flag in ("--profile", "--target"):
                with self.subTest(command=command, flag=flag), self.assertRaises(CheckError):
                    parse_args([*command, flag, "lab"])

    def test_plan_has_only_source_selection_and_display_options(self):
        for command in ("check", "osak"):
            args = parse_args([command, "plan", "--ref", "HEAD", "--project", "demo", "--json"])
            self.assertEqual((args.subcommand, args.ref, args.project), ("plan", "HEAD", "demo"))
            for flag in ("--fresh", "--config", "--timeout", "--output", "--kunit-cpus"):
                with self.subTest(command=command, flag=flag), self.assertRaises(CheckError):
                    extra = [] if flag == "--fresh" else ["1"]
                    parse_args([command, "plan", flag, *extra])

    def test_only_systemd_limits_are_supported(self):
        for command in ("check", "osak"):
            for flag in ("--max-cpus", "--max-memory-gib", "--parallel"):
                with self.subTest(command=command, flag=flag), self.assertRaises(CheckError):
                    parse_args([command, flag, "3"])

    def test_plan_rejects_execution_settings_on_either_side_of_the_action(self):
        for command in ("check", "osak"):
            for options in (["--reuse"], ["--host", "lab"], ["--cpu-quota", "300%"]):
                with self.subTest(command=command, options=options):
                    with self.assertRaises(CheckError):
                        parse_args([command, *options, "plan"])
                    with self.assertRaises(CheckError):
                        parse_args([command, "plan", *options])
        self.assertTrue(parse_args(["check", "--reuse"]).reuse)


class TerminalTables(unittest.TestCase):
    def test_wide_and_combining_characters_and_control_bytes(self):
        rows = [("主", "ready"), ("e\u0301", "two\nlines"), ("x", "a\x1bb")]
        out = console()
        with out.capture() as result:
            out.print(grid(("ID", "Message"), rows))
        first, second, third = result.get().splitlines()[-3:]
        self.assertEqual(text(first.split("ready")[0]).cell_len,
                         text(second.split("two lines")[0]).cell_len)
        self.assertIn("two lines", second)
        self.assertIn("a b", third)
        label = text("主机")
        label.truncate(3, overflow="ellipsis")
        self.assertEqual(label.plain, "主…")
