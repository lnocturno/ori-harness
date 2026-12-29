"""Small native reports shared by worker, history and publication tests."""

import hashlib
import json
from pathlib import Path

from integrations.osa_k import reports as evidence
from ori.check.common import dump
from projects import Project, description

KIT = Path(__file__).resolve().parents[2] / "vendor/osa-k"
FIXTURES = Path(__file__).resolve().parents[2] / "tests/fixtures"


def fixture(name):
    if project := description(name):
        return project
    directory = FIXTURES / name.removeprefix("osak:")
    project = Project.load(directory / "project.toml", directory=directory)
    return project.for_osak() if name.startswith("osak:") else project


def app_run(only=None):
    return fixture("osak:app").checks.plan("app", validation()).resolve(only)


DATABASE_USERS = {"csa", "cppcheck", "clang-tidy"}
SCANS = DATABASE_USERS | {"smatch", "sparse", "coccicheck"}


def resolved(inventory, selected=None):
    checks = {name: dict(family=spec["family"], selection=dict(mode="full"),
                         description=f"Run {name}", targets={},
                         max_jobs=1 if name == "checkpatch" else None,
                         operations=spec["requirements"]["operations"])
              for name, spec in inventory["capabilities"].items()
              if selected is None or name in selected}
    consumers = sorted(DATABASE_USERS.intersection(checks))
    inventory["plan"] = dict(schema_version=1, project=inventory["project"], checks=checks,
                             consumers=consumers, export_scope="all" if consumers else None)
    return inventory


def validation(project="app"):
    specs = {name: dict(
        family=("compilation" if name in DATABASE_USERS else
                "kbuild" if name in {"smatch", "sparse"} else "source"),
        requirements=dict(operations=(
            ["build_context", "compile_commands"] if name in DATABASE_USERS else
            ["build_context", "kbuild_check"] if name in {"smatch", "sparse"} else [])),
        selectors=["full"],
    ) for name in SCANS}
    return resolved(dict(schema_version=1, project=project, config_version=1,
                analyzers=sorted(specs), build_variables=["KUNIT_TEST"],
                capabilities=specs, compile_scopes=["all", "module", "cli"],
                targets={"module": "kernel", "cli": "userspace"}))


def scan_only_validation(tool="coccicheck"):
    spec = dict(family="source", requirements=dict(operations=[]), selectors=["full"])
    return resolved(dict(schema_version=1, config_version=1, project="sample", analyzers=[tool],
                         capabilities={tool: spec}, targets={}, compile_scopes=[],
                         build_variables=[]))


def osa_k_result(name, manifest, database=None, *, cwd="/job/work"):
    metadata = {}
    if "lib" in manifest and not database and name not in {"coccicheck", "checkpatch"}:
        metadata["lib_commit"] = manifest["lib"]
    config = manifest.get("osa_k_config", "scripts/analyzers")
    return dict(schema_version=1, project=manifest["project"], analyzer=name,
                timing={}, status=0, findings=0, cwd=cwd, config_dir=cwd + "/" + config,
                project_info=dict(metadata=metadata), slowest_operations=[],
                diagnostics=dict(occurrences=dict(total=0, active=0, suppressed=0), examples=[]))


def write_response(invocation, result, export=None):
    """Only model the public response that the harness consumes."""
    tool = result["analyzer"]
    index = dict(project=result["project"],
                 schema_version=1, status=result["status"], invocation_id="a" * 32, timing={})
    dump(invocation / "response.json", dict(
        index=index, runs={tool: dict(result, invocation_id=index["invocation_id"])},
        compilation=({key: export[key] for key in ("scope", "binding_sha256", "producer")}
                     if export else None)))


def observation(names):
    return {name: dict(observed_sha256="b" * 64, deferred=[]) for name in names}


def probe(names, project="app"):
    rows = {name: dict(errors=[], operations=[], resources={}, executables={}, **fields)
            for name, fields in observation(names).items()}
    return dict(schema_version=1, project=project, errors=[], analyzers=rows)


def compiler_actions():
    return [dict(directory="/job", file="one.c", arguments=["cc", flag, "-c", "one.c"])
            for flag in ("-D__KERNEL__", "-DUSER")]


def write_scans(folder, manifest, names, drivers="a" * 40, *, failed=()):
    inventory = validation(manifest["project"])
    scans = set(inventory["analyzers"]).intersection(names)
    if not scans:
        return
    variables = {"KUNIT_TEST": "y"}
    manifest.update(observations=observation(scans), osa_k=drivers,
                    osa_k_project=resolved(inventory, names), osa_k_config="scripts/analyzers")
    stage = "analyzer-build"
    database = None
    if DATABASE_USERS.intersection(scans):
        directory = folder / stage
        directory.mkdir(exist_ok=True)
        database = f"/job/reports/{stage}/compile_commands.json"
        dump(directory / "compile_commands.json", compiler_actions())
        (directory / "build.log").write_text("compiled")
        export = dict(schema_version=1, targets=inventory["targets"],
                      command_targets=["module", "cli"], project=inventory["project"],
                      scope="all", state="complete",
                      database=database, build_log=f"/job/reports/{stage}/build.log",
                      kernel_commands=1, userspace_commands=1, binding_sha256="b" * 64,
                      producer=dict(project=dict(commit=manifest["snapshot"], clean=True),
                                    kit=dict(commit=drivers, clean=True),
                                    variables=variables,
                                    metadata={}))
        dump(directory / "export.json", export)
        digest = hashlib.sha256((directory / "export.json").read_bytes()).hexdigest()
        receipt = dict(root=f"/job/work-{stage}", kernel="test", build=variables,
                       started_at_ns=manifest["started_at_ns"],
                       snapshot=manifest["snapshot"], osa_k=manifest["osa_k"],
                       manifest_sha256=digest)
        dump(directory / "shared.json", receipt)
    for name in scans:
        native = folder / name / "invocation"
        native.mkdir(parents=True, exist_ok=True)
        selected = database if name in DATABASE_USERS else None
        if selected:
            dump(folder / name / "shared.json", receipt)
            dump(folder / name / "compiler-probe.json", probe([name], inventory["project"]))
        cwd = receipt["root"] if selected else f"/job/work-{name}"
        result = osa_k_result(name, manifest, selected, cwd=cwd)
        if name in failed:
            result.update(status=1, findings=1)
        write_response(native, result, export if selected else None)


def archive(stage):
    raw = (stage / "invocation/response.json").read_bytes()
    (stage / evidence.ARCHIVE).write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def read_response(cmd, *, status, **kwargs):
    """Simulate a public verifier for history tests using opaque stage payloads."""
    assert cmd[1:3] == ["report", "verify"]
    data = json.loads(Path(cmd[cmd.index("--run") + 1]).read_bytes())
    if data["index"]["status"] != status:
        raise ValueError("unexpected verifier status")
    return data


def read_export(cmd):
    """Stand in for verify-commands during scheduler and history tests."""
    assert cmd[1:3] == ["project", "verify-commands"]
    database = Path(cmd[cmd.index("--compile-commands") + 1])
    if json.loads(database.read_bytes()) != compiler_actions():
        raise ValueError("fixture verifier rejected the database")
    return json.loads(Path(cmd[cmd.index("--compile-manifest") + 1]).read_bytes())
