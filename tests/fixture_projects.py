"""Synthetic policies for Git, forge and installation tests."""

import shlex
from pathlib import Path

from ori.common.git import git
from projects import Project

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture(name):
    directory = FIXTURES / name
    return Project.load(directory / "project.toml", directory=directory)


def bind_fixture(repo, name):
    git(repo, "config", "harness.project", name)
    git(repo, "config", "harness.projectDir", str(FIXTURES / name))


def stub_check(home):
    """Intercept the candidate check in a disposable installation only."""
    runner = home / ".local/bin/ori"
    launcher = shlex.quote(str(runner.resolve(strict=True)))
    runner.unlink()
    runner.write_text('#!/bin/sh\nset -eu\n'
                      f'if [ "$1" != check ]; then exec {launcher} "$@"; fi\n'
                      'shift\n'
                      'test "$1" = --reuse\ntest "$2" = --base\ntest "$4" = --ref\n'
                      'test "$(git rev-parse HEAD)" = "$5"\n'
                      'printf "%s %s" "$3" "$5" > "$HOME/checked-range"\n'
                      'exit "${ORI_CHECK_STATUS:-0}"\n')
    runner.chmod(0o755)
