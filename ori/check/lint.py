"""Run project linters in the worker's private stage checkout and verify their logs."""

import concurrent.futures
import hashlib
import os
import shutil
import subprocess as sp
import sys
import time
from importlib.resources import files

from .common import HERE, dump, git, oid, read_object


def changed_paths(root, base, head):
    paths = git(root, "diff", "--name-only", "--no-renames", "-z", base, head, "--")
    return [os.fsdecode(p) for p in paths.split(b"\0") if p]


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def execute(tree, project, base, head, dest):
    """The stage scope bounds the entire pool, including child processes."""
    if oid(tree) != head:
        raise ValueError("lint checkout differs from the snapshot")
    git(tree, "merge-base", "--is-ancestor", base, head)
    commands = [("git diff --check", ["git", "diff", "--check", base, head, "--"])]
    env = os.environ.copy()
    plan = project.lint
    if plan:
        for key in plan.unset_env:
            env.pop(key, None)
        commands.extend(plan.wrappers(tree, base))
        if plan.ruff and (selected := plan.ruff.files(tree, changed_paths(tree, base, head))):
            if not plan.ruff.config:
                config = files("projects") / "ruff.toml"
                (tree.parent / "ruff.toml").write_bytes(config.read_bytes())
            commands.append(("ruff", plan.ruff.command(tree, selected)))
    adapter = project.lint_adapter
    if adapter:
        commands.append(("source", [sys.executable, HERE, "_lint_source", project.name,
                                    base, head]))

    def run(item):
        index, (name, argv) = item
        log = dest / f"{index}.log"
        begin = time.monotonic()
        with log.open("wb") as stream:
            try:
                code = sp.run(argv, cwd=tree, env=env, stdout=stream, stderr=sp.STDOUT).returncode
            except OSError as error:
                stream.write(str(error).encode())
                code = 127
        return dict(name=name, exit_code=code, seconds=round(time.monotonic() - begin, 3),
                    log=log.name, sha256=sha(log))

    workers = min(len(commands), int(os.environ["BUILD_JOBS"]))
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        checks = list(pool.map(run, enumerate(commands)))
    for check in checks:
        print(f"\n[{check['name']}]", flush=True)
        with (dest / check["log"]).open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)
    if collect := getattr(adapter, "collect", None):
        collect(tree, dest)
    dump(dest / "checks.json", dict(base=base, head=head, checks=checks))
    return int(any(c["exit_code"] for c in checks))


def verified_checks(folder, status, manifest, project):
    saved = read_object(folder / "checks.json")
    checks = saved["checks"]
    if saved != dict(base=manifest["base"], head=manifest["snapshot"], checks=checks):
        raise ValueError("lint range or results differ from the saved evidence")
    required = {"git diff --check"}
    if project.lint:
        required.update(name for name, _ in project.lint.scripts)
        required.update(name + " (diff)" for name, _ in project.lint.diff_scripts)
    adapter = project.lint_adapter
    if adapter:
        required.add("source")
    if not required <= {c["name"] for c in checks}:
        raise ValueError("missing mandatory lint result")
    for index, check in enumerate(checks):
        if (check["log"] != f"{index}.log" or check["sha256"] != sha(folder / check["log"])
                or type(check["exit_code"]) is not int or not 0 <= check["exit_code"] < 126):
            raise ValueError("invalid lint result or log")
        if validate := getattr(adapter, "verify", None):
            validate(folder, check, manifest)
    if status != int(any(c["exit_code"] for c in checks)):
        raise ValueError("lint status differs from individual checks")
    return checks


def stage(launch, work, project, manifest, jobs, dest):
    def results(location, fields, examples, status):
        checks = verified_checks(location, status, manifest, project)
        fields["checks"] = checks
        return ", ".join(c["name"] for c in checks if c["exit_code"])

    command = [sys.executable, str(HERE), "_lint", project.name, manifest["base"],
               manifest["snapshot"], str(dest)]
    # Git always runs. Ruff may have no matching paths in this particular diff.
    limit = 1 + bool(project.lint_adapter)
    if plan := project.lint:
        limit += len(plan.scripts) + len(plan.diff_scripts) + bool(plan.ruff)
    launch("lint", work, command, min(jobs, limit), checkout=True, verify=results,
           artifacts=("checks.json", "[0-9]*.log"))
