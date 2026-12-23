"""Optional two-stage module build and KUnit execution in an isolated QEMU guest."""

import os
import shlex
import shutil
import subprocess as sp
from collections.abc import Callable
from dataclasses import dataclass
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
    return dict(
        kunit_module=module_path(env, kernel),
        kunit_debugfs=debugfs(kernel),
        qemu=all(shutil.which(t, path=env["PATH"]) for t in ("virtme-run", "qemu-system-x86_64"))
        and os.access("/dev/kvm", os.R_OK | os.W_OK)
        and Path(f"/boot/vmlinuz-{kernel}").is_file(),
    )


def host_supports(host, caps):
    if not host.guest_cpus or not host.guest_mib:
        return False
    return (caps.get("qemu") and caps.get("kunit_debugfs") is not False
            and host.cpus >= host.guest_cpus
            and host.ram_gib >= guest_memory_gib(host.guest_mib))


def guest_command(work, dest, args, kernel, options, container, boot_args=()):
    command = f"cd {shlex.quote(str(work))} && exec {shlex.join(args)}"
    # QEMU reopens stdout and stderr for several serial ports. A pipe prevents
    # those opens from truncating the log and preserves the runner exit status.
    return [
        "bash", "-o", "pipefail", "-c", '"$@" 2>&1 | cat', "virtme-console",
        "virtme-run",
        *(["--force-9p"] if container else []),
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


@dataclass(frozen=True)
class KUnit:
    """Project commands, build inventory and native result contract."""

    build: Callable
    modules: Callable
    command: Callable
    verify: Callable
    probe: Callable | None = None
    verify_build: Callable | None = None
    boot_args: tuple[str, ...] = ()
    build_artifacts: tuple[str, ...] = ()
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

        def inventory(location):
            paths = policy.modules(work, location, self.cfg, self.kernel)
            if not paths or len(paths) != len(set(paths)):
                raise ValueError("empty or duplicate KUnit module inventory")
            for path in paths:
                target = work / path
                if (path.is_absolute() or ".." in path.parts or path.suffix != ".ko"
                        or not target.is_file() or target.resolve() != target):
                    raise ValueError(f"missing KUnit module or invalid path: {path}")
            return list(map(str, paths))

        def verify(location, fields, examples, status):
            if status == 0:
                fields["modules"] = inventory(location)
            if policy.verify_build:
                policy.verify_build(location, self.cfg, status, fields)

        stage(BUILD, work, shared_build or policy.build(self.kernel, jobs), jobs,
              build=True, checkout=True, verify=verify, artifacts=policy.build_artifacts)

    def run(self, stage, record, work, built):
        policy = self.checks.kunit
        options = self.cfg["options"]
        modules = [work / path for path in built.get("modules", ())]
        # Warnings fail the verdict without preventing the guest from running.
        if (built["exit_code"] != 0 or built["state"] not in ("PASS", "FAIL")
                or not modules or not all(path.is_file() for path in modules)):
            record(dict(name=RUN, state="BLOCKED", reason="incomplete KUnit module build",
                        examples=[], exit_code=None))
            return

        def check_guest(location, fields, examples, status):
            policy.verify(location, self.cfg, status, fields=fields, work=work, examples=examples)

        dest = self.reports / RUN
        dest.mkdir()
        args = policy.command(modules, dest)
        command = guest_command(work, dest, args, self.kernel, options, self.cfg["container"],
                                policy.boot_args)
        stage(RUN, work, command, self.cpus, memory=guest_memory_gib(options["memory"]),
              verify=check_guest,
              artifacts=("*/result.json", "*/ktap/*.ktap", *policy.guest_artifacts))
