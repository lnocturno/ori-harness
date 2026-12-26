import hashlib
import json
import os
import platform
import subprocess as sp
from pathlib import Path

from integrations import osa_k
from integrations.osa_k import cli, compilation, discovery
from integrations.osa_k import reports as kit_reports
from ori.check.common import dump, git, oid, say
from ori.check.snapshot import Source

DB_NAME = "compile_commands.json"


def analyzer_source():
    kit = osa_k.pinned()
    return Source(kit.root, kit.commit, kit.commit)


def discovery_checkout(repo, commit, dest):
    """Materialize committed inputs once, independently of worktree edits."""
    git(dest.parent, "clone", "--quiet", "--shared", "--no-checkout", "--", str(repo), str(dest))
    git(dest, "--no-lazy-fetch", "checkout", "--quiet", "--detach",
        "--no-recurse-submodules", commit)
    return dest


def discover(project, source, drivers, checkout, *, config_dir):
    """Read the exact snapshot, including WIP, without loading project Python."""
    discovery_checkout(source.repo, source.commit, checkout)
    resolved = cli.config_path(checkout, config_dir)
    return discovery.validate(drivers.repo, checkout, project, config_dir=config_dir), str(resolved)


def resolve_scans(project, inventory, drivers, root, only=None, *, env=None):
    planner = project.checks.plan(project.name, inventory)
    planner.validate_selection(only)
    scans = planner.selected_scans(planner.coverage.expand(only))
    return dict(inventory, plan=discovery.plan(drivers, root, project, scans, inventory, env=env))


def command(project, name, drivers, reports, *, database=None):
    if not drivers:
        raise ValueError(f"{name}: missing external drivers")
    cmd = cli.command(drivers, project.name, name, reports / name / "invocation",
                      database=database, config_dir=project.config_dir)
    return [*cmd, "--require-coverage"]


def diff_command(project, name, drivers, reports, base):
    profile, config = project.checks.patches[name]
    cmd = cli.command(drivers, profile, "checkpatch", reports / name / "invocation",
                      config_dir=config)
    return [*cmd, "--base", base]


def shared_build(project, root, dest):
    """Export the database and its ordered target map once per build."""
    database = dest / DB_NAME
    drivers = root.parent / "drivers/src"
    cfg = json.loads((root.parent / "input.json").read_bytes())
    targets = cfg["osa_k_project"]["targets"]
    scope = cfg["osa_k_project"]["plan"]["export_scope"]
    build = compilation.requested_build(cfg["osa_k_project"]["build_variables"], os.environ)
    result = compilation.export(drivers, root, project.name, database, targets, scope=scope,
                                build=build, config_dir=project.config_dir)
    policy = project.checks.scans
    check_producer(result, cfg, policy)
    manifest = dest / "export.json"
    database.chmod(0o444)
    manifest.chmod(0o444)
    receipt = dict(build=build, root=str(root), snapshot=oid(root), osa_k=oid(drivers),
                   kernel=platform.release(), started_at_ns=cfg["started_at_ns"],
                   manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())
    dump(dest / "shared.json", receipt)
    say(f"Verified {result['total_commands']} commands | {result['sha256']}")


def check_producer(export, cfg, policy):
    producer = export["producer"]
    for key, revision in (("project", cfg["snapshot"]), ("kit", cfg["osa_k"])):
        source = producer[key]
        if source["commit"] != revision or source["clean"] is not True:
            raise ValueError(f"unconfirmed compiler export {key} revision")
    if policy.check_export:
        policy.check_export(export)
    if policy.check_metadata:
        policy.check_metadata("compiler export", producer["metadata"], cfg, True)


def check_receipt(directory, receipt, cfg):
    """Match the export to this attempt before using the public CLI."""
    raw = (directory / "export.json").read_bytes()
    if (not isinstance(receipt, dict)
            or any(receipt.get(k) != cfg[k] for k in ("snapshot", "osa_k", "started_at_ns"))
            or receipt.get("manifest_sha256") != hashlib.sha256(raw).hexdigest()):
        raise ValueError("shared compilation context mismatch")


def verify_pair(drivers, directory, receipt, cfg, policy):
    check_receipt(directory, receipt, cfg)
    export = compilation.verify_export(drivers, cfg["project"], directory / DB_NAME,
                                       cfg["osa_k_project"]["targets"],
                                       build=receipt["build"],
                                       scope=cfg["osa_k_project"]["plan"]["export_scope"])
    check_producer(export, cfg, policy)
    original = Path(receipt["root"]).parent / "reports" / directory.name
    if (export["database"] != str(original / DB_NAME)
            or export["build_log"] != str(original / "build.log")):
        raise ValueError("unexpected producer paths")


