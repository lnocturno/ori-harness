"""Read a harness project description and verify a local checkout."""

import argparse
import os
import subprocess
import tomllib
from dataclasses import dataclass, replace
from functools import cached_property
from importlib.resources import files
from pathlib import Path

from integrations.osa_k.cli import DEFAULT_CONFIG

from . import manifest
from .adapter import Adapter
from .manifest import Prerequisites
from .patch_lint import LintPlan

BUNDLED = ("ori-harness", "osa-k", "scst")
GUIDED_CAPABILITIES = ("dev", "series", "publish", "review")


@dataclass(frozen=True)
class Project:
    name: str
    base_branch: str
    forge: str
    capabilities: tuple[str, ...]
    required_files: tuple[str, ...]
    required_submodules: tuple[str, ...]
    audit_files: tuple[str, ...]
    directory: Path | None = None
    lint: LintPlan | None = None
    prerequisites: Prerequisites = Prerequisites()
    kernel_review: bool = True
    report_language: str = "en"
    review_language: str | None = None
    github_repository: str | None = None
    allowed_attributions: tuple[str, ...] | None = None
    check: dict | None = None
    private_paths: tuple[str, ...] = ()
    osak_only: bool = False
    adapter: Adapter = Adapter()

    @classmethod
    def load(cls, path: Path, *, directory=None):
        if isinstance(path, Path) and path.is_symlink():
            raise ValueError(f"{path}: expected a regular project manifest")
        raw = path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
        sections = {"project", "repository", "audit", "lint", "setup", "review", "check"}
        if unknown := data.keys() - sections:
            raise ValueError(f"{path}: unsupported project sections: {sorted(unknown)}")
        project = data.get("project")
        repository = data.get("repository")
        if not isinstance(project, dict) or not isinstance(repository, dict):
            raise ValueError(f"{path}: expected [project] and [repository]")
        keys = {"name", "base_branch", "forge", "github_repository", "capabilities", "extensions",
                "report_language"}
        if unknown := project.keys() - keys:
            raise ValueError(f"{path}: unsupported project settings: {sorted(unknown)}")
        for key in ("name", "base_branch", "forge"):
            if not isinstance(project.get(key), str) or not project[key].strip():
                raise ValueError(f"{path}: expected a nonempty project.{key}")
        capabilities = project.get("capabilities", [])
        if not isinstance(capabilities, list) or not all(
            isinstance(item, str) and item.strip() for item in capabilities
        ):
            raise ValueError(f"{path}: expected a list of project capabilities")

        def paths(section, key, default=None):
            entries = section.get(key, default) if isinstance(section, dict) else None
            if not isinstance(entries, list) or not all(
                isinstance(p, str) and p and not Path(p).is_absolute() and ".." not in Path(p).parts
                for p in entries
            ):
                raise ValueError(f"{path}: expected repository-relative paths in {key}")
            return tuple(entries)

        review = data.get("review", {})
        if "review" in data and "review" not in capabilities:
            raise ValueError(f"{path}: [review] requires the review capability")
        if (not isinstance(review, dict)
                or review.keys() - {"kernel", "language", "allowed_attributions"}
                or not isinstance(review.get("kernel", True), bool)):
            raise ValueError(f"{path}: invalid [review] settings")

        allowed = review.get("allowed_attributions")
        if allowed is not None:
            choices = ("introduced", "worsened", "preexisting", "unrelated")
            if (not isinstance(allowed, list) or not allowed
                    or any(name not in choices for name in allowed)
                    or len(set(allowed)) != len(allowed)):
                raise ValueError(f"{path}: invalid review.allowed_attributions")

        prerequisites = Prerequisites.parse(data.get("setup", {}))
        adapter = Adapter.read(path, raw, project.get("extensions", []))
        lint = None
        if "lint" in data and "lint" not in capabilities:
            raise ValueError(f"{path}: [lint] requires the lint capability")
        if "lint" in capabilities:
            lint = LintPlan.parse(data.get("lint", {}))

        required = paths(repository, "required_files")
        audit_files = paths(data["audit"], "required_files") if "audit" in data else required
        if ("check" in data) != ("check" in capabilities):
            raise ValueError(f"{path}: [check] and check capability must be declared together")
        result = cls(
            project["name"], project["base_branch"], project["forge"], tuple(capabilities),
            required, paths(repository, "required_submodules"), audit_files, directory, lint,
            prerequisites, adapter=adapter, kernel_review=review.get("kernel", True),
            report_language=project.get("report_language", cls.report_language),
            review_language=review.get("language"),
            github_repository=project.get("github_repository"),
            allowed_attributions=tuple(allowed) if allowed else None,
            check=manifest.check_settings(data["check"]) if "check" in data else None,
            private_paths=paths(repository, "private_paths", []),
        )
        manifest.validate(result)
        return result

    @property
    def required_check(self):
        return "check" if "publish" in self.capabilities else None

    @property
    def config_dir(self):
        settings = self.check or {}
        if "checkpatch" in settings:
            return settings["checkpatch"][self.name]
        return settings.get("config_dir", DEFAULT_CONFIG)

    @cached_property
    def check_adapter(self):
        adapter = self.adapter.module("checks")
        if adapter is not None:
            from ori.check.project import ProjectChecks

            for field in ("CHECKS", "OSAK"):
                if field == "OSAK" and not hasattr(adapter, field):
                    continue
                if not isinstance(getattr(adapter, field, None), ProjectChecks):
                    raise ValueError(f"{self.name}: checks.{field} must be a ProjectChecks object")
        return adapter

    @property
    def supports_osak(self):
        return hasattr(self.check_adapter, "OSAK")

    def for_osak(self):
        """Keep repository identity and use only its OSA-K contract."""
        if not self.supports_osak:
            raise ValueError(f"{self.name} does not support ori osak")
        return replace(self, osak_only=True,
                       check={"analyzers": True, "config_dir": self.config_dir})

    @cached_property
    def checks(self):
        from ori.check.project import ProjectChecks
        from ori.osak.plan import OsaKPlan

        if not self.check:
            raise ValueError(f"{self.name} does not support check")
        if self.osak_only:
            return replace(self.check_adapter.OSAK, planner=OsaKPlan)
        policy = self.check_adapter.CHECKS if self.check_adapter else ProjectChecks()
        return policy.configured(self.name, self.check, self.lint)

    @property
    def lint_adapter(self):
        return self.adapter.module("lint")

    def guide(self, capability):
        directory = self.directory or Path(__file__).resolve().parent / self.name
        path = directory / f"{capability}.md"
        if not path.is_file():
            raise ValueError(f"missing project guide: {path}")
        if capability == "review" and (path.is_symlink() or not path.read_text().strip()):
            raise ValueError(f"expected a nonempty regular review guide: {path}")
        return str(path)

    @cached_property
    def chat_language(self):
        """Apply the workstation preference only when reporting to the user."""
        from ori.project.registry import settings

        _, data = settings()
        return data.get("report_language", self.report_language)

    def review_context(self):
        """Read the local review policy before claiming work."""
        result = dict(guide=self.guide("review"), kernel_review=self.kernel_review,
                      review_language=self.review_language,
                      report_language=self.chat_language,
                      forge=self.forge, allowed_attributions=self.allowed_attributions)
        coordinator = Path(result["guide"]).with_name("review-coordinator.md")
        if coordinator.is_file():
            result["coordinator_guide"] = str(coordinator)
        if self.github_repository:
            result["github_repository"] = self.github_repository
        return result

    def validate_revision(self, root, revision):
        """Check committed inputs without relying on the caller's index or sparse checkout."""
        paths = (*self.required_files, *self.required_submodules)
        if not paths:
            return
        rows = subprocess.check_output([
            "git", "-C", root, "--literal-pathspecs", "ls-tree", "--full-tree", "-z",
            "--format=%(objectmode) %(path)", revision, "--", *paths,
        ])
        modes = {}
        for row in rows.split(b"\0"):
            if row:
                mode, path = row.split(b" ", 1)
                modes[os.fsdecode(path)] = mode
        for path in self.required_files:
            if modes.get(path) not in (b"100644", b"100755"):
                raise ValueError(f"expected {self.name} file {path} at {revision}")
        for path in self.required_submodules:
            if modes.get(path) != b"160000":
                raise ValueError(f"expected {self.name} gitlink {path} at {revision}")

    def validate(self, root: Path):
        for path in self.required_files:
            if not (root / path).is_file():
                raise ValueError(f"expected {self.name} file {path} at {root}")
        for path in self.required_submodules:
            # Check the exact index entry, even when the submodule is uninitialized.
            entry = subprocess.check_output([
                "git", "-C", root, "--literal-pathspecs", "ls-files", "-z",
                "--format=%(objectmode) %(stage) %(path)", "--", path,
            ])
            if entry != b"160000 0 " + os.fsencode(path) + b"\0":
                raise ValueError(f"expected {self.name} gitlink {path} at {root}")


