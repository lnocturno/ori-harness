"""Workstation rendering keeps text legible in terminals and captured logs."""

import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ori.ui.console import console, text
from ori.ui.table import Row, comparison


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

    def test_split_at_host_boundaries_with_repeated_row_names(self):
        output = self.render(True, NO_COLOR="1")
        self.assertLessEqual(max(map(len, output.splitlines())), 50)
        self.assertEqual(output.count("Analyzer"), 2)
        self.assertEqual(output.count("checkpatch"), 2)
        self.assertEqual(output.count("5189e3fb"), 6)
        self.assertRegex(output, r"Analyzer\s+check\s+aicnvme1\s+server")
        self.assertRegex(output, r"Analyzer\s+vm_a\s+vm_b\s+vm_c")
