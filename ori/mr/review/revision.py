"""Separate exact forge coordinates from the patch whose review work can be reused."""

import os
import re
import subprocess
import tempfile
from pathlib import Path

from ori.mr.model import LINEAGE, older


def reviewed_as(record):
    return record.get("reviewed_as", record["version"])


def same_patch(record, item):
    return (record["version"] == item["version"]
            or reviewed_as(record) == reviewed_as(item))


def identify(item, repo, previous, cached=None):
    """Reuse only an inspected patch on the same pair of branches and repositories."""
    current = item.get("version")
    if not current or not previous or previous.get("kind") == "baseline" or older(item, previous):
        return
    old = previous["version"]
    if current == old:
        if "reviewed_as" in previous:
            item["reviewed_as"] = reviewed_as(previous)
        return
    if any(current[k] != old[k] for k in LINEAGE):
        return
    if (cached and cached.get("version") == current
            and cached.get("reviewed_as") == reviewed_as(previous)):
        item["reviewed_as"] = reviewed_as(previous)
    elif equivalent(repo, old, current):
        item["reviewed_as"] = reviewed_as(previous)


def equivalent(repo, old, new):
    """Prove tree equality by replaying the old net patch on a private index."""
    pins = [v[k] for v in (old, new) for k in ("base", "head")]
    if not all(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha) for sha in pins):
        return False
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_NO_REPLACE_OBJECTS="1")

    def git(*args, data=b""):
        return subprocess.run(
            ["git", "-C", repo, "-c", "core.hooksPath=/dev/null", "-c",
             "core.sparseCheckout=false", *args], input=data, capture_output=True,
            check=True, timeout=30, env=env,
        ).stdout

    try:
        # A previous review supplies the old objects. Fetch only new pinned commits.
        repo = os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))
        try:
            git("rev-parse", new["base"] + "^{tree}", new["head"] + "^{tree}")
        except subprocess.CalledProcessError:
            git("fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                "--refmap=", "origin", new["base"], new["head"])
        if old["base"] == new["base"]:
            return git("rev-parse", old["head"] + "^{tree}") == git(
                "rev-parse", new["head"] + "^{tree}")
        patch = git("diff", "--no-relative", "--no-renames", "--no-color", "--binary",
                    "--no-ext-diff", "--no-textconv", "--full-index", "--submodule=short",
                    "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/",
                    old["base"], old["head"], "--")
        objects = os.fsdecode(git("rev-parse", "--path-format=absolute",
                                  "--git-path", "objects").strip())
        with tempfile.TemporaryDirectory() as tmp:
            env.update(GIT_INDEX_FILE=str(Path(tmp) / "index"), GIT_OBJECT_DIRECTORY=tmp,
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
            git("read-tree", new["base"])
            if patch:
                git("-c", "apply.ignoreWhitespace=no", "apply", "--cached",
                    "--whitespace=nowarn", data=patch)
            git("diff-index", "--cached", "--quiet", "--ignore-submodules=none",
                new["head"], "--")
            return True
    except (OSError, subprocess.SubprocessError):
        return False
