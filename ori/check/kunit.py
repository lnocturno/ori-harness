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


def validate_backend(tasks, options):
    if JOB.name in tasks and options.get("kunit_backend") != "qemu":
        raise ValueError("KUnit requires the QEMU backend")


def guest_memory_gib(guest_mib):
    """Reserve whole GiB for guest RAM plus one GiB for QEMU."""
    return (guest_mib + 1023) // 1024 + 1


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


def issues(host, caps):
    problems = [f"unavailable: {item}" for item in caps["guest_missing"]]
    if caps.get("kunit_debugfs") is False:
        problems.append("KUnit debugfs disabled")
    if not host.guest_cpus or not host.guest_mib:
        problems.append("KUnit requires guest_cpus and guest_mib")
    else:
        if host.cpus < host.guest_cpus:
            problems.append(f"needs {host.guest_cpus} vCPUs, budget {host.cpus}")
        minimum = guest_memory_gib(host.guest_mib)
        if host.ram_gib < minimum:
            problems.append(f"needs {minimum} GiB including QEMU, budget {host.ram_gib} GiB")
    return problems


def guest_command(work, dest, args, kernel, options, boot_args=()):
    command = f"cd {shlex.quote(str(work))} && exec {shlex.join(args)}"
    # QEMU reopens stdout and stderr for several serial ports. A pipe prevents
    # those opens from truncating the log and preserves the runner exit status.
    return [
        "bash", "-o", "pipefail", "-c", '"$@" 2>&1 | cat', "virtme-console",
        "virtme-run",
        "--kimg", f"/boot/vmlinuz-{kernel}",
        "--mods", "auto",
        "--memory", f"{options['memory']}M",
        "--cpus", str(options["guest_cpus"]),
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


@dataclass(frozen=True)
class Guest:
    checks: object
    cfg: dict
    kernel: str
    reports: Path

    @property
    def cpus(self):
        return self.cfg["options"]["guest_cpus"]

    def build(self, stage, work, shared_build, jobs):
        """Build once on the host, independently of the QEMU topology."""
        policy = self.checks.kunit

        def verify(location, fields, examples, status):
            verify_build(location, status)

        stage(BUILD, work, shared_build or policy.build(self.kernel, jobs), jobs,
              build=True, checkout=True, verify=verify)

    def run(self, stage, record, work, built):
        policy = self.checks.kunit
        options = self.cfg["options"]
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
        command = guest_command(work, dest, args, self.kernel, options, policy.boot_args)
        stage(RUN, work, command, self.cpus, memory=guest_memory_gib(options["memory"]),
              verify=check_guest,
              artifacts=("*/result.json", "*/ktap/*.ktap", *policy.guest_artifacts))
