"""Prepare the offline worker's simple index using the checkout's PEP 723 declarations."""

import html
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path


def dependencies(scripts):
    groups = set()
    manifest = scripts / "project.toml"
    if manifest.is_file():
        lint = tomllib.loads(manifest.read_text()).get("lint", {})
        if version := lint.get("ruff", {}).get("version"):
            groups.add((f"ruff=={version}",))
    for script in scripts.rglob("*.py"):
        content = script.read_text()
        block = re.search(r"^# /// script\n((?:#.*\n)+?)# ///$", content, re.M)
        if block:
            metadata = "\n".join(line[1:].lstrip(" ") for line in block[1].splitlines())
            deps = tomllib.loads(metadata).get("dependencies", [])
            if deps:
                groups.add(tuple(sorted(deps)))
    return groups


def build(roots, index, default_ruff):
    groups = {(f"ruff=={default_ruff}",)}
    for root in roots:
        groups.update(dependencies(root))
    index.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        wheels = Path(temporary)
        for deps in sorted(groups):
            subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--wheel-dir", wheels, *deps], check=True
            )
        for wheel in wheels.glob("*.whl"):
            directory = index / wheel.name.split("-")[0].lower().replace("_", "-")
            directory.mkdir(exist_ok=True)
            shutil.copyfile(wheel, directory / wheel.name)
    for directory in [*sorted(index.glob("*/")), index]:
        links = [
            html.escape(p.name) + ("/" if p.is_dir() else "")
            for p in sorted(directory.iterdir())
            if p.name != "index.html"
        ]
        (directory / "index.html").write_text(
            "<!doctype html>\n" + "\n".join(f'<a href="{name}">{name}</a>' for name in links) + "\n"
        )


if __name__ == "__main__":
    from patch_lint import RUFF_VERSION

    build(map(Path, sys.argv[1:]), Path.home() / ".local/share/ori-check/python-index",
          RUFF_VERSION)
