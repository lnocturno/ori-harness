"""Compare a committed SCST nightly list with final releases published by kernel.org."""

import argparse
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.request import urlopen

FEED = "https://www.kernel.org/releases.json"
ARCHIVE = "https://cdn.kernel.org/pub/linux/kernel/v{}.x/"
CONFIG = "nightly/conf/nightly.conf"
VERSION = r"[0-9]+\.[0-9]+(?:\.[0-9]+)?"


def configured(text):
    # SCST reads one logical line. Never evaluate shell assignments from a candidate tree.
    text = text.replace("\\\n", "")
    values = re.findall(r'^ABT_KERNELS="([^"$`\\\n]*)"[ \t]*$', text, re.MULTILINE)
    if len(values) != 1 or len(re.findall(r"^ABT_KERNELS\+?=", text, re.MULTILINE)) != 1:
        raise ValueError(f"{CONFIG}: expected one literal ABT_KERNELS assignment")
    current = {}
    for entry in values[0].split():
        fields = entry.split("^")
        if len(fields) == 3 and all(fields):
            continue  # Distribution version and release need RPM repository evidence.
        match = re.fullmatch(rf"({VERSION})(?:-[4fup])*", entry)
        if not match:
            raise ValueError(f"unrecognized ABT_KERNELS entry {entry!r}")
        version = match[1]
        name = series(version)
        if name in current:
            raise ValueError(f"ambiguous upstream series {name}")
        current[name] = version
    if not current:
        raise ValueError("no upstream kernels in ABT_KERNELS")
    return current


def series(version):
    return ".".join(version.split(".")[:2])


def numeric(version):
    major, minor, *patch = map(int, version.split("."))
    return major, minor, patch[0] if patch else 0


def fetch(url):
    with urlopen(url, timeout=30) as response:
        return response.read().decode("utf-8")


class Index(HTMLParser):
    def __init__(self):
        super().__init__()
        self.versions = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if match := re.fullmatch(rf"linux-({VERSION})\.tar\.xz", href):
                self.versions.add(match[1])


def archive(major):
    url = ARCHIVE.format(major)
    parser = Index()
    parser.feed(fetch(url))
    parser.close()
    if not parser.versions or any(numeric(v)[0] != major for v in parser.versions):
        raise ValueError(f"invalid Linux {major}.x archive at {url}")
    return parser.versions


def latest(versions):
    result = {}
    for version in versions:
        name = series(version)
        if name not in result or numeric(version) > numeric(result[name]):
            result[name] = version
    return result


def candidates(current):
    releases = json.loads(fetch(FEED))["releases"]
    feed = latest(row["version"] for row in releases
                  if re.fullmatch(VERSION, row["version"]) and row.get("moniker") != "linux-next")
    if not feed:
        raise ValueError(f"no final releases at {FEED}")
    majors = {numeric(name)[0] for name in current.keys() | feed.keys()}
    with ThreadPoolExecutor(max_workers=4) as pool:
        indexed = latest(v for versions in pool.map(archive, sorted(majors)) for v in versions)

    updates, additions = [], []
    # Archives can supply the last update of a retired series. Only the feed proposes new lines.
    for name in sorted(current.keys() | feed.keys(), key=numeric, reverse=True):
        old = current.get(name)
        published = [source[name] for source in (feed, indexed) if name in source]
        if not published:
            raise ValueError(f"no published version for configured series {name}")
        new = max(published, key=numeric)
        if old and numeric(new) < numeric(old):
            raise ValueError(f"published {new} precedes configured {old}")
        if old and numeric(new) == numeric(old):
            continue
        row = dict(version=new, feed_version=feed.get(name), archive_version=indexed.get(name),
                   archive=ARCHIVE.format(numeric(name)[0]))
        if old:
            updates.append(dict(row, previous=old))
        else:
            additions.append(row)
    return dict(feed=FEED, checked_at=datetime.now(timezone.utc).isoformat(),
                checked_series=len(current), updates=updates, new_series_for_review=additions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", help="full SCST commit SHA")
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.commit):
        parser.error("supply the pinned SCST commit SHA")
    try:
        config = subprocess.check_output(
            ["git", "--no-lazy-fetch", "--no-replace-objects", "cat-file", "blob",
             f"{args.commit}:{CONFIG}"], text=True,
        )
        result = candidates(configured(config))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"cannot determine upstream candidates: {error}")
    print(json.dumps(dict(commit=args.commit, **result), indent=2))


if __name__ == "__main__":
    main()
