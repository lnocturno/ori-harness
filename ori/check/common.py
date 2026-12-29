import json
import subprocess as sp
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_output_lock = threading.Lock()


# In a worker, ori/check/common.py is inside the executable ZIP.
HERE = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Source:
    repo: Path
    head: str
    commit: str


def git(repo, *args, env=None):
    return sp.check_output(["git", "-C", repo, *args], env=env)


def oid(repo):
    return git(repo, "rev-parse", "HEAD").decode().strip()


def read_object(path):
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def dump(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def say(message):
    with _output_lock:
        print(message, flush=True)


@contextmanager
def command_errors():
    try:
        yield
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, sp.CalledProcessError) as e:
        sys.exit(f"ERROR: {e}")
