"""Git operations shared by the offline review fixture."""

import subprocess


def git(repo, *args):
    return subprocess.check_output(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            *args,
        ],
        text=True,
    ).strip()


def version_detail(repo, version):
    """Expose the fixture's committed hunks through GitLab's version endpoint."""
    command = [
        "git", "-C", repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
        version["base_commit_sha"], version["head_commit_sha"],
    ]
    paths = subprocess.check_output([*command, "--name-only", "-z", "--"]).split(b"\0")
    diffs = []
    for path in filter(None, paths):
        patch = subprocess.check_output([*command, "--", path])
        first = patch.find(b"\n@@ ")
        diffs.append({
            "old_path": path.decode(),
            "new_path": path.decode(),
            "diff": patch[first + 1:].decode() if first >= 0 else "",
        })
    return {**version, "diffs": diffs, "real_size": str(len(diffs))}
