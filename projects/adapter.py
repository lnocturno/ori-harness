"""Freeze explicitly enabled extensions for local execution and remote delivery."""

import atexit
import hashlib
import sys
import tempfile
from dataclasses import dataclass
from functools import cache, cached_property
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


def sources(root, prefix):
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.name == "__pycache__":
            continue
        if isinstance(entry, Path) and entry.is_symlink():
            raise ValueError(f"unexpected link in project extension: {entry}")
        name = f"{prefix}/{entry.name}"
        if entry.is_dir():
            yield from sources(entry, name)
        elif entry.name.endswith(".py"):
            yield name, entry.read_bytes()


@dataclass(frozen=True)
class Adapter:
    members: tuple[tuple[str, bytes], ...] = ()

    @classmethod
    def read(cls, path, manifest, extensions):
        if (not isinstance(extensions, list)
                or any(name not in ("checks", "lint") for name in extensions)
                or len(extensions) != len(set(extensions))):
            raise ValueError(f"{path}: expected unique project.extensions from checks and lint")
        members = [("project.toml", manifest)]
        for name in sorted(extensions):
            directory = path.parent / name
            if (isinstance(directory, Path) and directory.is_symlink()
                    or not (directory / "__init__.py").is_file()):
                raise ValueError(f"{path}: expected extension package {name}")
            members.extend(sources(directory, name))
        return cls(tuple(members))

    @cached_property
    def digest(self):
        digest = hashlib.sha256()
        for name, data in self.members:
            digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
        return digest.hexdigest()

    def module(self, name):
        if not any(path == f"{name}/__init__.py" for path, _ in self.members):
            return None
        try:
            return import_module(f"{package(self)}.{name}")
        except (ImportError, SyntaxError) as exc:
            raise ValueError(f"cannot import project extension {name}: {exc}") from exc


@cache
def snapshot(adapter):
    """Expose the frozen manifest and packages to local helpers."""
    temp = tempfile.TemporaryDirectory(prefix="ori-adapter-")
    atexit.register(temp.cleanup)
    root = Path(temp.name)
    for path, data in adapter.members:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


@cache
def package(adapter):
    init = snapshot(adapter) / "__init__.py"
    init.touch()
    name = "_ori_" + adapter.digest
    spec = spec_from_file_location(name, init)
    sys.modules[name] = module_from_spec(spec)
    return name
