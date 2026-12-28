"""Run both harness suites in a shared process pool with one verdict."""

import os
import sys
import unittest
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import BytesIO, TextIOWrapper
from multiprocessing import get_context
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def shared_fixtures(test):
    module = sys.modules[type(test).__module__]
    if hasattr(module, "setUpModule") or hasattr(module, "tearDownModule"):
        return True
    return any("setUpClass" in cls.__dict__ or "tearDownClass" in cls.__dict__
               for cls in type(test).__mro__ if cls is not unittest.TestCase)


def discover():
    batches = []
    expected = 0
    for path in ("tests/cli", "tests/check"):
        loader = unittest.TestLoader()
        suite = loader.discover(path, top_level_dir=str(ROOT))
        if loader.errors:
            raise SystemExit("\n".join(loader.errors))
        count = suite.countTestCases()
        if not count:
            raise SystemExit(f"No tests found in {path}")
        print(f"{path}: {count} tests", flush=True)
        expected += count
        for module in suite:
            # Keep shared setup and teardown in one process, once per module.
            tests = list(cases(module))
            if any(shared_fixtures(test) for test in tests):
                batches.append(module)
            else:
                batches.extend(tests)
    return batches, expected


class TestOutput(TextIOWrapper):
    def writeln(self, line=""):
        print(line, file=self)


def run_batch(batch):
    with TestOutput(BytesIO(), encoding="utf-8", write_through=True) as output:
        result = unittest.TextTestResult(output, descriptions=True, verbosity=2)
        with redirect_stdout(output), redirect_stderr(output):
            batch(result)
        if not result.wasSuccessful():
            result.printErrors()
        log = output.buffer.getvalue().decode(errors="replace")
    counts = {
        "failures": len(result.failures),
        "errors": len(result.errors),
        "unexpected successes": len(result.unexpectedSuccesses),
        "skipped": len(result.skipped),
        "expected failures": len(result.expectedFailures),
    }
    return result.testsRun, counts, log


def main():
    jobs = os.environ.get("BUILD_JOBS", str(os.process_cpu_count() or 1))
    if not jobs.isdecimal() or int(jobs) < 1:
        raise SystemExit("BUILD_JOBS must be a positive integer")
    with chdir(ROOT):
        batches, expected = discover()
        workers = min(int(jobs), len(batches))
        print(f"Test processes: {workers}", flush=True)
        started = perf_counter()
        ran = 0
        totals = Counter()
        # Each worker must own the temporary project adapters created at import time.
        with ProcessPoolExecutor(max_workers=workers, mp_context=get_context("forkserver")) as pool:
            for count, counts, log in pool.map(run_batch, batches):
                sys.stderr.write(log)
                ran += count
                totals.update(counts)
    if ran != expected:
        raise SystemExit(f"Incomplete run: {ran} of {expected} tests")
    print(f"Ran {ran} tests in {perf_counter() - started:.3f}s", file=sys.stderr)
    issues = ", ".join(f"{key}={n}" for key, n in totals.items() if n)
    print(f"FAILED ({issues})" if issues else "OK", file=sys.stderr)
    return int(bool(issues))


if __name__ == "__main__":
    sys.exit(main())
