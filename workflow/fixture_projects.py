"""Synthetic policies for Git, forge and installation tests."""

from pathlib import Path

from git_ops import git

from projects import Project

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture(name):
    directory = FIXTURES / name
    return Project.load(directory / "project.toml", directory=directory)


def bind_fixture(repo, name):
    git(repo, "config", "harness.project", name)
    git(repo, "config", "harness.projectDir", str(FIXTURES / name))
