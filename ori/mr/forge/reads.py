"""Give transient forge read failures one retry without exposing raw diagnostics."""

import re
import subprocess
import time
from http.client import responses


def read_failure(error):
    """Return a cacheable reason and whether a second read could help."""
    if isinstance(error, subprocess.TimeoutExpired):
        return f"timed out after {error.timeout}s", True

    # The CLI can echo arbitrary response text, URLs and credentials. Only keep
    # the HTTP status or a known transport error, never a partial page.
    message = " ".join((error.stderr or b"").decode(errors="replace").split())
    statuses = re.findall(r"\bHTTP ([45][0-9]{2})\b", message)
    if statuses:
        code = int(statuses[-1])
        return f"HTTP {code} {responses.get(code, '')}".rstrip(), code in {
            408, 429, 500, 502, 503, 504,
        }
    for reason in ("connection reset by peer", "connection refused", "unexpected EOF",
                   "TLS handshake timeout", "i/o timeout", "context deadline exceeded",
                   "connection timed out", "temporary failure in name resolution"):
        if reason in message:
            return reason, True
    if re.search(r"\bEOF\.?$", message):
        return "unexpected EOF", True
    for reason in ("no such host", "certificate signed by unknown authority",
                   "certificate has expired", "failed to read configuration"):
        if reason in message:
            return reason, False
    return f"exit status {error.returncode}", False


def run_read(command, endpoint, *, cwd, payload, timeout, env=None):
    """Retry the entire read, discarding any pages from the failed attempt."""
    for attempt in (1, 2):
        try:
            return subprocess.check_output(
                command, cwd=cwd, env=env, input=payload, stderr=subprocess.PIPE, timeout=timeout,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            reason, transient = read_failure(error)
            if not transient or attempt == 2:
                path = endpoint.partition("?")[0]
                suffix = " after two attempts" if attempt == 2 else ""
                raise subprocess.SubprocessError(f"{command[0]} {path}{suffix}: {reason}") from None
            time.sleep(1)
