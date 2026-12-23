"""Run both harness test suites with one unittest verdict."""

import sys
import unittest
from contextlib import chdir
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class Suite(unittest.TestSuite):
    """Preserve the working directory used by each standalone suite."""

    def __init__(self, directory, source):
        self.directory = ROOT / directory
        with chdir(self.directory):
            super().__init__(unittest.TestLoader().discover(source))
        count = self.countTestCases()
        path = Path(directory) / source
        if not count:
            raise SystemExit(f"No tests found in {path}")
        print(f"{path}: {count} tests", flush=True)

    def run(self, *args, **kwargs):
        with chdir(self.directory):
            return super().run(*args, **kwargs)


def main():
    sys.path.insert(1, str(ROOT / "tools"))
    tests = unittest.TestSuite([Suite(".", "workflow"), Suite("tools", "tests")])
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    sys.exit(main())
