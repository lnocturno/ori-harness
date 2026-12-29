"""One private read snapshot and checkpoint directory per assignment."""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from ori.common.git import CheckError
from ori.common.task_tree import require


@contextmanager
def lock(folder):
    """Serialize a local command with the controller's final drain and revocation."""
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(path)


def grant_path(folder, attempt):
    return folder / f"{attempt}.grant"


def issue(folder, role, attempt, *, expires=None, prefix="", base=None):
    path = grant_path(folder, attempt)
    write(path, dict(path=str(path), role=role, attempt=attempt, expires=expires,
                     prefix=prefix, base=base))
    return path


def revoke(path):
    with lock(path.parent):
        path.unlink(missing_ok=True)


@contextmanager
def access(path):
    path = Path(path).absolute()
    if path.suffix != ".grant" or not path.is_file() or path.is_symlink():
        raise ValueError("inactive journal assignment")
    with lock(path.parent):
        grant = json.loads(path.read_bytes())
        if (
            not isinstance(grant, dict) or grant.get("path") != str(path)
            or grant.get("attempt") != path.stem
            or not isinstance(grant.get("role"), str)
            or not isinstance(grant.get("prefix"), str)
            or (grant["role"] == "repair" and not isinstance(grant.get("base"), str))
            or "expires" not in grant
            or (grant["expires"] is not None and type(grant["expires"]) not in (int, float))
        ):
            raise ValueError("invalid journal assignment")
        if grant["expires"] is not None and time.time() >= grant["expires"]:
            raise ValueError("expired journal assignment")
        yield grant


def stage(folder, key, item):
    write(folder / "observations" / f"{key}.json", item)
    return dict(id=key)


def checkpoints(folder, validate):
    """Leave bad evidence in place and identify each file that needs attention."""
    found = {}
    errors = []
    output = folder / "observations"
    if output.is_symlink():
        return {}, ["invalid checkpoint directory"]
    try:
        paths = sorted(path for path in output.iterdir() if path.suffix == ".json")
    except OSError as exc:
        return {}, [f"cannot scan checkpoint directory: {exc.strerror}"]
    for path in paths:
        try:
            require(path.is_file() and not path.is_symlink(), "expected a regular file")
            item = json.loads(path.read_bytes())
            require(isinstance(item, dict), "expected an observation")
            validate(path.stem, item)
            found[path.stem] = item
        except (ValueError, OSError, CheckError) as error:
            errors.append(f"{path.name}: {error}")
    return found, errors
