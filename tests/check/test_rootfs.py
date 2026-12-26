"""Offline dependency collection for optional project scripts."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projects.patch_lint import RUFF_VERSION
from tools.container import wheel_index


class RootfsTest(unittest.TestCase):
    def test_offline_lint_includes_the_default_and_project_ruff_pins(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        with patch.object(wheel_index.subprocess, "run") as run:
            index = Path(tmp) / "index"
            osa_k = Path(__file__).resolve().parents[2] / "projects/osa-k"
            wheel_index.build([osa_k], index, RUFF_VERSION)
            self.assertEqual({call.args[0][-1] for call in run.call_args_list},
                             {f"ruff=={RUFF_VERSION}", "ruff==0.17.7"})
            self.assertTrue((index / "index.html").is_file())

    def test_build_wheels_once_per_distinct_dependency_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts, tests = (Path(tmp) / name for name in ("scripts", "tests"))
            metadata = '# /// script\n# dependencies = ["{}"]\n# ///\n'
            for root in (scripts, tests):
                root.mkdir()
                (root / "runner.py").write_text(metadata.format("shared"))
            (tests / "probe.py").write_text(metadata.format("external"))
            with patch.object(wheel_index.subprocess, "run") as run:
                wheel_index.build([scripts, tests], Path(tmp) / "index", RUFF_VERSION)
            built = [call.args[0][-1] for call in run.call_args_list]
            self.assertEqual(built, ["external", f"ruff=={RUFF_VERSION}", "shared"])
