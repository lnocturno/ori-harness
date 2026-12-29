"""Workstation rendering keeps text legible in terminals and captured logs."""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from ori.host import table as hosts
from ori.journal import table as journal
from ori.ui.console import console, text
from ori.ui.table import Row, comparison, grid


class Terminal(unittest.TestCase):
    def render(self, tty, **environment):
        stream = io.StringIO()
        stream.isatty = lambda: tty
        with (redirect_stdout(stream),
              patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "50",
                                      **environment}, clear=True)):
            out = console()
            out.print(text("[bold]✓\x1b[2J", "ready"))
            hosts = ["check", "aicnvme1", "server", "vm_a", "vm_b", "vm_c"]
            cells = [text("5189e3fb")] * len(hosts)
            comparison(out, "Analyzer", hosts, [Row("checkpatch", cells)])
        return stream.getvalue()

    def test_colors_are_terminal_only_and_remote_text_is_literal(self):
        colored = self.render(True)
        self.assertIn("\x1b[", colored)
        self.assertIn("[bold]✓ [2J", colored)
        self.assertNotIn("\x1b[2J", colored)
        for plain in (self.render(False, FORCE_COLOR="1"), self.render(True, NO_COLOR="1"),
                      self.render(True, TERM="dumb")):
            self.assertNotIn("\x1b", plain)

    def test_grids_and_comparisons_fit_their_content_on_wide_screens(self):
        def display(width):
            with redirect_stdout(io.StringIO()) as stream:
                out = console()
                out.width = width
                out.print(grid(("Host", "Status"), [("vm_a", "Online")], width=width))
                comparison(out, "Stage", ["vm_a"], [Row("Build", [text("Ready")])])
            return stream.getvalue()

        self.assertEqual(display(80), display(272))

    def test_split_at_host_boundaries_with_repeated_row_names(self):
        output = self.render(True, NO_COLOR="1")
        self.assertLessEqual(max(map(len, output.splitlines())), 50)
        self.assertEqual(output.count("Analyzer"), 2)
        self.assertEqual(output.count("checkpatch"), 2)
        self.assertEqual(output.count("5189e3fb"), 6)
        self.assertRegex(output, r"Analyzer\s+check\s+aicnvme1\s+server")
        self.assertRegex(output, r"Analyzer\s+vm_a\s+vm_b\s+vm_c")

    def test_command_discovery_and_json_work_without_site_packages(self):
        ori = Path(__file__).resolve().parents[2] / "bin/ori"
        for command in (["host", "status", "--help"], ["mr", "status", "--help"],
                        ["host", "config", "--json", "--config", str(ori / "absent")]):
            result = subprocess.run([sys.executable, "-ISB", ori, *command], capture_output=True,
                                    text=True)
            self.assertEqual(result.returncode, 2 if "--json" in command else 0, result.stderr)
            self.assertNotIn("\033", result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            if "--json" in command:
                self.assertIn('"status": "BLOCKED"', result.stdout)

    def test_watch_replaces_the_terminal_frame_but_emits_plain_snapshots_in_pipes(self):
        snapshot = dict(at=0, hosts=[], recent=[], details=False)
        with (patch.object(hosts, "Live") as live,
              patch.object(hosts, "console", return_value=Mock(is_terminal=True, width=80))):
            with hosts.watch() as update:
                update(snapshot)
                update(snapshot)
            live.assert_called_once()
            self.assertEqual(live.return_value.__enter__.return_value.update.call_count, 2)
            live.return_value.__exit__.assert_called_once()
        with redirect_stdout(io.StringIO()) as output, hosts.watch() as update:
            update(snapshot)
            update(snapshot)
        self.assertEqual(output.getvalue().count("Hosts"), 2)
        self.assertNotIn("\033", output.getvalue())

    def test_journal_sanitizes_remote_values_and_preserves_line_breaks(self):
        row = dict(id="F-1", project="app", source="mr", priority="high",
                   title="[bold] Example", status="open", path="main.py", base="abcdef",
                   description="First\nSecond\033[2J", observations=[], history=[])
        row["observations"].append(dict(id="O-2", source="manual", base="abcdef",
                                        description="Step one\nStep two", assessments=[]))
        with redirect_stdout(io.StringIO()) as output:
            journal.display(dict(items=[row], next_page=2))
        value = output.getvalue()
        self.assertIn("[bold] Example", value)
        self.assertIn("First\nSecond [2J", value)
        self.assertIn("Step one\nStep two", value)
        self.assertIn("Next page  2", value)
        self.assertNotIn("\033", value)
