"""SCST file checks selected by the combined patch."""

import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

MATRIX_INPUTS = {"nightly/conf/nightly.conf", ".github/kernel-matrix.conf"}
MATRIX = "scripts/kernel/kernel-matrix"
KERNEL_PIN = re.compile(r"scripts/ci/kernel(?:-[0-9]+\.[0-9]+)?\.env")


def language(path):
    with path.open("rb") as stream:
        first = stream.readline(256).decode(errors="replace")
    if first.startswith("#!"):
        if re.search(r"[/\s]python(?:[23](?:\.\d+)?)?(?:\s|$)", first):
            return "python"
        if re.search(r"[/\s]bash(?:\s|$)", first):
            return "bash"
        if re.search(r"[/\s](?:da)?sh(?:\s|$)", first):
            return "sh"
    if path.suffix == ".py":
        return "python"
    if path.name.endswith((".sh", ".bash", "-functions")):
        return "bash"
    return None


def diagnostics(root, name, data=None):
    cmd = ["shellcheck", "-s", "bash", "-x", "-P", "SCRIPTDIR", "-f", "json", name]
    result = subprocess.run(cmd, cwd=root, input=data, stdout=subprocess.PIPE)
    if result.returncode not in (0, 1):
        result.check_returncode()
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or bool(rows) != bool(result.returncode):
        raise ValueError(f"{name}: inconsistent ShellCheck result")
    return rows


def tracked(root, revision, name):
    return bool(subprocess.check_output(["git", "ls-tree", revision, "--", name], cwd=root))


def report(name, rows):
    for row in rows:
        print(f"{name}:{row['line']}:{row['column']}: SC{row['code']} {row['message']}",
              file=sys.stderr)
    return bool(rows)


def sourced_input(root, name, base, changed, tmp):
    """Match existing unused assignments, then check consumers of the selected kernel."""
    subprocess.run(["bash", "-n", name], cwd=root, check=True)
    old = (subprocess.check_output(["git", "show", f"{base}:{name}"], cwd=root)
           if tracked(root, base, name) else None)
    rows = diagnostics(root, name)
    unused = Counter(row["message"] for row in diagnostics(root, "-", old)
                     if row["code"] == 2034) if old is not None and rows else Counter()
    unexpected = []
    for row in rows:
        if row["code"] == 2034 and unused[row["message"]]:
            unused[row["message"]] -= 1
        else:
            unexpected.append(row)
    failed = report(name, unexpected)
    if name in MATRIX_INPUTS:
        return failed

    # build-image's ShellCheck directive always names kernel.env, even for
    # a versioned pin. Stage the actual input under that name for each reader.
    pin = root / name
    readers = ["build-image"]
    if pin.name == "kernel.env":
        readers.append("install-analyzers")
    for reader in readers:
        path = pin.with_name(reader)
        key = str(path.relative_to(root))
        if not path.is_file() or path.is_symlink() or not tracked(root, "HEAD", key) or (
            key in changed and pin.name == "kernel.env"
        ):
            continue
        print(f"Checking {key} with {name}", flush=True)
        subprocess.run(["bash", "-n", key], cwd=root, check=True)
        (tmp / reader).write_bytes(path.read_bytes())
        staged = tmp / "kernel.env"
        staged.write_bytes(pin.read_bytes())
        rows = diagnostics(tmp, reader)
        if rows and old is not None and key not in changed:
            staged.write_bytes(old)
            for prior in diagnostics(tmp, reader):
                if prior["file"] == reader and prior["level"] != "error" and prior in rows:
                    rows.remove(prior)
        failed |= report(key, rows)
    return failed


def check_file(root, name, base, changed, tmp):
    path = root / name
    if path.is_symlink() or not path.is_file():
        return False
    if name in MATRIX_INPUTS or KERNEL_PIN.fullmatch(name):
        return sourced_input(root, name, base, changed, tmp)
    filename = "./" + name
    if path.suffix == ".go":
        if subprocess.check_output(["gofmt", "-l", filename], cwd=root):
            raise ValueError(f"{name}: run gofmt")
        return False
    kind = language(path)
    if kind == "python":
        subprocess.run([sys.executable, "-X", f"pycache_prefix={tmp}", "-m", "py_compile",
                        filename], cwd=root, check=True)
    elif kind:
        subprocess.run([kind, "-n", filename], cwd=root, check=True)
        subprocess.run(["shellcheck", "-s", kind, "-x", "-P", "SCRIPTDIR", filename],
                       cwd=root, check=True)
    return False


def run(root, base, head, paths):
    changed = set(paths)
    failed = False
    try:
        if changed & MATRIX_INPUTS and tracked(root, head, MATRIX):
            changed.add(MATRIX)
        with tempfile.TemporaryDirectory(prefix="ori-scst-lint-") as directory:
            tmp = Path(directory)
            for name in sorted(changed):
                try:
                    failed |= check_file(root, name, base, changed, tmp)
                except (ValueError, subprocess.CalledProcessError) as error:
                    print(f"FAIL {name}: {error}", file=sys.stderr)
                    failed = True
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"BLOCKED SCST lint: {error}", file=sys.stderr)
        return 1
    return int(failed)
