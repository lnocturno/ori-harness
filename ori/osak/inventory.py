"""Inspect native analyzer binaries in the worker's search path, without a checkout."""

import hashlib
import os
import platform
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ori.check.fingerprint import managed_bin

# The standalone view covers the full kit. A project supplies its own selection
# and executable overrides through the pinned CLI's public capability inventory.
TOOLS = {
    "checkpatch": ("checkpatch.pl", "CHECKPATCH_PATH"),
    "csa": ("clang", "CSA_CLANG"),
    "clang-tidy": ("clang-tidy", "CLANG_TIDY"),
    "cppcheck": ("cppcheck", None),
    "coccicheck": ("spatch", "spatch"),
    "sparse": ("sparse", None),
    "smatch": ("smatch", None),
}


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
        raise ValueError(f"{name}: missing worker variant for {digest}")
    return directory


def checkpatch(env):
    if override := env.get("CHECKPATCH_PATH"):
        script = Path(override) / "checkpatch.pl"
        if not script.is_file():
            raise ValueError(f"{script} missing")
        return script
    release = env.get("TARGET_KERNEL_RELEASE") or platform.release()
    root = Path("/lib/modules") / release
    trees = [root / "build", root / "source", Path("/usr/src/kernels") / release]
    if env.get("KERNEL_BUILD"):
        trees.insert(0, Path(env["KERNEL_BUILD"]))
    for tree in trees:
        script = tree / "scripts/checkpatch.pl"
        if script.is_file() and os.access(script, os.X_OK):
            return script
    raise ValueError(f"checkpatch.pl missing for {release}")


def locate(name, spec, env):
    if name == "checkpatch":
        return checkpatch(env)
    if digest := spec.get("variant"):
        return variant_directory(name, digest) / name
    binary, override = TOOLS.get(name, (name, None))
    binary = spec.get("binary", binary)
    override = spec.get("override", override)
    selected = env.get(override, binary) if override else binary
    path = shutil.which(selected, path=env["PATH"])
    if not path:
        raise ValueError(f"{selected} missing")
    return Path(path)


def version(name, binary, env):
    command = ["perl", binary] if name == "checkpatch" else [binary]
    result = subprocess.run([*command, "--version"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", timeout=3, check=True)
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise ValueError("empty version response")
    value = next((line for line in lines if re.search(r"\bversion:?\s+\d", line, re.I)),
                 lines[0])
    if name == "cppcheck":
        match = re.match(r"Cppcheck (\d+)\.(\d+)(?:\.\d+)?(?:\s|$)", value)
        if not match or tuple(map(int, match.groups())) < (2, 22):
            raise ValueError(f"{value} requires Cppcheck 2.22+")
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
            path = locate(name, spec, env)
            binary = path.resolve()
            result["path"] = str(binary)
            helpers = spec.get("executables", ["perl"] if name == "checkpatch" else [])
            for tool in helpers:
                if not shutil.which(tool, path=env["PATH"]):
                    raise ValueError(f"missing {tool}")
            # A real scan delegates the full version and resource check to
            # the pinned project's probe after transferring the sources.
            if versions:
                result["version"] = version(name, path, env)
                result["revision"] = source_revision(binary)
                resources(name, binary, env)
            result["state"] = "READY"
        except subprocess.TimeoutExpired:
            result.update(state="UNKNOWN", error="version probe timed out")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            result.update(error=str(exc))
        return result

    with ThreadPoolExecutor(max_workers=7) as pool:
        return dict(zip(selection, pool.map(inspect, selection)))
