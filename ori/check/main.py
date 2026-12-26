import json
import os
import subprocess as sp
import sys
from contextlib import contextmanager
from pathlib import Path

from integrations.osa_k import discovery
from ori.osak.analyzers import consume_database, shared_build

from . import lint
from .capabilities import capabilities, managed_path
from .cli import local, parser
from .common import dump
from .packs import unpack
from .project import assigned_project
from .resources import accounted
from .worker import (
    base_environment,
    prepare_checkout,
    reprobe,
    stage_environment,
    worker,
)


@contextmanager
def command_errors():
    try:
        yield
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, sp.CalledProcessError) as e:
        sys.exit(f"ERROR: {e}")


def check_main():
    with command_errors():
        _local(osak=False)


def osak_main():
    with command_errors():
        _local(osak=True)


def _local(*, osak):
    args = sys.argv[1:]
    preview = args[:1] == ["plan"]
    options = parser(preview=preview, osak=osak)
    sys.exit(local(options.parse_args(args[1:] if preview else args)))


def worker_main():
    with command_errors():
        if len(sys.argv) >= 4 and sys.argv[1] == "_account":
            sys.exit(accounted(Path(sys.argv[2]), sys.argv[3:]))
        if len(sys.argv) >= 4 and sys.argv[1] == "_stage_checkout":
            prepare_checkout(Path(sys.argv[2]), Path.cwd())
            os.execvp(sys.argv[3], sys.argv[3:])
        if len(sys.argv) == 6 and sys.argv[1] == "_lint":
            project = assigned_project(sys.argv[2])
            sys.exit(lint.execute(Path.cwd(), project, *sys.argv[3:5], Path(sys.argv[5])))
        if len(sys.argv) == 5 and sys.argv[1] == "_lint_source":
            project = assigned_project(sys.argv[2])
            base, head = sys.argv[3:]
            tree = Path.cwd()
            paths = lint.changed_paths(tree, base, head)
            sys.exit(project.lint_adapter.run_selected(tree, base, head, paths))
        if len(sys.argv) == 3 and sys.argv[1] == "_unpack":
            unpack(Path(sys.argv[2]))
            return
        if len(sys.argv) >= 3 and sys.argv[1] == "_probe":
            checks = assigned_project(sys.argv[2]).checks
            options = sys.argv[3:]
            if "commands" in options:
                marker = options.index("commands")
                for name in options[marker + 1:]:
                    command = checks.commands[name]
                    if command.hooks.probe:
                        command.hooks.probe()
                options = options[:marker]
            if options not in ([], ["kunit"], ["shared"], ["guest"], ["guest", "shared"]):
                raise ValueError("invalid probe options")
            env = dict(os.environ, PATH=managed_path())
            caps = capabilities(env, packages=checks.packages, tools=checks.required_tools,
                                kunit_only="kunit" in options,
                                guest="guest" in options, shared="shared" in options)
            if {"kunit", "guest"}.intersection(options) and checks.kunit.probe:
                checks.kunit.probe(caps)
            print(json.dumps(caps))
            return
        if len(sys.argv) >= 5 and sys.argv[1] == "_probe_checkout":
            run = Path(sys.argv[2])
            checks = assigned_project(sys.argv[3]).checks
            base = base_environment(run, checks)
            results = {}
            for name in sys.argv[4:]:
                cmd = checks.commands[name]
                results[name] = cmd.hooks.checkout_probe(run / "src", cmd.environment(base, run))
            print(json.dumps(results))
            return
        if len(sys.argv) >= 6 and sys.argv[1] == "_probe_scans":
            run = Path(sys.argv[2])
            project = assigned_project(sys.argv[3])
            kit = run / "drivers/src/osa-k"
            cmd = discovery.probe_command(kit, run / "src", project, sys.argv[4:-1])
            env = stage_environment(run, project.checks, json.loads(sys.argv[-1]),
                                    scans=sys.argv[4:-1])
            os.chdir(run / "src")
            os.execve(kit, cmd, env)
        if len(sys.argv) == 4 and sys.argv[1] == "_reprobe":
            run = Path(sys.argv[2])
            project = assigned_project(sys.argv[3])
            print(json.dumps(reprobe(run, project)))
            return
        if len(sys.argv) == 5 and sys.argv[1] == "_shared_build":
            project = assigned_project(sys.argv[2])
            shared_build(project, Path(sys.argv[3]), Path(sys.argv[4]))
            sys.exit(0)
        if len(sys.argv) == 7 and sys.argv[1] == "_consume_database":
            project = assigned_project(sys.argv[2])
            sys.exit(consume_database(project, Path(sys.argv[3]), *sys.argv[4:]))
        if len(sys.argv) == 3 and sys.argv[1] == "_worker":
            directory = Path(sys.argv[2])
            try:
                sys.exit(worker(directory))
            except Exception as exc:
                reports = directory / "reports"
                reports.mkdir(exist_ok=True)
                progress = reports / "progress.json"
                stages = json.loads(progress.read_text())["stages"] if progress.exists() else []
                stages.append(
                    dict(name="worker", state="ERROR", reason=str(exc), examples=[], exit_code=None)
                )
                dump(reports / "summary.json", dict(state="ERROR", reason=str(exc), stages=stages))
                raise
        raise ValueError("invalid worker command")
