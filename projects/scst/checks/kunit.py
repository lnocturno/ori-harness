"""Build SCST for the worker kernel and run the selected suites only inside QEMU."""

import hashlib
import json
import subprocess
from importlib.resources import files
from pathlib import Path

from ori_check import kunit
from ori_check.common import dump, oid, read_object

from .build import CORE, make_failure

_BASE = (
    CORE,
    "scst/src/dev_handlers/scst_vdisk.ko",
    "scst/src/dev_handlers/scst_user.ko",
    "iscsi-scst/kernel/iscsi-scst.ko",
    "iscsi-scst/kernel/isert-scst/isert-scst.ko",
)
_QLA = (
    "qla2x00t-32gbit/qla2xxx_scst.ko",
    "qla2x00t-32gbit/qla2x00-target/qla2x00tgt.ko",
)
MODULES = _BASE + _QLA
MODULES_WITH_FCST = (*_BASE, "fcst/fcst.ko", *_QLA)
TOOLS = {*kunit.TOOLS, "bash", "cc", "openssl", "perl", "sha1sum", "modinfo", "modprobe",
         "insmod", "rmmod", "mountpoint", "mount", "dmesg", "sh"}
GUEST = """\
dest=$1
label=$2
mkdir -p /run/lock
mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
save_log() {
    rc=$?
    trap - 0
    dmesg --facility=kern --color=never > "$dest/dmesg.log" || exit 2
    exit "$rc"
}
trap save_log 0
python3 -B scripts/kunit/run.py --config /dev/null --labels "$label" --output "$dest"
"""


def headers(kernel):
    path = Path("/lib/modules") / kernel / "build"
    return path if (path / "Makefile").is_file() else Path("/usr/src/kernels") / kernel


def probe(caps):
    if not caps["kernel_devel"]:
        raise ValueError("SCST KUnit requires headers matching the boot image")
    tree = Path(caps["kernel_devel"])
    config = set((tree / ".config").read_text().splitlines())
    if not (tree / "Module.symvers").is_file() or not config.intersection(
            {"CONFIG_INFINIBAND=m", "CONFIG_INFINIBAND=y"}):
        raise ValueError("SCST KUnit requires a prepared kernel with InfiniBand")
    if not ("CONFIG_KUNIT=y" in config or ("CONFIG_KUNIT=m" in config and caps["kunit_module"])):
        raise ValueError("SCST requires built-in KUnit or a matching loadable module")
    if "CONFIG_KUNIT_DEBUGFS=y" not in config or not config.intersection({
        "CONFIG_KUNIT_AUTORUN_ENABLED=y", "# CONFIG_KUNIT_AUTORUN_ENABLED is not set",
    }):
        raise ValueError("SCST requires KUnit debugfs and native autorun control")


def build(kernel, jobs):
    return ["make", f"-j{jobs}", "kunit-build", f"KDIR={headers(kernel)}", f"KVER={kernel}",
            "KUNIT_TEST=y", "KUNIT_LABEL=ALL", "SCST_ANALYSIS=n", "WERROR=y"]


