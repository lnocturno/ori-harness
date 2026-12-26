"""Use one snapshot of the shared sources for report identity and worker transfer."""

import zipfile
from functools import cache
from importlib.resources import files


def sources(root, prefix):
    for entry in sorted(root.iterdir(), key=lambda path: path.name):
        name = f"{prefix}/{entry.name}"
        if entry.is_dir() and entry.name != "__pycache__":
            yield from sources(entry, name)
        elif entry.name.endswith((".py", ".sh")):
            yield name, entry.read_bytes()


@cache
def runtime_files():
    resources = {"ori/__init__.py": files("ori").joinpath("__init__.py").read_bytes()}
    for package in ("check", "osak"):
        resources.update(sources(files(f"ori.{package}"), f"ori/{package}"))
    resources.update(sources(files("integrations"), "integrations"))
    shared = files("projects")
    for name in ("__init__.py", "adapter.py", "manifest.py", "patch_lint.py"):
        resources["projects/" + name] = (shared / name).read_bytes()
    config = shared / "ruff.toml"
    if not config.is_file():
        config = shared.parent / "workflow" / "ruff.toml"
    resources["projects/ruff.toml"] = config.read_bytes()
    return resources


def build_runner(target, project):
    """Package one assignment just before transfer. Workers run it with python3."""
    with zipfile.ZipFile(target, "w") as archive:
        entry = "from ori.check.main import worker_main\nworker_main()\n"
        archive.writestr(zipfile.ZipInfo("__main__.py"), entry)
        for path, data in runtime_files().items():
            archive.writestr(zipfile.ZipInfo(path), data)
        for path, data in project.adapter.members:
            archive.writestr(zipfile.ZipInfo("projects/selected/" + path), data)
    return target
