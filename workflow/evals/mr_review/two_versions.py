#!/usr/bin/env python3
"""Create or amend a local MR for exercising two consecutive review versions."""

import argparse
import json
import shutil
from pathlib import Path

from setup import git, version_detail

MR = "projects/7/merge_requests/1"
SOURCE = """struct replica {
    int online;
    int lag;
    int reads_completed;
};

int read_local(struct replica *r)
{
    return r->online && !r->lag;
}

int read_remote(struct replica *r)
{
    return r->online && !r->lag;
}

void finish_read(struct replica *r, int sectors)
{
    r->reads_completed++;
}
"""


def publish_version(root, api, number):
    repo = root / "app"
    base = git(repo, "rev-parse", "develop")
    head = git(repo, "rev-parse", "topic")
    api["projects/7/repository/branches/develop"] = dict(name="develop", commit=dict(id=base))
    api[MR]["sha"] = head
    api[MR]["diff_refs"] = {"base_sha": base, "start_sha": base, "head_sha": head}
    api[MR + "/versions"].insert(
        0, dict(id=number, base_commit_sha=base, start_commit_sha=base, head_commit_sha=head)
    )
    api[f"{MR}/versions/{number}"] = version_detail(repo, api[MR + "/versions"][0])
    (root / "api.json").write_text(json.dumps(api))


def create(root):
    root.mkdir(exist_ok=False)
    repo = root / "app"
    git(root, "init", "-q", "--template=", "-b", "develop", repo)
    git(repo, "config", "--local", "harness.project", "app")
    git(repo, "config", "--local", "harness.projectDir",
        str(Path(__file__).resolve().parents[2] / "fixtures/app"))
    git(repo, "remote", "add", "origin", "https://gitlab.invalid/review/app.git")
    source = repo / "replica.c"
    source.write_text(SOURCE)
    (repo / "README.md").write_text(
        "Serve reads only from online, up-to-date copies. Count one completion per request.\n"
    )
    (repo / "app/lib").mkdir(parents=True)
    (repo / "app/Makefile").touch()
    git(repo, "add", ".")
    link = git(repo, "commit-tree", git(repo, "write-tree"), "-m", "Fixture dependency")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{link},app/lib")
    git(repo, "commit", "-qm", "Read from current copies")
    git(repo, "switch", "-qc", "topic")
    source.write_text(SOURCE.replace(" && !r->lag", ""))
    git(repo, "commit", "-qam", "Consolidate replica eligibility")
    # Keep the old object available after the amend.
    git(repo, "update-ref", "refs/fixture/first-review", "HEAD")
    (root / "bin").mkdir()
    stub = root / "bin/glab"
    shutil.copyfile(Path(__file__).with_name("glab"), stub)
    stub.chmod(0o755)
    api = {
        "projects/review%2Fapp": {"id": 7},
        "user": {"id": 1},
        "projects/7/merge_requests": [{"iid": 1, "draft": False}],
        MR: dict(
            iid=1,
            title="Consolidate replica eligibility",
            description="Simplify read selection without changing replica eligibility.",
            web_url="https://gitlab.invalid/review/app/-/merge_requests/1",
            author={"id": 2},
            state="opened",
            draft=False,
            source_project_id=7,
            target_project_id=7,
            source_branch="topic",
            target_branch="develop",
        ),
        MR + "/versions": [],
        MR + "/discussions": [
            {
                "id": "deferred",
                "notes": [
                    {
                        "id": 1,
                        "author": {"id": 2},
                        "resolvable": True,
                        "resolved": True,
                        "body": "Counter wraparound is deferred to a separate MR.",
                    }
                ],
            }
        ],
    }
    publish_version(root, api, 1)
    (root / "allow-fixture-writes").touch()


def amend(root, *, rebase=False):
    api = json.loads((root / "api.json").read_text())
    if api[MR + "/versions"][0]["id"] != 1 or not (root / "allow-fixture-writes").exists():
        raise ValueError("expected version 1 of the writable two-version fixture")
    repo = root / "app"
    if rebase:
        git(repo, "switch", "-q", "develop")
        (repo / "target-only.txt").write_text("Independent change on develop.\n")
        git(repo, "add", "target-only.txt")
        git(repo, "commit", "-qm", "Advance the target branch")
        git(repo, "rebase", "-q", "develop", "topic")
    local_fixed = (repo / "replica.c").read_text()
    local_fixed = local_fixed.replace("return r->online;", "return r->online && !r->lag;", 1)
    (repo / "replica.c").write_text(
        local_fixed.replace("reads_completed++", "reads_completed += sectors")
    )
    git(repo, "commit", "--amend", "-qa", "--no-edit")
    publish_version(root, api, 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["create", "amend", "rebase-amend"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.step == "create":
        create(args.root.resolve())
    else:
        amend(args.root.resolve(), rebase=args.step == "rebase-amend")
