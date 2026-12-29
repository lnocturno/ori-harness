"""Build SCST for the worker kernel and run the selected suites only inside QEMU."""

import hashlib
import json
import subprocess
from importlib.resources import files
from pathlib import Path

from ori.check import kunit
from ori.check.common import read_object

TOOLS = {*kunit.TOOLS, "bash", "cc", "openssl", "perl", "sha1sum", "modinfo", "modprobe",
         "insmod", "rmmod", "mountpoint", "mount", "dmesg", "sh"}
GUEST = """\
dest=$1
mkdir -p /run/lock
mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
save_log() {
    rc=$?
    trap - 0
    dmesg --facility=kern --color=never > "$dest/dmesg.log" || exit 2
    exit "$rc"
}
trap save_log 0
make kunit-run KUNIT_LABEL=ALL "KUNIT_ARGS=--config /dev/null --output $dest"
"""


def headers(kernel):
    path = Path("/lib/modules") / kernel / "build"
    return path if (path / "Makefile").is_file() else Path("/usr/src/kernels") / kernel


def probe(caps):
    if not caps["kernel_devel"]:
        raise ValueError("SCST KUnit requires headers matching the boot image")
    config = set(caps["kernel_config"])
    if not caps["symvers"] or not config.intersection(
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


def command(dest):
    return ["sh", "-ec", GUEST, "scst-kunit", str(dest)]


def native(work, directory, suites):
    script = files(__package__).joinpath("native.py").read_text()
    result = subprocess.run(["python3", "-I", "-B", "-c", script], cwd=work,
                            input=json.dumps(dict(directory=str(directory), suites=suites)),
                            capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError(f"SCST KUnit parse failed: {result.stderr.strip()[-600:]}")
    return json.loads(result.stdout)


def evidence_digest(location, directory, suites, manifest):
    """Keep the live native parser verdict tied to the exact files received for reuse."""
    documents = sorted((directory / "ktap").glob("*.ktap"))
    if {path.stem for path in documents} != set(suites):
        raise ValueError("SCST KTAP inventory differs from the selected suites")
    paths = [location / "console.log", location / "dmesg.log", directory / "result.json",
             directory / "commands.log", directory / "messages.log", directory / "kernel.log",
             *documents]
    run = [manifest[key] for key in ("snapshot", "started_at_ns", "remote", "kernel")]
    digest = hashlib.sha256(json.dumps(run).encode())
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
    if (result["kernel"] != manifest["kernel"] or result["module_state"] != "unloaded"
            or result["kunit_state"] not in ("built-in", "preloaded", "unloaded")):
        raise ValueError("unexpected SCST guest kernel or incomplete teardown")
    suites = result["expected_suites"]
    if (result["labels"] != ["ALL"] or not isinstance(suites, list) or not suites
            or not all(isinstance(s, str) and s for s in suites)
            or len(set(suites)) != len(suites) or result["started_suites"] != suites
            or result["not_run_suites"] != [] or [s["name"] for s in result["suites"]] != suites):
        raise ValueError("SCST guest did not run precisely the requested suites")
    counts = result["counts"]
    # Make returns 2 for a failed recipe. Require a complete native failure verdict.
    verdict = {0: "PASS", 2: "FAIL"}.get(status)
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
                   evidence_sha256=evidence_digest(location, directory, suites, manifest))
    if work is not None:
        parsed = native(work, directory, suites)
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
    build, command, verify, probe=probe,
    build_template="make -j{jobs} kunit-build KUNIT_LABEL=ALL",
    guest_template="make kunit-run KUNIT_LABEL=ALL",
    boot_args=("--user", "root", "-a", "kunit.enable=1", "-a", "kunit.autorun=0",
               "-a", "oops=panic", "-a", "panic=1"),
    guest_artifacts=("dmesg.log", "*/commands.log", "*/kernel.log", "*/messages.log",
                     "*/report.txt"),
)
