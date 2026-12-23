import json
import subprocess as sp
import threading
from pathlib import Path

_output_lock = threading.Lock()


# The package lives in tools/ locally and at the root of the ZIP on a worker.
HERE = Path(__file__).resolve().parents[1]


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
