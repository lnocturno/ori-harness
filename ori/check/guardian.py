"""Run via SSH before transfer. The open SSH channel owns the workspace."""

import contextlib
import fcntl
import os
import re
import select
import shutil
import signal
import sys
import tempfile
from pathlib import Path


def cleanup(run):
    (run / "cancel").touch()
    with (run / "active.lock").open("a") as active:
        fcntl.flock(active, fcntl.LOCK_EX)
        shutil.rmtree(run)


def abandoned(path):
    with (path / "guardian.lease").open() as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def main(base, timeout=60, *, previous=None):
    parent = Path(base) / f"ori-check-runs-{os.getuid()}"
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if parent.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"expected private workspace parent: {parent}")
    with (parent / "create.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in parent.glob("ori-check.*"):
            with contextlib.suppress(FileNotFoundError):
                if abandoned(path):
                    cleanup(path)
        if previous is None:
            run = Path(tempfile.mkdtemp(prefix="ori-check.", dir=parent))
        else:
            # Compiler records contain absolute paths. Never attach to a live job.
            run = Path(previous)
            if run.parent != parent or not re.fullmatch(r"ori-check\.[a-zA-Z0-9_-]+", run.name):
                raise ValueError("invalid probe workspace")
            run.mkdir(mode=0o700)
        lease = (run / "guardian.lease").open("x")
        fcntl.flock(lease, fcntl.LOCK_EX)

    def end(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGHUP, end)
    signal.signal(signal.SIGTERM, end)
    try:
        print(run, flush=True)
        while select.select([0], [], [], timeout)[0] and os.read(0, 4096):
            pass
    finally:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        cleanup(run)
        lease.close()


if __name__ == "__main__":
    main(sys.argv[1], previous=sys.argv[2] if len(sys.argv) > 2 else None)
