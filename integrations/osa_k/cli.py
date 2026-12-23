"""Build commands and check machine responses from the pinned executable."""

import json
import subprocess as sp
from pathlib import Path

DEFAULT_CONFIG = "scripts/analyzers"


def config_path(root, directory):
    """Pin the same checkout-relative directory that OSA-K records after resolving links."""
    root = Path(root).resolve()
    resolved = (root / directory).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"OSA-K configuration outside the snapshot: {directory}")
    return resolved.relative_to(root)


def config_args(directory):
    return [] if directory == DEFAULT_CONFIG else ["--config-dir", directory]


def build_args(build):
    """Match only requested producer values. An empty value is an explicit request."""
    if not isinstance(build, dict):
        raise ValueError("missing build expectations")
    args = []
    for key, value in sorted(build.items()):
        if not isinstance(value, str):
            raise ValueError(f"invalid build expectation for {key}")
        args.extend(["--expect-build", f"{key}={value}"])
    return args


def command(drivers, project, analyzer, directory, *, database=None, config_dir=DEFAULT_CONFIG):
    cmd = [str(drivers / "osa-k"), "run", analyzer, "--project", project, "--root", ".",
           "--run-dir", str(directory), *config_args(config_dir)]
    if database:
        cmd.extend(["--compile-commands", str(database),
                    "--compile-manifest", str(database.with_name("export.json"))])
    return cmd


def verified(cmd, *, status=0, cwd=None, env=None, rejection=None):
    """Use only the pinned CLI to interpret transferred reports and compiler actions."""
    try:
        proc = sp.run([*cmd, "--format", "json"], capture_output=True, timeout=120,
                      cwd=cwd, env=env)
    except sp.TimeoutExpired as err:
        raise ValueError(f"OSA-K {cmd[1]} {cmd[2]} timed out") from err
    if proc.returncode == 2 and rejection and proc.stdout:
        raise ValueError(rejection(json.loads(proc.stdout)))
    if proc.returncode != status or status not in (0, 1):
        reason = proc.stderr.decode(errors="replace").strip()
        raise ValueError(reason or f"OSA-K verification exited {proc.returncode}")
    return json.loads(proc.stdout)


def version_check(data):
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1):
        raise ValueError("expected an OSA-K v1 response")


def project_response(data, project):
    version_check(data)
    if not isinstance(project, str) or not project or data.get("project") != project:
        raise ValueError(f"expected an OSA-K v1 response for {project}")