def local_setting(root, key):
    result = subprocess.run(
        ["git", "-C", root, "config", "--local", "--null", "--get-all", key],
        stdout=subprocess.PIPE,
        text=True,
    )
    if result.returncode == 1:
        return None
    result.check_returncode()
    values = result.stdout.removesuffix("\0").split("\0")
    if len(values) != 1 or not values[0]:
        raise ValueError(f"{root}: expected one nonempty local {key}")
    return values[0]


def binding(root):
    return local_setting(root, "harness.project")


def valid_prefix(prefix):
    if not prefix or prefix.startswith("-"):
        return False
    return subprocess.run(["git", "check-ref-format", f"refs/heads/{prefix}/topic"]).returncode == 0


def branch_prefix(root):
    prefix = local_setting(root, "harness.branchPrefix")
    if prefix is not None and not valid_prefix(prefix):
        raise ValueError(f"{root}: invalid harness.branchPrefix")
    return prefix


def project_argument(value):
    """Distinguish a bundled name from an explicit directory relative to the caller."""
    if value in BUNDLED:
        return value
    if "/" in value or value in (".", ".."):
        return Path(value).expanduser().resolve()
    raise argparse.ArgumentTypeError(f"unknown project {value!r}, use ./NAME for a directory")


def description(name):
    """Resolve a bundled name, including in the packaged runner."""
    if name not in BUNDLED:
        return None
    path = files(__name__) / name / "project.toml"
    project = Project.load(path)
    if project.name != name:
        raise ValueError(f"{path}: expected project.name = {name!r} for harness.project")
    return project


