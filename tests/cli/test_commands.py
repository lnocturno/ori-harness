"""Exercise the public command tree without a project, transport or forge."""

import unittest

from ori.cli import parse_args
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
                checks = parse_args(["check", *mode, "--base", "main", "--reuse"])
                scans = parse_args(["osak", *mode, "--only", "csa,sparse"])
                self.assertEqual((checks.osak, checks.base, checks.reuse), (False, "main", True))
                self.assertEqual((scans.osak, scans.only), (True, ["csa", "sparse"]))
                self.assertEqual(hasattr(checks, "format"), bool(mode))
                self.assertEqual(hasattr(scans, "format"), bool(mode))
                with self.assertRaises(CheckError):
                    parse_args(["check", *mode, "--only", "csa"])
                with self.assertRaises(CheckError):
                    parse_args(["osak", *mode, "--base", "main"])

    def test_plan_retains_explicit_run_settings(self):
        args = parse_args(["check", "--ref", "topic", "--jobs", "3", "plan", "--format", "json"])
        self.assertEqual((args.ref, args.jobs, args.format), ("topic", 3, "json"))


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
