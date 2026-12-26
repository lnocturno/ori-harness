"""Inspect analyzer prerequisites on the worker before transferring any checkout."""

import hashlib
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ori.check.fingerprint import managed_bin

STATES = ("READY", "MISSING", "INCOMPATIBLE", "BLOCKED", "UNKNOWN")

# The standalone view covers the full kit. A project supplies its own selection
# and executable overrides through the pinned CLI's public capability inventory.
EXTERNAL = {
    "csa": ("clang", "CSA_CLANG"),
    "clang-tidy": ("clang-tidy", "CLANG_TIDY"),
    "cppcheck": ("cppcheck", None),
    "coccicheck": ("spatch", "spatch"),
    "sparse": ("sparse", None),
    "smatch": ("smatch", None),
}
CHECKPATCH_RUNTIME = ("git", "perl", "diff")
TOOLS = ("checkpatch", *EXTERNAL)
HOST_EXECUTABLES = set(CHECKPATCH_RUNTIME) | {binary for binary, _ in EXTERNAL.values()}


class MissingExecutable(ValueError):
    """The selected analyzer itself is absent."""


class IncompatibleVersion(ValueError):
    def __init__(self, value, message):
        super().__init__(message)
        self.value = value


def selection(checks, inventory, names, root):
    selected = {name: dict(inventory["capabilities"][name]["requirements"])
                for name in sorted(names)}
    for tool, relative in checks.scans.variants:
        if tool in selected:
            patch = root / relative
            if not patch.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"{tool}: patch outside the selected checkout")
            selected[tool]["variant"] = hashlib.sha256(patch.read_bytes()).hexdigest()
    return selected


def variant_directory(name, digest):
    directory = managed_bin().parent / "variants" / digest
    if not (directory / name).is_file() or not os.access(directory / name, os.X_OK):
        raise MissingExecutable(f"{name}: missing worker variant for {digest}")
    return directory


def locate(name, spec, env):
    if digest := spec.get("variant"):
        return variant_directory(name, digest) / name
    binary, override = EXTERNAL.get(name, (name, None))
    binary = spec.get("binary", binary)
    override = spec.get("override", override)
    selected = env.get(override, binary) if override else binary
    path = shutil.which(selected, path=env["PATH"])
    if not path:
        raise MissingExecutable(f"{selected} missing")
    return Path(path)


def version(name, binary, env):
    result = subprocess.run([binary, "--version"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", timeout=3, check=True)
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise ValueError("empty version response")
    value = next((line for line in lines if re.search(r"\bversion:?\s+\d", line, re.I)),
                 lines[0])
    if name == "cppcheck":
        match = re.match(r"Cppcheck (\d+)\.(\d+)(?:\.\d+)?(?:\s|$)", value)
        if not match:
            raise ValueError(f"unrecognized Cppcheck version: {value}")
        if tuple(map(int, match.groups())) < (2, 22):
            raise IncompatibleVersion(value.split()[1], "requires Cppcheck 2.22+")
    value = re.sub(r"^.*?\bversion:?\s+|^Cppcheck ", "", value, flags=re.I)
    return value.split(" compiled with ")[0].split(" (")[0][:80]


def source_revision(binary):
    # Identify source and prefix installs by their resolved executable.
    src = binary.parent
    if src.name == "bin" and src.parent.name == "prefix":
        src = src.parent.parent / "src"
    if src.name != "src" or not (src / ".git").exists():
        return None
    try:
        return subprocess.check_output(["git", "-C", src, "rev-parse", "HEAD"],
                                       stderr=subprocess.DEVNULL, text=True, timeout=2).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def resources(name, binary, env):
    if name == "clang-tidy":
        try:
            from yaml import CSafeLoader
            if not CSafeLoader:
                raise ImportError
        except ImportError as exc:
            raise ValueError("missing yaml.CSafeLoader") from exc
    if name == "smatch":
        paths = [binary.parent / "smatch_data", binary.parent.parent / "share/smatch/smatch_data",
                 Path.home() / "share/smatch/smatch_data"]
        if env.get("SMATCH_DATA_DIR"):
            paths = [Path(env["SMATCH_DATA_DIR"])]
        if not any((p / "kernel.unreachable.turn_off").is_file() for p in paths):
            raise ValueError("missing smatch_data")


def inventory(env, selection, *, versions=True):
    def inspect(name):
        spec = selection[name]
        result = dict(state="BLOCKED", version=None, path=None, revision=None)
        try:
            bundled = name == "checkpatch"
            if not bundled:
                path = locate(name, spec, env)
                binary = path.resolve()
                result["path"] = str(binary)
            for tool in spec.get("executables", CHECKPATCH_RUNTIME if bundled else ()):
                if not shutil.which(tool, path=env["PATH"]):
                    raise ValueError(f"missing {tool}")
            # Only the transferred kit can probe its bundled script and resources.
            if versions and not bundled:
                result["version"] = version(name, path, env)
                result["revision"] = source_revision(binary)
                resources(name, binary, env)
            result["state"] = "READY"
        except MissingExecutable as exc:
            result.update(state="MISSING", error=str(exc))
        except IncompatibleVersion as exc:
            result.update(state="INCOMPATIBLE", version=exc.value, error=str(exc))
        except subprocess.TimeoutExpired:
            result.update(state="UNKNOWN", error="version probe timed out")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            result.update(error=str(exc))
        return result

    with ThreadPoolExecutor(max_workers=7) as pool:
        return dict(zip(selection, pool.map(inspect, selection)))
