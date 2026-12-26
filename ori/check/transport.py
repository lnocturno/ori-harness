import contextlib
import os
import re
import select
import shlex
import signal
import subprocess as sp
import threading
import time
from functools import partial
from importlib.resources import files

from ori.common.ssh import SSH, ssh

from .packs import write_packs

WORKSPACE_ROOT = "/var/tmp"
SETUP_TIMEOUT = 90
TRANSFER_TIMEOUT = 900


def bounded(command, label, timeout, **kwargs):
    """Bound a service operation even while SSH keepalives still succeed."""
    with sp.Popen(command, start_new_session=True, **kwargs) as proc:
        try:
            output, _ = proc.communicate(timeout=timeout)
        except sp.TimeoutExpired as exc:
            # rsync also owns an SSH child.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise RuntimeError(f"{label} timed out after {timeout}s") from exc
        if proc.returncode:
            raise RuntimeError(f"{label} exited {proc.returncode}")
        return output


def rsync_command(*args):
    return ["rsync", f"--timeout={SETUP_TIMEOUT}", "-e", shlex.join(SSH), *args]


def sync(*args):
    bounded(rsync_command(*args), f"rsync {args[-2]} to {args[-1]}", TRANSFER_TIMEOUT)


def workspace_path(guard, host):
    deadline = time.monotonic() + SETUP_TIMEOUT
    data = bytearray()
    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([guard.stdout], [], [], remaining)[0]:
            raise RuntimeError(f"{host}: workspace startup timed out after {SETUP_TIMEOUT}s")
        chunk = os.read(guard.stdout.fileno(), 4096)
        if not chunk or len(data) + len(chunk) > 4096:
            raise RuntimeError(f"{host}: SSH workspace unavailable")
        data.extend(chunk)
    path = data.decode(errors="replace").strip()
    pattern = re.escape(WORKSPACE_ROOT) + r"/ori-check-runs-\d+/ori-check\.[a-zA-Z0-9_-]+"
    if not re.fullmatch(pattern, path):
        raise RuntimeError(f"{host}: invalid SSH workspace")
    return path


@contextlib.contextmanager
def workspace(host, *, previous=None):
    script = files("ori.check").joinpath("guardian.py").read_text()
    with sp.Popen(
        ssh(host, ["python3", "-c", script, WORKSPACE_ROOT, *([previous] if previous else [])]),
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        bufsize=0,
        start_new_session=True,
    ) as guard:
        try:
            path = workspace_path(guard, host)
            os.set_blocking(guard.stdin.fileno(), False)
        except BaseException:
            guard.kill()
            raise
        done = threading.Event()

        def renew():
            with contextlib.suppress(OSError):
                while not done.wait(5):
                    os.write(guard.stdin.fileno(), b".")

        heartbeat = threading.Thread(target=renew)
        heartbeat.start()
        try:
            yield path
        finally:
            done.set()
            heartbeat.join()
            with contextlib.suppress(BrokenPipeError):
                guard.stdin.close()
            try:
                status = guard.wait(timeout=SETUP_TIMEOUT)
            except sp.TimeoutExpired as exc:
                guard.kill()
                raise RuntimeError(f"{host}: remote workspace cleanup timed out") from exc
            if status:
                raise RuntimeError(f"{host}: remote workspace cleanup unconfirmed")


def prepare_transfer(source, packs, *, drivers=None):
    write_packs(source, packs)
    if drivers:
        write_packs(drivers, packs / "drivers")
    return partial(send_packs, packs)


def send_packs(packs, node, stop, timeout):
    upload = rsync_command("-a", "--", str(packs) + "/", f"{node.host.target}:{node.remote}/packs/")
    commands = [upload, node.command("_unpack", node.remote)]
    run_transfer(node, commands, stop, timeout)


def run_transfer(node, commands, stop, timeout, **kwargs):
    deadline = time.monotonic() + timeout
    with (node.folder / "transfer.log").open("w") as log:
        for command in commands:
            with sp.Popen(
                command, stdout=log, stderr=sp.STDOUT, start_new_session=True, **kwargs
            ) as proc:
                try:
                    while proc.poll() is None:
                        if stop.wait(0.25):
                            raise InterruptedError("cancelled during snapshot transfer")
                        if time.monotonic() >= deadline:
                            raise TimeoutError("snapshot transfer timed out")
                    if proc.returncode:
                        raise RuntimeError(
                            f"{node.host.target}: {command[0]} exited {proc.returncode}"
                            f", see {log.name}"
                        )
                finally:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGTERM)
                        try:
                            proc.wait(timeout=8)
                        except sp.TimeoutExpired:
                            os.killpg(proc.pid, signal.SIGKILL)


def environment_key(host, checks):
    """Check the selected machine without unpacking a snapshot or starting a guest."""
    script = files("ori.check").joinpath("fingerprint.py").read_text()
    inputs = checks.worker_tools, checks.worker_env, checks.kernel_tree_env
    script += f"\nprint(fingerprint(*{inputs!r}))\n"
    command = ["python3", "-c", script]
    raw = bounded(ssh(host.target, command), "worker identity", SETUP_TIMEOUT,
                  stdin=sp.DEVNULL, stdout=sp.PIPE)
    value = raw.decode().strip()
    if not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError(f"{host.target}: invalid worker identity")
    return value