def checked_observation(data, name, project, status=0):
    discovery.verify_probe(data, {name}, {"project": project}, status, supplied=True)
    return data["analyzers"][name]["observed_sha256"]


def compiler_probe(drivers, root, project, name, database, stage, env):
    cmd = discovery.probe_command(drivers / "osa-k", root, project, [name], database)
    probe = sp.run(cmd, stdout=sp.PIPE, cwd=root, env=env, timeout=120)
    if stage:
        (stage / "compiler-probe.json").write_bytes(probe.stdout)
    data = json.loads(probe.stdout)
    return checked_observation(data, name, project.name, probe.returncode)


def consume_database(project, run, producer, name, build_stage):
    root = run / ("work-" + producer)
    dest = run / "reports" / build_stage
    database = dest / DB_NAME
    receipt = json.loads((dest / "shared.json").read_bytes())
    drivers = run / "drivers/src"
    cfg = json.loads((run / "input.json").read_bytes())
    check_receipt(dest, receipt, cfg)
    if (
        receipt["osa_k"] != oid(drivers)
        or receipt["root"] != str(root)
        or receipt["snapshot"] != oid(root)
        or receipt["kernel"] != platform.release()
    ):
        raise ValueError("shared compilation context mismatch")
    # The compiler commands refer to absolute paths. Keep those paths, including
    # generated headers, and write all diagnostics outside the shared checkout.
    for path in (root, database, dest / "export.json"):
        sp.run(["mount", "--bind", path, path], check=True)
        sp.run(["mount", "-o", "remount,bind,ro", path], check=True)
    os.chdir(root)
    say(f"Reusing compiler context from {build_stage}")
    stage = run / "reports" / name
    # Recheck declared dependencies using the same read-only inputs as the driver.
    compiler_probe(drivers, root, project, name, database, stage, os.environ)
    dump(stage / "shared.json", receipt)
    cmd = command(project, name, drivers, run / "reports", database=database)
    os.execvp(cmd[0], cmd)


def verify_native_report(project, name, directory, manifest, *, drivers, database_stage,
                         work=None, status=0, verified=None):
    """Check the same invocation in place, after transport and during offline reuse."""
    policy = project.checks.scans
    database = export = receipt = None
    if database_stage:
        producer = directory.parent / database_stage
        receipt = json.loads((producer / "shared.json").read_bytes())
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("root"), str)
                or not Path(receipt["root"]).is_absolute()
                or receipt != json.loads((directory / "shared.json").read_bytes())):
            raise ValueError("inconsistent shared compiler receipt")
        # The worker already verified the export and each driver reads it read-only.
        # Verify the transported pair once per offline pass, never across lookups.
        if work is None and (verified is None or producer not in verified):
            verify_pair(drivers, producer, receipt, manifest, policy)
            if verified is not None:
                verified.add(producer)
        database = str(Path(receipt["root"]).parent / "reports" / database_stage / DB_NAME)
        export = producer / "export.json"
    archive = directory / kit_reports.ARCHIVE
    if name in project.checks.patches:
        profile, config = project.checks.patches[name]
        result = kit_reports.verify_diff(drivers, archive, profile, manifest, status)
        verify_config(name, result, config)
    else:
        result = kit_reports.verify_report(drivers, archive, name, manifest, status=status,
                                           database=database, export=export,
                                           build=receipt["build"] if database_stage else None)
        verify_checkout(policy, name, result, manifest, database)
    root = Path(result["cwd"])
    if (receipt and root != Path(receipt["root"])) or (work and root != work):
        raise ValueError(f"{name}: report belongs to a different workspace")
    return result


def verify_config(name, result, directory):
    cwd = result.get("cwd")
    config = Path(directory)
    if (not isinstance(cwd, str) or not Path(cwd).is_absolute()
            or config.is_absolute() or ".." in config.parts
            or result.get("config_dir") != str(Path(cwd) / config)):
        raise ValueError(f"{name}: expected the snapshot's project configuration")


def verify_checkout(policy, name, result, manifest, database=None):
    """Match the verified run to the workspace and project policy chosen by the harness."""
    verify_config(name, result, manifest["osa_k_config"])
    if policy.check_metadata:
        entry = manifest["osa_k_project"]["plan"]["checks"][name]
        context = database is None and "build_context" in entry["operations"]
        metadata = result["project_info"].get("metadata")
        if not isinstance(metadata, dict):
            raise ValueError(f"{name}: invalid ProjectOps metadata")
        policy.check_metadata(name, metadata, manifest, context)