def declared_project(root, requested=None):
    """Resolve the clone's identity without requiring files in its current worktree."""
    current = binding(root)
    stored = local_setting(root, "harness.projectDir")
    if stored and (not current or not Path(stored).is_absolute()):
        raise ValueError(f"{root}: expected harness.project and an absolute harness.projectDir")
    directory = Path(stored) if stored else None
    if isinstance(requested, Path):
        if directory and requested != directory:
            raise ValueError(f"{root}: conflicting project directory for {current!r}")
        directory = requested
        requested = None
    if current and requested and current != requested:
        raise ValueError(f"{root}: local harness.project is {current!r}, requested {requested!r}")
    name = requested or current
    if directory is None:
        return description(name)

    listing = subprocess.check_output(
        ["git", "-C", root, "worktree", "list", "--porcelain", "-z"]
    )
    worktrees = (Path(os.fsdecode(row[9:])) for row in listing.split(b"\0")
                 if row.startswith(b"worktree "))
    if directory.resolve() != directory or any(directory.is_relative_to(w) for w in worktrees):
        raise ValueError(f"{directory}: use a trusted project directory outside the checkout")
    path = directory / "project.toml"
    project = Project.load(path, directory=directory)
    if project.name in BUNDLED:
        raise ValueError(f"{path}: reserved project name {project.name!r}")
    if name and project.name != name:
        raise ValueError(f"{path}: expected project.name = {name!r} for harness.project")
    if not stored:
        for capability in GUIDED_CAPABILITIES:
            if capability in project.capabilities:
                project.guide(capability)
    return project


