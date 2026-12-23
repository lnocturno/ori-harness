"""Export once and authenticate the ordered compiler inputs via OSA-K."""

import shutil
import subprocess as sp
import sys

from .cli import DEFAULT_CONFIG, build_args, config_args, project_response, verified


def requested_build(names, environment):
    """Only request declared inputs explicitly present in the producer environment."""
    return {key: environment[key] for key in names if key in environment}


def verify_export(drivers, project, database, targets, *, build, scope="all"):
    data = verified([str(drivers / "osa-k"), "project", "verify-commands", "--project", project,
                     "--scope", scope, "--compile-commands", str(database),
                     "--compile-manifest", str(database.with_name("export.json")),
                     *build_args(build)])
    project_response(data, project)
    if (data.get("targets") != targets or data.get("scope") != scope
            or data.get("state") != "complete"):
        raise ValueError("unexpected OSA-K compilation targets or scope")
    return data


def export(drivers, root, project, database, targets, *, build, scope="all",
           config_dir=DEFAULT_CONFIG):
    """Keep the CLI log and JSON separate. Never infer success from an existing file."""
    log = database.with_name("build.log")
    cmd = [str(drivers / "osa-k"), "project", "compile-commands", "--root", str(root),
           "--project", project, "--scope", scope, "--output", str(database),
           "--build-log", str(log), "--format", "json", *config_args(config_dir)]
    # Every attempt owns a fresh stage directory. Keep diagnostics even on interruption.
    with database.with_name("export.stderr").open("xb+") as errors:
        result = sp.run(cmd, cwd=root, stdout=sp.PIPE, stderr=errors)
        errors.seek(0)
        shutil.copyfileobj(errors, sys.stderr.buffer)
    result.check_returncode()
    with database.with_name("export.json").open("xb") as manifest:
        manifest.write(result.stdout)
    data = verify_export(drivers, project, database, targets, build=build, scope=scope)
    if data["database"] != str(database) or data["build_log"] != str(log):
        raise ValueError("unexpected OSA-K export paths")
    if not log.is_file():
        raise ValueError("missing OSA-K build log")
    return data
