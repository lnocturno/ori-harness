"""Consume the public self-test contract of the checkout under test."""

import hashlib
import json
import math
import subprocess
from collections import Counter
from pathlib import Path

from integrations.osa_k.cli import version_check
from ori.check.commands import CommandHooks
from ori.check.common import read_object
from ori.check.project import ProjectChecks
from ori.check.readiness import require_zstd


def probe(root, env):
    proc = subprocess.run(["./osa-k", "self-test", "--probe", "--format", "json"],
                          cwd=root, env=env, capture_output=True, timeout=60)
    if proc.returncode not in (0, 2) or not proc.stdout:
        raise ValueError(f"self-test probe exited {proc.returncode}: "
                         + proc.stderr.decode(errors="replace").strip())
    data = json.loads(proc.stdout)
    version_check(data)
    resources = data.get("resources")
    if (proc.returncode or data.get("state") != "ready" or data.get("errors") != []
            or not isinstance(resources, dict)
            or not all(isinstance(p, str) and p for p in resources.values())):
        raise ValueError(f"self-test environment incomplete: {data.get('errors')}")
    # The self-test probe lists paths, without project probe's observed_sha256.
    assets = {}
    for value in set(resources.values()):
        path = Path(value)
        if not path.is_absolute() or not path.is_file():
            raise ValueError(f"unconfirmed self-test resource: {value}")
        with path.open("rb") as stream:
            assets[value] = hashlib.file_digest(stream, "sha256").hexdigest()
    if not assets:
        raise ValueError("empty self-test resource inventory")
    return dict(resources=resources, sha256=assets)


def verify(directory, status, snapshot):
    result = read_object(directory / "result.json")
    version_check(result)
    keys = ("failures", "errors", "skipped", "expected_failures", "unexpected_successes")
    problems = result.get("problems")
    seconds = result.get("seconds")
    if (type(status) is not int or type(result.get("status")) is not int
            or result["status"] != status
            or type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0
            or any(type(result.get(k)) is not int or result[k] < 0 for k in (*keys, "tests"))
            or not isinstance(problems, list) or not all(
                isinstance(p, dict) and isinstance(p.get("kind"), str)
                and isinstance(p.get("reason"), str) and isinstance(p.get("test"), str | None)
                and "test" in p for p in problems)):
        raise ValueError("invalid OSA-K self-test result")
    if status not in (0, 1) or not result["tests"] or result["skipped"]:
        raise ValueError(f"unconfirmed OSA-K self-test: {result.get('state')}, "
                         f"{result['tests']} tests, {result['skipped']} skipped")
    counts = Counter(p["kind"] for p in problems)
    failed = bool(result["failures"] or result["errors"] or result["unexpected_successes"])
    if (counts != Counter({k: result[k] for k in keys}) or failed != bool(status)
            or result["state"] != ("failed" if failed else "passed")
            or result["expected_failures"] > result["tests"]):
        raise ValueError("inconsistent OSA-K self-test verdict")
    return {"tests": result["tests"]}


CHECKS = ProjectChecks(hooks={
    "python": CommandHooks(probe=require_zstd, checkout_probe=probe, verify=verify),
})
