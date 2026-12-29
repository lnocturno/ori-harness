#!/usr/bin/env python3
"""Install the ORI skills, agent roles and tools for the current user."""

import argparse
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import projects
from ori.agents import codex
from ori.project.installation import (
    ROOT,
    personal_links,
    project_links,
    role_copy,
    source_available,
)


def pending_roles():
    updates = {}
    for source, target in codex.personal_roles(ROOT):
        if not source.is_file():
            raise ValueError(f"missing installation source: {source}")
        expected = role_copy(source.read_bytes())
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"existing personal configuration at {target}")
        if target.is_file():
            current = target.read_bytes()
            if current == expected:
                continue
            if current != role_copy(current.partition(b"\n")[2]):
                raise ValueError(f"existing personal configuration at {target}")
        updates[target] = expected
    return updates


def install_links(links):
    for source, target in links:
        if not source_available(source):
            raise ValueError(f"missing installation source: {source}")
        if target.is_symlink() and target.resolve() == source:
            continue
        if target.exists() or target.is_symlink():
            raise ValueError(f"existing personal configuration at {target}")
    for source, target in links:
        if not target.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source, target_is_directory=source.is_dir())


def install_personal(home, bindir):
    roles = pending_roles()
    install_links(personal_links(home, bindir))

    for target, contents in roles.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / target.name
            staged.write_bytes(contents)
            staged.replace(target)


def worktree_root(path):
    result = subprocess.run(
        ["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True
    )
    if result.returncode:
        raise ValueError(f"expected a Git worktree at {path}")
    return Path(result.stdout.rstrip("\n"))


def print_setup(report):
    name = report["project"]
    print(f"Worktree: {report['repository']}")
    print(f"Project: {name} (base {report['base_branch']}, forge {report['forge']})")
    if "project_dir" in report:
        print("Project directory:", report["project_dir"])
    print("Capabilities:", ", ".join(report["capabilities"]))
    print("Branch prefix:", report["branch_prefix"] or "unset (use --branch-prefix when binding)")
    for detail in report["details"]:
        print(detail)
    for name, state in report["readiness"].items():
        print(f"{name}: {state}")
    for issue in report["issues"]:
        print(f"  {issue['detail']}")
    return int(report["status"] != "READY")


def main():
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["setup", "setup-delegate", "check-setup"],
        help="install the local workflow, install delegation alone or check prerequisites",
    )
    parser.add_argument("--bin-dir", type=Path, default=home / ".local/bin")
    parser.add_argument("--project", type=projects.project_argument,
                        help="bundled name or path to a project directory")
    parser.add_argument("--repo", type=Path, help="clone or linked worktree (default: current)")
    projects.add_binding_options(parser)
    args = parser.parse_args()
    bindir = args.bin_dir.expanduser().absolute()
    target, requested = args.repo, args.project
    if args.command == "setup-delegate" and (target or requested):
        parser.error("setup-delegate does not use --repo or --project")
    try:
        project = None
        if target or requested or args.command == "check-setup":
            root = worktree_root(target or Path.cwd())
            project = projects.select(root, requested)
        try:
            projects.validate_options(args, project)
        except ValueError as exc:
            parser.error(str(exc))
        if args.command == "setup-delegate":
            links = personal_links(home, bindir)
            install_links([(src, dst) for src, dst in links if dst.name in {"ori", "ori-delegate"}])
            print(f"Installed the ori-delegate skill and ori command. Add {bindir} to PATH.")
            return
        if args.command == "check-setup":
            from ori.project.readiness import diagnose
            from ori.project.workstation import Workstation

            return print_setup(diagnose(root, project, Workstation(bindir)))
        if project is not None:
            from ori.project import registry

            primary = registry.main_checkout(root)
            ref = registry.binding_ref(project.name, primary, project.base_branch)
            revision = registry.branch_revision(primary, ref)
            registry.verify_owner(project.name, primary, revision,
                                  binding_default=project.base_branch)
        links = list(project_links(home, project))
        install_personal(home, bindir)
        install_links(links)
        if project is not None:
            projects.bind(root, project, args)
            print(f"Bound {root} to {project.name}.")
        if importlib.util.find_spec("rich") is None:
            print("For terminal tables install Rich from requirements.txt for python3.",
                  file=sys.stderr)
        print(f"User workflow installed. Add {bindir} to PATH.")

    except (ValueError, OSError, subprocess.CalledProcessError) as err:
        parser.exit(1, f"{err}\n")


if __name__ == "__main__":
    sys.exit(main())
