"""Export the selected Git history and its gitlinks once for all rsync targets."""

import json
import os
import subprocess as sp
from pathlib import Path

from .common import dump, git


def object_store(repo):
    return Path(os.fsdecode(git(repo, "rev-parse", "--absolute-git-dir")).rstrip("\n"))


def store_command(directory):
    # A deinitialized module can retain a core.worktree pointing at a missing directory.
    return ["git", "--no-lazy-fetch", "-C", directory, "--git-dir=.", "--work-tree=."]


def module_stores(directory, path, name):
    cmd = store_command(directory)
    common = sp.check_output([*cmd, "rev-parse", "--path-format=absolute", "--git-common-dir"])
    yield directory / "modules" / name
    yield Path(os.fsdecode(common).rstrip("\n")) / "modules" / name
    worktrees = sp.check_output([*cmd, "worktree", "list", "--porcelain", "-z"])
    for item in worktrees.split(b"\0"):
        if item.startswith(b"worktree "):
            child = Path(os.fsdecode(item[9:])) / path
            if (child / ".git").exists():
                yield object_store(child)


def module_names(directory, commit, *, worktree_file=None):
    source = (["--file", str(worktree_file)] if worktree_file is not None
              else ["--blob", commit + ":.gitmodules"])
    config = sp.check_output(
        [
            *store_command(directory),
            "config",
            "-z",
            *source,
            "--get-regexp",
            r"^submodule\..*\.path$",
        ]
    )
    names = {}
    for row in config.rstrip(b"\0").split(b"\0"):
        key, path = os.fsdecode(row).split("\n", 1)
        names[path] = key.removeprefix("submodule.").removesuffix(".path")
    return names


def gitlink_store(directory, path, name, revision):
    for candidate in module_stores(directory, path, name):
        if candidate.is_dir() and not sp.run(
            [*store_command(candidate), "cat-file", "-e", revision + "^{commit}"],
            stderr=sp.DEVNULL,
        ).returncode:
            return candidate
    raise ValueError(f"submodule {path}: commit {revision} is unavailable locally")


def submodules(directory, commit):
    cmd = store_command(directory)
    entries = sp.check_output([*cmd, "ls-tree", "-rz", commit]).split(b"\0")
    links = [row.split(b"\t", 1) for row in entries if row.startswith(b"160000 ")]
    if not links:
        return
    names = module_names(directory, commit)
    for meta, raw_path in links:
        path = os.fsdecode(raw_path)
        revision = meta.split()[2].decode()
        if path not in names:
            raise ValueError(f"missing .gitmodules entry for {path}")
        yield path, gitlink_store(directory, path, names[path], revision), revision


def write_packs(source, dest):
    dest.mkdir()
    manifest = []

    def export(directory, commit, relative):
        cmd = store_command(directory)
        tags = [
            row.split(b" ", 1)
            for row in sp.check_output(
                [
                    *cmd,
                    "for-each-ref",
                    "--merged=" + commit,
                    "--format=%(objectname) %(refname)",
                    "refs/tags",
                ]
            ).splitlines()
        ]
        index = len(manifest)
        shallow_path = sp.check_output(
            [*cmd, "rev-parse", "--path-format=absolute", "--git-path", "shallow"]
        )
        shallow_file = Path(os.fsdecode(shallow_path).rstrip("\n"))
        boundaries = []
        if shallow_file.exists():
            roots = sp.check_output([*cmd, "rev-list", "--max-parents=0", commit]).splitlines()
            boundaries = sorted(set(shallow_file.read_bytes().splitlines()).intersection(roots))
        with (dest / f"{index}.pack").open("wb") as pack:
            revisions = b"\n".join([commit.encode(), *(oid for oid, _ in tags)]) + b"\n"
            sp.run(
                [*cmd, "pack-objects", "--revs", "--stdout"],
                input=revisions,
                stdout=pack,
                check=True,
            )
        manifest.append(
            dict(
                path=str(relative),
                commit=commit,
                shallow=[oid.decode() for oid in boundaries],
                format=sp.check_output([*cmd, "rev-parse", "--show-object-format"])
                .decode()
                .strip(),
                tags={os.fsdecode(ref): oid.decode() for oid, ref in tags},
            )
        )
        for path, child, revision in submodules(directory, commit):
            export(child, revision, relative / path)

    export(object_store(source.repo), source.commit, Path("."))
    dump(dest / "manifest.json", manifest)


def unpack(run, *, saved_packs=None):
    packs = saved_packs or run / "packs"
    root = run.resolve() / "src"
    for index, item in enumerate(json.loads((packs / "manifest.json").read_bytes())):
        repo = root / item["path"]
        if (repo.resolve() != repo or not repo.is_relative_to(root)
                or ".git" in repo.relative_to(root).parts or (index == 0) != (repo == root)):
            raise ValueError(f"invalid packed checkout path: {item['path']}")
        sp.run(
            ["git", "init", "-q", "--template=", "--object-format=" + item["format"], repo],
            check=True,
        )
        if item.get("shallow"):
            (repo / ".git/shallow").write_text("".join(oid + "\n" for oid in item["shallow"]))
        with (packs / f"{index}.pack").open("rb") as pack:
            sp.run(["git", "-C", repo, "index-pack", "--strict", "--stdin"], stdin=pack,
                   stdout=sp.DEVNULL, check=True)
        if item["tags"]:
            refs = "".join(f"create {ref} {oid}\n" for ref, oid in item["tags"].items())
            sp.run(
                ["git", "-C", repo, "update-ref", "--stdin"], input=os.fsencode(refs), check=True
            )
        git(repo, "config", "submodule.active", ".")
        git(repo, "config", "core.autocrlf", "false")
        git(repo, "-c", "core.hooksPath=/dev/null", "checkout", "-q", "--detach", item["commit"])
        if saved_packs is None:
            (packs / f"{index}.pack").unlink()
    if saved_packs is None:
        if (packs / "drivers").is_dir():
            workspace = run / "drivers"
            workspace.mkdir()
            (packs / "drivers").rename(workspace / "packs")
            unpack(workspace)
        (packs / "manifest.json").unlink()
        packs.rmdir()
