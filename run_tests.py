"""Run both harness suites from the repository root with one verdict."""

import sys
import unittest
from contextlib import chdir
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    sys.path[1:1] = [str(ROOT / "workflow"), str(ROOT / "tools")]
    tests = unittest.TestSuite()
    with chdir(ROOT):
        for suite in ("tests/cli", "tests/check"):
            cases = unittest.TestLoader().discover(suite, top_level_dir=str(ROOT))
            count = cases.countTestCases()
            if not count:
                raise SystemExit(f"No tests found in {suite}")
            print(f"{suite}: {count} tests", flush=True)
            tests.addTests(cases)
        result = unittest.TextTestRunner(verbosity=2).run(tests)
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    sys.exit(main())
