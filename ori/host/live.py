"""Keep one independent read-only SSH session per selected target while watching."""

import asyncio
import contextlib
import json
import sys
import time
import tomllib
from importlib.resources import files

from ori.check.profile import ssh_target
from ori.common.git import CheckError
from ori.common.ssh import ssh

from . import history


def configured_hosts(config):
    data = tomllib.loads(config.expanduser().read_text())
    try:
        names = {name: ssh_target(spec) for name, spec in data["hosts"].items()}
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError(f"invalid host configuration in {config}: {error}") from error
    if not names:
        raise ValueError(f"no configured hosts in {config}")
    return data, names


def targets(names, selected):
    if selected in names:
        return {names[selected]: selected}
    by_target = {target: name for name, target in names.items()}
    if not selected:
        return by_target
    if selected not in by_target:
        raise CheckError(f"unknown host {selected!r}")
    return {selected: by_target[selected]}


def reader_command(target, watch):
    code = files("ori.check").joinpath("occupancy.py").read_text()
    code += "\n" + files("ori.host").joinpath("probe.py").read_text()
    code += f"\nserve(HostUsage(), {watch!r})\n"
    return ssh(target, ["python3", "-u", "-c", code])


async def observe(target, watch, latest):
    while True:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *reader_command(target, watch), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=1024 * 1024,
            )
            while True:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=10)
                if not line:
                    raise ValueError("SSH or host reader exited")
                sample = json.loads(line)
                if not isinstance(sample, dict) or not isinstance(sample.get("runs"), list):
                    raise ValueError("invalid host snapshot")
                if not {"cpus", "busy_cpus", "pressure", "memory_bytes", "available_bytes",
                        "missing"} <= sample.keys():
                    raise ValueError("incomplete host snapshot")
                latest[target] = sample
                if not watch:
                    return
        except (OSError, ValueError, TimeoutError) as exc:
            latest[target] = dict(error=str(exc) or "host reader timed out")
        finally:
            if process:
                process.stdin.close()
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                await process.wait()
        if not watch:
            return
        await asyncio.sleep(5)


def frame(names, latest, details):
    hosts = [dict(name=name, target=target, **latest.get(target, dict(error="connecting")))
             for target, name in names.items()]
    incomplete = any(row.get("error") or row.get("missing") for row in hosts)
    return dict(status="INCOMPLETE" if incomplete else "PASS", at=time.time(), hosts=hosts,
                details=details, recent=history.recent(names))


async def monitor(names, args):
    latest = {}
    async with asyncio.TaskGroup() as group:
        for target in names:
            group.create_task(observe(target, args.watch, latest))
        if args.watch:
            await asyncio.sleep(0.8)
            while True:
                if sys.stdout.isatty():
                    print("\033[H\033[2J", end="")
                args.display(frame(names, latest, bool(args.host)))
                sys.stdout.flush()
                await asyncio.sleep(2)
    return frame(names, latest, bool(args.host))


def status(args):
    if args.watch and args.json:
        raise CheckError("use --json for one snapshot or --watch for a live table")
    _, configured = configured_hosts(args.config)
    names = targets(configured, args.host)
    try:
        return asyncio.run(monitor(names, args))
    except KeyboardInterrupt:
        args.display = lambda result: None
        return dict(status="PASS")
