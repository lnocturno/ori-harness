"""Identify the single fetch and push destination for branch publication."""

import re
from urllib.parse import urlsplit

from ori.common.git import CheckError, git


def github_project(url):
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
        r"([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)/?", url,
    )
    if not match or match[1].removesuffix(".git").split("/")[1] in ("", ".", ".."):
        raise ValueError("expected an HTTPS or SSH github.com origin")
    return match[1].removesuffix(".git").lower()


def project_from_origin(url):
    if "://" not in url:
        match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):(.+)", url)
        if not match:
            raise ValueError("expected an HTTPS or SSH GitLab origin")
        url = f"ssh://{match[1]}/{match[2]}"
    parsed = urlsplit(url)
    project = parsed.path.strip("/").removesuffix(".git")
    if parsed.scheme not in ("https", "ssh") or not parsed.hostname or "/" not in project:
        raise ValueError("expected an HTTPS or SSH GitLab project origin")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    if parsed.scheme == "https" and parsed.port:
        host += f":{parsed.port}"
    return host, project


def origin_url(repo, *, push=False):
    flags = ["--push"] if push else []
    urls = git(repo, "remote", "get-url", *flags, "--all", "origin").stdout.splitlines()
    if len(urls) != 1:
        raise CheckError("expected a single origin fetch URL and push URL")
    return urls[0]


def publication_origin(repo, matches):
    fetch = origin_url(repo)
    if not matches(fetch) or not matches(origin_url(repo, push=True)):
        raise CheckError("origin fetch and push URLs must point to the inspected project")
    return fetch
