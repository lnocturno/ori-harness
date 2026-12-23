#!/usr/bin/env python3
"""Install the ORI skills, agent roles and tools for the current user."""

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import projects
from workflow.entry_points import HARNESS_ENTRY_POINTS, HARNESS_ROLES

ROOT = Path(__file__).resolve().parent


def personal_links(home, bindir):
    links = [
        (ROOT / "workflow/check.py", bindir / "ori-workflow"),
        (ROOT / "tools/ori-check", bindir / "ori-check"),
        (ROOT / "tools/ori-osak", bindir / "ori-osak"),
        (ROOT / "workflow/ori-delegate", bindir / "ori-delegate"),
        (ROOT / "workflow/ori-journal", bindir / "ori-journal"),
        (ROOT / "workflow/ori-audit", bindir / "ori-audit"),
        (ROOT / "workflow/ori-audit-fix", bindir / "ori-audit-fix"),
        (ROOT / "workflow/ori-audit-triage", bindir / "ori-audit-triage"),
        (ROOT / "workflow/mr_publish.py", bindir / "ori-publish"),
        (ROOT / "workflow/mr_monitor.py", bindir / "ori-mr-monitor"),
    ]
    for name in sorted(HARNESS_ENTRY_POINTS):
        skill = ROOT / "skills" / name
        links.append((skill, home / ".agents/skills" / name))
    return links


def project_links(home, project):
    if not project:
        return
    for name in project.prerequisites.skills:
        if name in HARNESS_ENTRY_POINTS:
            raise ValueError(f"reserved harness skill: {name}")
        directory = project.directory or ROOT / "projects" / project.name
        source = directory / "skills" / name
        if source.resolve() != source or not (source / "SKILL.md").is_file():
            raise ValueError(f"expected project skill at {source}")
        yield source, home / ".agents/skills" / name


def personal_roles(codex_home):
    for name in HARNESS_ROLES:
        source = ROOT / "agents" / f"{name}.toml"
        yield source, codex_home / "agents" / source.name


def role_copy(body):
    # Only an intact managed copy may be refreshed.
    digest = hashlib.sha256(body).hexdigest()
    return f"# Installed by ori-harness (sha256 {digest})\n".encode() + body


def pending_roles(codex_home):
    updates = {}
    for source, target in personal_roles(codex_home):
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


def source_available(source):
    if source.parent == ROOT / "skills":
        return (source / "SKILL.md").is_file()
    return source.exists()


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


def install_personal(home, codex_home, bindir):
    roles = pending_roles(codex_home)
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


def codex_directory():
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def revisions():
    """Identify the checkout serving the links and both pinned dependencies."""
    values = {}
    for key, ref in (("harness", "HEAD"), ("osa_k", "HEAD:vendor/osa-k"),
                     ("review_prompts", "HEAD:vendor/review-prompts")):
        cmd = ["git", "--no-lazy-fetch", "-C", ROOT, "rev-parse", "--verify", ref]
        result = subprocess.run(cmd, text=True, capture_output=True)
        values[key] = result.stdout.strip() if not result.returncode else None
    return values


LINK_CAPABILITIES = {
    "ori-series-finish": "check", "ori-series-osak": "check",
    "ori-check": "check", "ori-osak": "check",
    "ori-dev": "dev",
    "ori-series": "series",
    "ori-publish": "publish",
    "ori-mr-review": "review", "ori-mr-monitor": "review",
}


def local_requirements(root, project, bindir):
    """Diagnose each local dependency once, where its owner is known."""
    common, details = [], []
    issues = {name: [] for name in project.capabilities}
    review = "review" in issues
    review_notes = issues.get("review", [])
    if projects.binding(root) is None:
        command = shlex.join(["ori-workflow", "bind", str(project.directory or project.name),
                              str(root)])
        common.append(f"missing harness.project. Run {command}")
    for capability in projects.GUIDED_CAPABILITIES:
        if capability in issues:
            try:
                project.guide(capability)
            except ValueError as exc:
                issues[capability].append(str(exc))

    def check_path(name, expected, notes):
        command = shutil.which(name)
        if not command or Path(command).resolve() != expected.resolve():
            notes.append(f"{name} resolves to {command or 'nothing'}; put {bindir} first on PATH")

    links = personal_links(Path.home(), bindir)
    links.extend(project_links(Path.home(), project))
    for source, target in links:
        capability = LINK_CAPABILITIES.get(target.name)
        if capability and capability not in issues:
            continue
        notes = issues.get(capability, common)
        if not target.is_symlink() or target.resolve() != source or not source_available(source):
            notes.append(f"{target}: run setup from {ROOT}")
        elif target.parent == bindir:
            check_path(target.name, source, notes)

    for source, target in personal_roles(codex_directory()) if review else ():
        if not source.is_file():
            review_notes.append(f"missing installation source: {source}")
        elif (
            target.is_symlink()
            or not target.is_file()
            or target.read_bytes() != role_copy(source.read_bytes())
        ):
            review_notes.append(f"{target}: run setup from {ROOT} to install the current role file")

    dependencies = ("git", "python3", *project.prerequisites.tools)
    for name in dict.fromkeys(dependencies):
        if not shutil.which(name):
            common.append(f"{name}: missing from PATH")
    if (
        shutil.which("python3")
        and subprocess.run(
            ["python3", "-I", "-B", "-c", "import sys; sys.exit(sys.version_info < (3, 11))"]
        ).returncode
    ):
        common.append("python3 on PATH must be version 3.11 or later")
    if shutil.which("git") and subprocess.run(
        ["git", "--no-lazy-fetch", "-C", str(root), "rev-parse", "--git-dir"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode:
        common.append("git must support --no-lazy-fetch (Git 2.45+ or an equivalent backport)")

    project.prerequisites.check(root, common)
    if project.lint:
        project.lint.check(root, issues["lint"], details)
    if (review and project.kernel_review
            and not (ROOT / "vendor/review-prompts/kernel/review-core.md").is_file()):
        review_notes.append(
            "kernel references missing; run git submodule update --init vendor/review-prompts"
        )
    return common, issues, details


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
    for name, result in report["readiness"].items():
        print(f"{name}: {result['status']}")
    for problem in report["errors"]:
        print(f"  {problem}")
    return int(report["status"] != "PASS")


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
            install_links([(src, dst) for src, dst in links if dst.name == "ori-delegate"])
            print(f"Installed the ori-delegate skill and command. Add {bindir} to PATH.")
            return
        if args.command == "check-setup":
            sys.path[:0] = [str(ROOT / "workflow"), str(ROOT), str(ROOT / "tools")]
            from readiness import diagnose

            return print_setup(diagnose(root, project, bindir))
        links = list(project_links(home, project))
        install_personal(home, codex_directory(), bindir)
        install_links(links)
        if project is not None:
            projects.bind(root, project, args)
            print(f"Bound {root} to {project.name}.")
        print(f"User workflow installed. Add {bindir} to PATH.")

    except (ValueError, OSError, subprocess.CalledProcessError) as err:
        parser.exit(1, f"{err}\n")


if __name__ == "__main__":
    sys.exit(main())
