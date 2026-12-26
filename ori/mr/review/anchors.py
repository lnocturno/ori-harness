"""Locate verbatim reviewer quotes on one side of a pinned diff."""

import os
import re
import subprocess
from collections import deque

from ori.mr.model import DiffRefs, Patch

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def quote_hits(diff, lines, side):
    """Yield the first changed line of each match, or its first context line."""
    window = deque(maxlen=len(lines))
    old = new = None
    for row in (diff["patch"] or "").split("\n"):
        if match := HUNK.match(row):
            old, new = map(int, match.groups())
            window.clear()
            continue
        if old is None or not row or row[0] not in " +-":
            continue
        kind = row[0]
        position = {}
        if kind != "+":
            position["old_line"] = old
            old += 1
        if kind != "-":
            position["new_line"] = new
            new += 1
        if side + "_line" not in position:
            continue
        content = row[1:].removesuffix("\r")
        window.append((content, position))
        if content == lines[-1] and [s for s, _ in window] == lines:
            anchor = next((p for _, p in window if len(p) == 1), window[0][1])
            yield window[0][1][side + "_line"], {
                "old_path": diff["old_path"] or diff["new_path"],
                "new_path": diff["new_path"] or diff["old_path"], **anchor,
            }


def unique_line(repo, commit, path, lines):
    """Find a single full-line match, including occurrences outside the supplied hunks."""
    try:
        blob = subprocess.check_output(
            ["git", "-C", repo, "cat-file", "blob", f"{commit}:{path}"],
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    content = b"\n" + blob.replace(b"\r\n", b"\n").removesuffix(b"\n") + b"\n"
    quote = ("\n" + "\n".join(lines) + "\n").encode()
    offset = content.find(quote)
    if offset < 0 or content.find(quote, offset + 1) >= 0:
        return None
    return content.count(b"\n", 0, offset) + 1


def locate(anchor, version: DiffRefs, diffs: list[Patch], repo):
    if not isinstance(anchor, dict) or set(anchor) - {"path", "quote", "side", "symbol"}:
        raise ValueError("expected an anchor with path, quote, optional side and symbol")
    path = anchor.get("path")
    quote = anchor.get("quote")
    symbol = anchor.get("symbol")
    side = anchor.get("side", "new")
    if not all(isinstance(s, str) and s.strip() for s in (path, quote)):
        raise ValueError("anchor path and quote must be nonempty strings")
    if side not in ("old", "new") or (symbol is not None and not isinstance(symbol, str)):
        raise ValueError("expected old or new side and an optional symbol name")
    lines = quote.replace("\r\n", "\n").removesuffix("\n").split("\n")
    named = [d for d in diffs if path == d[side + "_path"]]
    if len(named) != 1:
        return None
    target = named[0]
    if not target["patch"]:
        return None
    hits = quote_hits(target, lines, side)
    first = next(hits, None)
    if first is None or next(hits, None) is not None:
        return None
    start, position = first
    commit = version["base" if side == "old" else "head"]
    if unique_line(repo, commit, path, lines) != start:
        return None
    return dict(position, base=version["base"], head=version["head"])
