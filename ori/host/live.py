"""Keep one independent read-only SSH session per selected target while watching."""

import asyncio
import contextlib
import json
import os
import time
from importlib.resources import files

from ori.common.git import CheckError
from ori.common.ssh import ssh

from . import history
from .config import select_hosts


def reader_command(target, watch):
    code = files("ori.check").joinpath("occupancy.py").read_text()
    code += "\n" + files("ori.host").joinpath("probe.py").read_text()
    code += f"\nserve(HostUsage(), {watch!r})\n"
    return ssh(target, ["python3", "-u", "-c", code], connect_timeout=2)


async def diagnostic(stream):
    """Drain stderr throughout a watch, retaining only the last diagnostic."""
    tail = b""
    while chunk := await stream.read(4096):
        tail = (tail + chunk)[-2048:]
    lines = tail.decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else ""


def reader_failure(code, reason):
    # SSH uses 255 for transport, authentication and configuration errors.
    # Other codes belong to the remote reader, even if it mentions a timeout.
    state = "ERROR"
    if code == 255:
        message = reason.lower()
        if ("timed out" in message or "connection timeout" in message
                or message.startswith("timeout")):
            state = "TIMEOUT"
        elif any(s in message for s in (
            "connection refused", "no route to host", "network is unreachable",
            "host is down", "connection reset", "connection closed", "could not resolve hostname",
        )):
            state = "OFFLINE"
    source = "SSH" if code == 255 else "Host reader"
    return dict(state=state, error=reason or f"{source} exited (code {code})")


async def observe(target, watch, latest):
    while True:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *reader_command(target, watch), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=dict(os.environ, LC_ALL="C"), limit=1024 * 1024,
            )
            errors = asyncio.create_task(diagnostic(process.stderr))
            while True:
                async with asyncio.timeout(10):
                    line = await process.stdout.readline()
                    if not line:
                        latest[target] = reader_failure(await process.wait(), await errors)
                        break
                sample = json.loads(line)
                if not isinstance(sample, dict) or not isinstance(sample.get("runs"), list):
                    raise ValueError("invalid host snapshot")
                if not {"cpus", "busy_cpus", "pressure", "memory_bytes", "available_bytes",
                        "disk_free_bytes", "disk_total_bytes", "missing"} <= sample.keys():
                    raise ValueError("incomplete host snapshot")
                latest[target] = dict(sample, state="ONLINE")
                if not watch:
                    return
        except TimeoutError:
            latest[target] = dict(state="TIMEOUT", error="Host reader timed out")
        except (OSError, ValueError) as exc:
            latest[target] = dict(state="ERROR", error=str(exc))
        finally:
            if process:
                process.stdin.close()
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                await process.wait()
                errors.cancel()
                await asyncio.gather(errors, return_exceptions=True)
        if not watch:
            return
        await asyncio.sleep(5)


def frame(names, latest, details):
    hosts = [dict(name=name, target=target, **latest.get(target, dict(state="CONNECTING")))
             for target, name in names.items()]
    incomplete = any(row["state"] != "ONLINE" or row.get("disk_error") or row.get("missing")
                     for row in hosts)
    return dict(status="INCOMPLETE" if incomplete else "PASS", at=time.time(), hosts=hosts,
                details=details, recent=history.recent(names))


async def monitor(names, args):
    latest = {}
    async with asyncio.TaskGroup() as group:
        for target in names:
            group.create_task(observe(target, args.watch, latest))
        if args.watch:
            from .table import watch

            await asyncio.sleep(0.8)
            with watch() as update:
                while True:
                    update(frame(names, latest, bool(args.host)))
                    await asyncio.sleep(2)
    return frame(names, latest, bool(args.host))


def status(args):
    if args.watch and args.json:
        raise CheckError("use --json for one snapshot or --watch for a live table")
    _, hosts = select_hosts(args)
    return sample(args, hosts)


def sample(args, hosts):
    names = {host.target: host.name for host in hosts}
    try:
        return asyncio.run(monitor(names, args))
    except KeyboardInterrupt:
        args.display = lambda result: None
        return dict(status="PASS")
