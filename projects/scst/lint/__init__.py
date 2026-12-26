"""SCST commit and source checks in the worker checkout."""

import subprocess
import sys
import tempfile
from pathlib import Path

from ..checks import evidence
from . import sources


def check_messages(root, base, head):
    failed = False
    try:
        commits = subprocess.check_output(
            ["git", "rev-list", "--reverse", "--no-merges", f"{base}..{head}"],
            cwd=root, text=True,
        ).splitlines()
        with tempfile.TemporaryDirectory(prefix="ori-conform-") as directory:
            message = Path(directory) / "message"
            for commit in commits:
                print(f"Checking commit {commit[:12]}", file=sys.stderr, flush=True)
                message.write_bytes(subprocess.check_output(
                    ["git", "show", "-s", "--format=%B", commit], cwd=root,
                ))
                result = subprocess.run(
                    ["conform", "enforce", "--commit-msg-file", message],
                    cwd=root, stdout=sys.stderr,
                )
                failed |= result.returncode != 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Cannot check SCST messages: {error}", file=sys.stderr)
        return 1
    return int(failed)


def run_selected(root, base, head, paths):
    return check_messages(root, base, head) | sources.run(root, base, head, paths)


def collect(tree, dest):
    evidence.collect_style(tree, dest, None)


def verify(folder, check, manifest):
    if check["name"] == "scs_lint":
        evidence.style(folder, check["exit_code"], manifest["snapshot"])
