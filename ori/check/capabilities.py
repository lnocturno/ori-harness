import os
import platform
import shutil
import subprocess as sp
from pathlib import Path

from . import kunit
from .fingerprint import managed_bin
from .resources import SLICE, memory_kib, run_slice, scope_command


def managed_path():
    # Keep relative and empty PATH entries anchored across stage checkouts.
    cwd = os.getcwd()
    entries = os.environ["PATH"].split(os.pathsep)
    return os.pathsep.join([str(managed_bin()), *(os.path.join(cwd, p) for p in entries)])


def tool_inventory(env, kunit_only, packages=None, tools=()):
    if kunit_only:
        return {name: shutil.which(name, path=env["PATH"]) for name in {*kunit.TOOLS, *tools}}
    names = {"git", "make", "python3", *tools}
    if packages:
        names.add("pkg-config")
    tools = {name: shutil.which(name, path=env["PATH"]) for name in sorted(names)}
    for key, modules in (packages or {}).items():
        tools[key] = False
        if not tools["pkg-config"]:
            continue
        try:
            sp.run([tools["pkg-config"], "--exists", *modules],
                   env=env, check=True, timeout=10, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
            tools[key] = True
        except (OSError, sp.SubprocessError):
            pass
    return tools


def runtime_ready(env, *, mounts=False):
    """Verify effective cgroup limits or the namespace privileges required by readers."""
    tools = ("unshare", "mount") if mounts else ("systemd-run", "systemctl", "busctl")
    if not all(shutil.which(name, path=env["PATH"]) for name in tools):
        return False

    def succeeds(command):
        return sp.run(command, env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL,
                      stderr=sp.DEVNULL, timeout=10).returncode == 0

    try:
        if mounts:
            return succeeds(["unshare", "--mount", "--propagation", "private", "true"])
        name = f"oricheck-probe{os.getpid()}.slice"
        unit = f"oricheck-probe{os.getpid()}.scope"
        with run_slice(name, 1):
            # A container manager can accept properties without delegated controllers.
            return succeeds([
                *scope_command(name, 1), "--unit", unit, "sh", "-ec",
                'read quota period < "$1/cpu.max"; test "$quota" = "$period"; '
                'read limit < "$1/$2/memory.max"; test "$limit" = 1073741824',
                "probe", str(SLICE / name), unit,
            ])
    except (OSError, sp.SubprocessError):
        return False


def capabilities(env, *, kunit_only=False, guest=False, shared=False, packages=None, tools=()):
    tools = tool_inventory(env, kunit_only, packages, tools)
    kernel = platform.release()
    headers = Path("/lib/modules") / kernel / "build"
    if not (headers / "Makefile").is_file():
        headers = Path("/usr/src/kernels") / kernel
    return dict(
        kernel=kernel,
        arch=platform.machine(),
        kernel_devel=str(headers) if (headers / "Makefile").is_file() else None,
        cpus=len(os.sched_getaffinity(0)),
        ram_gib=memory_kib("MemTotal") // 1048576,
        **(kunit.probe(env, kernel) if kunit_only or guest else {}),
        tools=tools,
        stage_runtime=runtime_ready(env),
        private_mounts=runtime_ready(env, mounts=True) if shared else None,
    )