def select(root, requested=None, *, capability=None, revision=None):
    """Check the selected worktree or pinned revision against the project description."""
    project = declared_project(root, requested)
    if project is None:
        if current := binding(root):
            raise ValueError(f"{root}: unknown harness.project {current!r}")
        raise ValueError(
            f"{root}: missing local harness.project. Run ori project bind PROJECT PATH"
        )
    name = project.name
    if revision is None:
        project.validate(root)
    else:
        project.validate_revision(root, revision)
    if capability is not None and capability not in project.capabilities:
        raise ValueError(f"{root}: {name} does not support {capability}")
    return project


def info(root, project, capability=None):
    result = dict(
        repository=str(root),
        project=project.name,
        adapter_digest=project.adapter.digest,
        base_branch=project.base_branch,
        forge=project.forge,
        report_language=project.chat_language,
        branch_prefix=branch_prefix(root),
        capabilities=list(project.capabilities),
    )
    if project.directory:
        result["project_dir"] = str(project.directory)
    if capability == "publish":
        result["required_check"] = project.required_check
    if capability == "publish" and project.github_repository:
        result["github_repository"] = project.github_repository
    if capability == "review":
        result.update(project.review_context())
    elif capability in GUIDED_CAPABILITIES:
        result["guide"] = project.guide(capability)
    return result


def add_binding_options(parser):
    parser.add_argument("--branch-prefix", help="local result branch prefix for this clone")


def validate_options(args, project):
    if args.branch_prefix is not None:
        if project is None or args.command == "check-setup":
            raise ValueError("--branch-prefix requires a project to bind")
        if not valid_prefix(args.branch_prefix):
            raise ValueError(f"invalid branch prefix: {args.branch_prefix!r}")


def bind(root, project, args, *, install=None):
    """Store the project once in the clone's shared configuration."""
    if args.branch_prefix is None:
        branch_prefix(root)  # Reject an invalid existing value before changing the clone.
    current = local_setting(root, "harness.project")
    stored = local_setting(root, "harness.projectDir")
    if stored and stored != str(project.directory):
        raise ValueError(f"{root}: local harness.projectDir changed during setup")
    if current and current != project.name:
        raise ValueError(f"{root}: local harness.project changed to {current!r} during setup")
    from ori.project.registry import binding as register_binding

    if subprocess.check_output(
        ["git", "-C", root, "rev-parse", "--show-superproject-working-tree"]
    ).strip():
        if install:
            install()
        write_binding(root, project, args, current, stored)
        return
    listing = subprocess.check_output(
        ["git", "-C", root, "worktree", "list", "--porcelain", "-z"]
    )
    main = Path(os.fsdecode(listing.split(b"\0", 1)[0].removeprefix(b"worktree ")))
    with register_binding(project.name, main.resolve(), project.base_branch, forge=project.forge):
        if install:
            install()
        write_binding(root, project, args, current, stored)


def write_binding(root, project, args, current, stored):
    if not stored and project.directory:
        subprocess.run(["git", "-C", root, "config", "--local", "harness.projectDir",
                        str(project.directory)], check=True)
    if current is None:
        subprocess.run(["git", "-C", root, "config", "--local", "harness.project", project.name],
                       check=True)
    if args.branch_prefix is not None:
        subprocess.run(
            ["git", "-C", root, "config", "--local", "--replace-all",
             "harness.branchPrefix", args.branch_prefix],
            check=True,
        )


def clear_binding(root):
    for key in ("harness.branchPrefix", "harness.projectDir", "harness.project"):
        if local_setting(root, key) is not None:
            subprocess.run(["git", "-C", root, "config", "--local", "--unset-all", key],
                           check=True)
