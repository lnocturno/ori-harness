"""Read-only host identity. Also sent as source before reusing a remote result."""

import hashlib
import os
import platform
import shutil
import subprocess
from pathlib import Path


def managed_bin():
    return Path.home() / ".local/share/osa-k/bin"


def file_identity(path):
    if not path.is_file():
        return None
    info = path.stat()
    return (str(path.resolve()), info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def kernel_inputs(release, tree_env):
    yield Path("/boot") / f"vmlinuz-{release}"
    yield Path("/boot") / f"config-{release}"
    yield Path("/lib/modules") / release / "modules.dep"
    trees = {Path("/lib/modules") / release / "build", Path("/usr/src/kernels") / release}
    if tree_env:
        directory, version = tree_env
        override = os.getenv(version) or release
        trees.add(Path(os.getenv(directory) or f"/lib/modules/{override}/build"))
    for tree in sorted(trees):
        for name in (".config", "Makefile", "Module.symvers"):
            yield tree / name


def fingerprint(executables=(), extra_env=(), tree_env=None):
    digest = hashlib.sha256()
    system = (platform.release(), platform.machine(), platform.python_version())
    digest.update(repr(system).encode())
    if shutil.which("rpm"):
        packages = subprocess.check_output(["rpm", "-qa", "--qf", "%{NEVRA}\\n"], timeout=30)
        digest.update(b"\n".join(sorted(packages.splitlines())))
    keys = ("PATH", "CC", "CFLAGS", "CPPFLAGS",
            "ARCH", "CROSS_COMPILE", "KCFLAGS", "KBUILD_EXTRA_WARN", "PKG_CONFIG_PATH",
            "MAKEFLAGS", "GOARCH", "GOOS", "GOROOT", "GOPATH", "GOMODCACHE", "PERL5LIB")
    for key in sorted({*keys, *extra_env, *(tree_env or ())}):
        digest.update(repr((key, os.getenv(key))).encode())
    # PATH may shadow an RPM without changing the packages or the search path.
    search = os.pathsep.join((str(managed_bin()), os.environ["PATH"]))
    for name in sorted(executables):
        path = shutil.which(name, path=search)
        identity = file_identity(Path(path)) if path else None
        digest.update(repr((name, path, identity)).encode())
    if "virtme-run" in executables:
        for path in kernel_inputs(system[0], tree_env):
            digest.update(repr((str(path), file_identity(path))).encode())
    # Include managed analyzers discovered dynamically by OSA-K.
    tools = managed_bin()
    if tools.is_dir():
        for path in sorted(tools.iterdir()):
            if path.is_file():
                digest.update(repr((path.name, file_identity(path))).encode())
    return digest.hexdigest()
