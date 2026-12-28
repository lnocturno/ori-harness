import os
import platform
import shutil
import subprocess as sp
import sys
from pathlib import Path

from . import kunit
from .fingerprint import managed_bin
from .resources import SLICE, Budget, memory_kib, run_slice, scope_command


def managed_path():
    # Keep relative and empty PATH entries anchored across stage checkouts.
    cwd = os.getcwd()
    entries = os.environ["PATH"].split(os.pathsep)
    return os.pathsep.join([str(managed_bin()), *(os.path.join(cwd, p) for p in entries)])


def tool_inventory(env, kunit_only, packages=None, tools=()):
    names = {"git", "rsync", "make", "python3", *tools}
    if kunit_only:
        names.update(kunit.TOOLS)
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


def private_mounts(env):
    if not all(shutil.which(name, path=env["PATH"]) for name in ("unshare", "mount")):
        return False
    try:
        return sp.run(["unshare", "--mount", "--propagation", "private", "true"],
                      env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                      timeout=10).returncode == 0
    except (OSError, sp.SubprocessError):
        return False


def stage_limits(env):
    """Check enforcement, then read the administrator's slice while it is active."""
    tools = ("systemd-run", "systemctl", "busctl")
    if not all(shutil.which(tool, path=env["PATH"]) for tool in tools):
        return None
    name = f"oricheck-probe{os.getpid()}.slice"
    unit = f"oricheck-probe{os.getpid()}.scope"
    try:
        with run_slice(name, Budget(50, 2 << 30, 200)):
            sp.run([
                *scope_command(name, 1), "--unit", unit, "sh", "-ec",
                'read quota period < "$1/cpu.max"; test "$((2*quota))" = "$period"; '
                'test "$(cat "$1/cpu.weight")" = 200; '
                'test "$(cat "$1/memory.max")" = 2147483648; '
                'test "$(cat "$1/$2/memory.max")" = 1073741824',
                "probe", str(SLICE / name), unit,
            ], env=env, check=True, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                timeout=10)
            limits = {}
            quota, period = (SLICE / "cpu.max").read_text().split()
            if quota != "max":
                limits["cpu_percent"] = int(quota) * 100 // int(period)
            memory = (SLICE / "memory.max").read_text().strip()
            if memory != "max":
                limits["memory_bytes"] = int(memory)
            return limits
    except (OSError, ValueError, ZeroDivisionError, sp.SubprocessError):
        return None


def python_zstd():
    if sys.version_info < (3, 14):
        return False
    try:
        from compression import zstd
        return bool(zstd)
    except ImportError:
        return False


def compiler_facts(env, tools):
    def output(tool, option):
        if not tools.get(tool):
            return ""
        try:
            return sp.check_output([tools[tool], option], env=env, stderr=sp.DEVNULL,
                                   text=True, errors="replace", timeout=3).strip()
        except (OSError, sp.SubprocessError):
            return ""

    return dict(
        clang_bpf=any(line.strip().startswith("bpf ") for line in
                      output("clang", "--print-targets").splitlines()),
        libasan=Path(output("gcc", "-print-file-name=libasan.so")).is_file(),
    )


def kernel_facts(headers):
    try:
        config = (headers / ".config").read_text(errors="replace").splitlines()
    except OSError:
        config = []
    return dict(kernel_config=[s for s in config
                               if "CONFIG_KUNIT" in s or "CONFIG_INFINIBAND" in s],
                symvers=(headers / "Module.symvers").is_file(),
                vmlinux_h=(headers / "vmlinux.h").is_file())


def capabilities(env, *, kunit_only=False, guest=False, shared=False, packages=None, tools=()):
    tools = tool_inventory(env, kunit_only, packages, tools)
    kernel = platform.release()
    headers = Path("/lib/modules") / kernel / "build"
    if not (headers / "Makefile").is_file():
        headers = Path("/usr/src/kernels") / kernel
    limits = stage_limits(env)
    return dict(
        kernel=kernel,
        workspace_writable=os.access("/var/tmp", os.W_OK | os.X_OK),
        python_zstd=python_zstd(),
        **(kernel_facts(headers) if kunit_only or guest else {}),
        **compiler_facts(env, tools),
        arch=platform.machine(),
        kernel_devel=str(headers) if (headers / "Makefile").is_file() else None,
        cpus=len(os.sched_getaffinity(0)),
        ram_gib=memory_kib("MemTotal") // 1048576,
        **(kunit.probe(env, kernel) if kunit_only or guest else {}),
        tools=tools,
        stage_runtime=limits is not None, slice_limits=limits,
        private_mounts=private_mounts(env) if shared else None,
    )
