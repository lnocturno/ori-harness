"""Optional two-stage module build and KUnit execution in an isolated QEMU guest."""

import os
import re
import shlex
import shutil
import subprocess as sp
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass
from pathlib import Path

from .plan import Executor, Job, Stage

TOOLS = ("git", "make", "python3", "gcc")
BUILD = "kunit-build"
RUN = "kunit-run"
JOB = Job("kunit", "test", (Stage(BUILD, Executor.MODULE, phase="build"),
                            Stage(RUN, Executor.GUEST)))


def validate_size(tasks, options):
    if JOB.name not in tasks:
        if "kunit" in options:
            raise ValueError("unexpected KUnit VM settings")
        return
    size = options.get("kunit")
    if (not isinstance(size, dict) or size.keys() != {"cpus", "memory_gib"}
            or any(type(n) is not int or n < 1 for n in size.values())):
        raise ValueError("invalid KUnit VM size")


def guest_memory_gib(size):
    """Allow one GiB for QEMU in addition to guest RAM."""
    return size["memory_gib"] + 1


def debugfs(kernel):
    """Check the guest image's configuration without relying on the host's mount table."""
    for config in (Path(f"/boot/config-{kernel}"), Path(f"/usr/src/kernels/{kernel}/.config"),
                   Path(f"/lib/modules/{kernel}/build/.config")):
        try:
            lines = set(config.read_text(errors="replace").splitlines())
        except OSError:
            continue
        for key in ("CONFIG_DEBUG_FS", "CONFIG_KUNIT_DEBUGFS"):
            if f"# {key} is not set" in lines or f"{key}=n" in lines:
                return False
        if "CONFIG_KUNIT_DEBUGFS=y" in lines:
            return True
    return None


def module_path(env, kernel):
    """Find a loadable guest module without loading it on the host."""
    for tool in ("modinfo", "modprobe", "insmod", "rmmod", "sh"):
        if not shutil.which(tool, path=env["PATH"]):
            return None
    try:
        filename = sp.check_output(
            ["modinfo", "-k", kernel, "-n", "kunit"], env=env, text=True,
            stderr=sp.DEVNULL, timeout=10,
        ).strip()
        module = Path(filename)
        if module.is_absolute() and module.is_file():
            return filename
    except (OSError, sp.SubprocessError):
        pass
    return None


def probe(env, kernel):
    unavailable = [t for t in ("virtme-run", "qemu-system-x86_64")
                   if not shutil.which(t, path=env["PATH"])]
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        unavailable.append("/dev/kvm")
    if not Path(f"/boot/vmlinuz-{kernel}").is_file():
        unavailable.append(f"/boot/vmlinuz-{kernel}")
    return dict(
        kunit_module=module_path(env, kernel),
        kunit_debugfs=debugfs(kernel),
        guest_missing=unavailable,
    )


def guest_command(work, dest, args, kernel, size, boot_args=()):
    command = f"cd {shlex.quote(str(work))} && exec {shlex.join(args)}"
    # QEMU reopens stdout and stderr for several serial ports. A pipe prevents
    # those opens from truncating the log and preserves the runner exit status.
    return [
        "bash", "-o", "pipefail", "-c", '"$@" 2>&1 | cat', "virtme-console",
        "virtme-run",
        "--kimg", f"/boot/vmlinuz-{kernel}",
        "--mods", "auto",
        "--memory", f"{size['memory_gib'] * 1024}M",
        "--cpus", str(size["cpus"]),
        "--rodir", str(work),
        "--rwdir", str(dest),
        "--show-boot-console",
        *boot_args,
        "--script-sh", command,
    ]


def verify_build(location, status):
    """Distinguish a failed Make target from an interrupted worker."""
    if status:
        failure = re.compile(r"make: \*\*\* \[.*: kunit-build\] Error [12]$")
        with (location / "console.log").open(errors="replace") as log:
            if status != 2 or not any(failure.match(line) for line in log):
                raise ValueError("missing KUnit build failure")


@dataclass(frozen=True)
class KUnit:
    """Project build and guest commands and the native result verifier."""

    build: Callable
    command: Callable
    verify: Callable
    _: KW_ONLY
    probe: Callable | None = None
    boot_args: tuple[str, ...] = ()
    guest_artifacts: tuple[str, ...] = ()
    build_template: str = ""
    guest_template: str = ""


@dataclass(frozen=True)
class Guest:
    checks: object
    cfg: dict
    kernel: str
    reports: Path

    @property
    def cpus(self):
        return self.cfg["options"]["kunit"]["cpus"]

    def build(self, stage, work, shared_build, jobs):
        """Build once on the host, independently of the QEMU topology."""
        policy = self.checks.kunit

        def verify(location, fields, examples, status):
            verify_build(location, status)

        stage(BUILD, work, shared_build or policy.build(self.kernel, jobs), jobs,
              build=True, checkout=True, verify=verify)

    def run(self, stage, record, work, built):
        policy = self.checks.kunit
        size = self.cfg["options"]["kunit"]
        # Warnings fail the verdict without preventing the guest from running.
        if built["exit_code"] != 0 or built["state"] not in ("PASS", "FAIL"):
            record(dict(name=RUN, state="BLOCKED", reason="incomplete KUnit build",
                        examples=[], exit_code=None))
            return

        def check_guest(location, fields, examples, status):
            policy.verify(location, self.cfg, status, fields=fields, work=work, examples=examples)

        dest = self.reports / RUN
        dest.mkdir()
        args = policy.command(dest)
        command = guest_command(work, dest, args, self.kernel, size, policy.boot_args)
        stage(RUN, work, command, self.cpus, memory=guest_memory_gib(size),
              verify=check_guest,
              artifacts=("*/result.json", "*/ktap/*.ktap", *policy.guest_artifacts))
