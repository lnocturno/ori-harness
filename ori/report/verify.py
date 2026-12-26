"""Verify local worker evidence for the requested commit and scope."""

import subprocess
from pathlib import Path

import projects
from ori.check.common import read_object
from ori.check.history import lookup, report_directory, same_run_settings
from ori.common.git import CheckBlocked, CheckError, git
from ori.snapshot.worktree import resolve_commit


def check_report(
    repository: Path,
    folder: Path | None,
    head: str,
    branch: str | None,
    required: str = "check",
    profile: str | None = None,
    targets: list[str] | None = None,
    *, for_publication: bool = False, base: str | None = None, only=None,
) -> dict:
    head = resolve_commit(repository, head)
    if (
        branch
        and git(repository, "show-ref", "--verify", "--hash", f"refs/heads/{branch}").stdout.strip()
        != head
    ):
        raise CheckError("local branch moved from the expected checked commit")
    project = projects.select(repository, capability="check", revision=head)
    requested_hosts = set(targets or ())

    def matches(_, manifest):
        return ((not requested_hosts or
                 {h["target"] for h in manifest["configured_hosts"]} == requested_hosts)
                and (required == "osak" or base is None or manifest.get("base") == base))

    try:
        if required == "osak":
            if for_publication:
                raise CheckError("OSA-K reports cannot authorize publication")
            project = project.for_osak()
        elif only:
            raise CheckError("--only requires --require osak")
        filters = dict(project=project, profile=profile, base=base, only=only, compatible=matches)
        history = report_directory(project, head)
        if for_publication and (folder is None or not base):
            raise CheckError("publication requires an ori check report and series base")
        if folder is not None:
            pinned = read_object(folder / "input.json")
            if required == "check" and base and pinned.get("base") != base:
                raise CheckError("checked series base differs from publication base")
            host_filter = filters["compatible"]
            filters["compatible"] = lambda path, manifest: (
                (not host_filter or host_filter(path, manifest))
                and same_run_settings(pinned, manifest)
            )
            result = lookup(repository, history, head, required, additional_parent=folder.parent,
                            **filters)
            # Verify a different explicitly supplied report too. In the common
            # case the latest receipt already covered every pinned artifact.
            if (result and result["status"] == "PASS"
                    and result["report"] != str(folder.resolve())):
                result = lookup(repository, history, head, required, folder=folder, **filters)
        else:
            result = lookup(repository, history, head, required, folder=folder, **filters)
    except OSError as err:
        raise CheckBlocked(f"cannot read validation report: {err}") from err
    except (ValueError, TypeError, KeyError, SyntaxError, subprocess.CalledProcessError) as err:
        raise CheckError(f"cannot verify validation report: {err}") from err
    if result is None:
        raise CheckError(f"no matching {required} report for {head}")
    return result