def native(work, reader, **args):
    script = files(__package__).joinpath("native.py").read_text()
    result = subprocess.run(["python3", "-I", "-B", "-c", script, reader], cwd=work,
                            input=json.dumps(args), capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError(f"SCST KUnit {reader} failed: {result.stderr.strip()[-600:]}")
    return json.loads(result.stdout)


def modules(work, location, manifest, kernel):
    paths = (work / ".kunit-modules").read_text().splitlines()
    # An FCST suite in the snapshot makes the FCST module mandatory.
    expected = MODULES_WITH_FCST if any((work / "fcst/kunit").rglob("*.c")) else MODULES
    if tuple(paths) != expected or any((work / p).resolve() != work / p for p in paths):
        raise ValueError("unexpected SCST KUnit module inventory")
    group = "ALL"
    data = native(work, "inventory", paths=paths, group=group)
    data.update(snapshot=oid(work), kernel=kernel, group=group,
                started_at_ns=manifest["started_at_ns"])
    dump(location / "inventory.json", data)
    return list(map(Path, paths))


def verify_build(location, manifest, status, fields):
    if status:
        make_failure(location, status, "kunit-build")
        return
    data = read_object(location / "inventory.json")
    if fields.get("modules") != list(inventory_paths(data)):
        raise ValueError("unexpected SCST KUnit build outputs")
    selection(data, manifest)


def command(_paths, dest):
    # virtme encodes the script on the kernel command line. The guest can read
    # the same .kunit-modules we already checked in the read-only build tree.
    return ["sh", "-ec", GUEST, "scst-kunit", str(dest), "ALL"]


def inventory_paths(data):
    """Choose the exact path list to check against the recorded module identities."""
    modules = data["modules"]
    if isinstance(modules, list):
        for paths in (MODULES, MODULES_WITH_FCST):
            if len(modules) == len(paths):
                return paths
    raise ValueError("incomplete SCST KUnit module inventory")


def selection(data, manifest):
    """Bind the suite selection to the kernel and all modules from one build."""
    snapshot = manifest["snapshot"]
    group = "ALL"
    if data["snapshot"] != snapshot or data["group"] != group:
        raise ValueError("SCST KUnit inventory belongs to a different snapshot or label")
    if data["started_at_ns"] != manifest["started_at_ns"] or data["kernel"] != manifest["kernel"]:
        raise ValueError("SCST KUnit inventory belongs to a different run or kernel")
    modules = data["modules"]
    paths = inventory_paths(data)
    core = modules[0]
    revision = core["git_commit"]
    kernel = data["kernel"]
    if (not isinstance(revision, str) or len(revision) < 12 or not snapshot.startswith(revision)
            or not kernel or core["kver"] != kernel or not isinstance(core["vermagic"], str)
            or core["vermagic"].split()[:1] != [kernel]):
        raise ValueError("SCST core commit or kernel differs from the build")
    root = Path(manifest["remote"]) / "work-kunit"
    for item, path in zip(modules, paths, strict=True):
        if (not root.is_absolute() or item["path"] != str(root / path)
                or item["name"] != Path(path).stem.replace("-", "_")
                or item["vermagic"] != core["vermagic"]):
            raise ValueError(f"SCST KUnit module identity mismatch for {path}")
        if bool(item["suites"]) != (item["name"] != "qla2xxx_scst"):
            raise ValueError(f"unexpected SCST KUnit suite ownership for {path}")
    by_name = {item["name"]: item for item in modules}
    required = [by_name[name] for name in data["order"]]
    suites = [s for item in required for s in item["selected_suites"]]
    if (not suites or len(set(suites)) != len(suites)
            or len(required) != len(set(data["order"]))
            or any(not set(item["selected_suites"]) <= set(item["suites"]) for item in modules)
            or (group == "ALL" and set(suites) != {s for item in modules for s in item["suites"]})):
        raise ValueError("incomplete SCST KUnit suite selection")
    return required, suites


def verify_operations(result, required):
    """Match the owned module lifetime and each debugfs trigger to the selected order."""
    operations = []
    for entry in result["commands"]:
        argv = entry["argv"]
        if (type(entry["returncode"]) is not int or entry["returncode"] != 0
                or not isinstance(argv, list) or not argv):
            raise ValueError("incomplete SCST guest command")
        if argv[0] in ("insmod", "rmmod"):
            operations.append(argv)
        elif argv[0] == "modprobe":
            if (len(argv) == 3 and argv[1] == "--ignore-install"
                    and argv[2] in result["dependencies"]):
                continue
            operations.append(argv)
        elif len(argv) == 5 and argv[1] == "-c":
            operations.append(["run", Path(argv[3]).name, argv[4]])
        else:
            raise ValueError("unknown SCST guest command")
    expected = []
    owned = result["kunit_state"] == "unloaded"
    if owned:
        expected.append(["modprobe", "--first-time", "--ignore-install", "kunit",
                         "enable=1", "autorun=0"])
    elif result["kunit_state"] not in ("built-in", "preloaded"):
        raise ValueError("KUnit was retained by the guest runner")
    for item in required:
        expected.append(["insmod", item["path"]])
        for suite in item["selected_suites"]:
            expected.append(["run", f"{suite}.ktap", f"/sys/kernel/debug/kunit/{suite}/run"])
    expected.extend(["rmmod", item["name"]] for item in reversed(required))
    if owned:
        expected.append(["rmmod", "kunit"])
    if operations != expected:
        raise ValueError("SCST guest operations differ from the selected modules and suites")


def evidence_digest(location, directory, suites):
    """Keep the live native parser verdict tied to the exact files received for reuse."""
    documents = sorted((directory / "ktap").glob("*.ktap"))
    if {path.stem for path in documents} != set(suites):
        raise ValueError("SCST KTAP inventory differs from the selected suites")
    paths = [location.parent / kunit.BUILD / "inventory.json",
             location / "console.log", location / "dmesg.log", directory / "result.json",
             directory / "commands.log", directory / "messages.log", directory / "kernel.log",
             *documents]
    digest = hashlib.sha256()
    for path in paths:
        if not path.is_file() or path.is_symlink() or not path.stat().st_size:
            raise ValueError(f"missing SCST KUnit evidence: {path.name}")
        digest.update(str(path.relative_to(location.parent)).encode() + b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def verify(location, manifest, status, *, fields, work=None, examples=None):
    receipts = list(location.glob("*/result.json"))
    if len(receipts) != 1:
        raise ValueError("expected one SCST KUnit result.json")
    directory = receipts[0].parent
    result = read_object(receipts[0])
    data = read_object(location.parent / kunit.BUILD / "inventory.json")
    required, suites = selection(data, manifest)
    modules = [dict(item, state="unloaded" if item["name"] in data["order"] else "not attempted")
               for item in data["modules"]]
    if (result["kernel"] != data["kernel"] or result["module_state"] != "unloaded"
            or result["module_paths"] != [item["path"] for item in modules]
            or result["modules"] != modules):
        raise ValueError("SCST guest kernel, modules or unload states differ from the build")
    if (result["labels"] != [data["group"]]
            or result["composite_labels"] != data["composite_labels"]
            or result["expected_suites"] != suites or result["started_suites"] != suites
            or result["not_run_suites"] != [] or [s["name"] for s in result["suites"]] != suites):
        raise ValueError("SCST guest did not run precisely the requested suites")
    verify_operations(result, required)
    counts = result["counts"]
    verdict = {0: "PASS", 1: "FAIL"}.get(status)
    if (not verdict or result["status"] != verdict or result["test_status"] != verdict
            or any(result[k] != [] for k in ("errors", "parse_errors", "diagnostics",
                                            "retained_fixtures"))
            or any(type(counts[k]) is not int or counts[k] < 0
                   for k in ("passed", "failed", "skipped", "crashed", "errors"))
            or counts["errors"] or counts["crashed"] or bool(counts["failed"]) != bool(status)
            or not (counts["passed"] or counts["failed"])):
        raise ValueError(f"incomplete or inconsistent SCST KUnit verdict: {result.get('status')}")
    summary = dict(status=verdict, kernel_status="PASS", module_state="unloaded", counts=counts,
                   suite_count=len(suites), groups=result["labels"],
                   evidence_sha256=evidence_digest(location, directory, suites))
    if work is not None:
        parsed = native(work, "parse", directory=str(directory), suites=suites)
        if any(result[key] != parsed[key] for key in ("test_status", "counts", "suites",
                                                      "diagnostics", "parse_errors",
                                                      "retained_fixtures")):
            raise ValueError("SCST KUnit report disagrees with raw KTAP or kernel messages")
        fields["kunit"] = summary
        if examples is not None:
            examples.extend(s["name"] for s in result["suites"] if s["status"] == "FAILURE")
    elif fields.get("kunit") != summary:
        raise ValueError("SCST KUnit evidence differs from the verified worker result")


POLICY = kunit.KUnit(
    build, modules, command, verify, probe=probe, verify_build=verify_build,
    boot_args=("--user", "root", "-a", "kunit.enable=1", "-a", "kunit.autorun=0",
               "-a", "oops=panic", "-a", "panic=1"),
    build_artifacts=("inventory.json",),
    guest_artifacts=("dmesg.log", "*/commands.log", "*/kernel.log", "*/messages.log",
                     "*/report.txt"),
)
