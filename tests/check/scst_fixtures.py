"""Synthetic SCST reports for the adapter and its native evidence checks."""

import subprocess
from unittest.mock import Mock, patch

from integrations.osa_k import discovery, reports
from ori.check.common import dump, git, oid
from ori.check.history import verify_collected
from ori.check.kunit import BUILD, RUN, Guest
from ori.check.report import SCHEMA, input_id, outcome, runner_digest
from ori.osak import analyzers
from projects import description

PROJECT = description("scst")
kunit = PROJECT.check_adapter.kunit
CHECKS = PROJECT.checks
SUITE = "scst-VDISK-io"


class GuestFixture:
    def prepare(self, folder, manifest):
        self.root = folder
        self.cfg = manifest
        self.work = self.root / "work-kunit"
        self.build = self.root / BUILD
        self.run = self.root / RUN
        self.build.mkdir()
        (self.build / "console.log").write_text("built\n")
        self.guest = Guest(CHECKS, self.cfg, "release", self.root)
        self.plan = CHECKS.plan("scst").resolve(None)
        self.built = dict(name=BUILD, state="PASS", warnings=0, exit_code=0)
        self.row = dict(name=RUN, state="PASS", warnings=0, exit_code=0)
        self.stage = Mock()
        self.guest.build(self.stage, self.work, None, 6)
        self.stage.call_args.kwargs["verify"](self.build, self.built, [], 0)

    def receipt(self, failed=False):
        self.directory = self.run / "guest"
        (self.directory / "ktap").mkdir(parents=True)
        suites = [SUITE, "scst-IO-extra"]
        for name in ("console.log", "dmesg.log", "guest/commands.log", "guest/kernel.log",
                     "guest/messages.log", "guest/report.txt",
                     *(f"guest/ktap/{suite}.ktap" for suite in suites)):
            (self.run / name).write_text("raw evidence\n")
        self.parsed = dict(test_status="FAIL" if failed else "PASS",
                           counts=dict(passed=len(suites) - int(failed), failed=int(failed),
                                       skipped=1, errors=0, crashed=0),
                           suites=[dict(name=s, status="FAILURE" if failed and not i else "SUCCESS")
                                   for i, s in enumerate(suites)],
                           diagnostics=[], retained_fixtures=[], parse_errors=[])
        self.result = dict(**self.parsed, status=self.parsed["test_status"], labels=["ALL"],
                           kernel="release", module_state="unloaded", kunit_state="built-in",
                           expected_suites=suites, started_suites=suites, not_run_suites=[],
                           errors=[])
        dump(self.directory / "result.json", self.result)
        self.row.update(state=self.result["status"], exit_code=2 if failed else 0)

    def live(self):
        with patch.object(kunit, "native", return_value=self.parsed):
            kunit.verify(self.run, self.cfg, self.row["exit_code"], fields=self.row,
                         work=self.work, examples=[])


def command_row(folder, name, snapshot):
    directory = folder / name
    directory.mkdir()
    (directory / "console.log").write_text("build finished")
    cmd = CHECKS.commands[name]
    return dict(name=name, state="PASS", exit_code=0,
                command=cmd.argv, warnings=0, log=f"{name}/console.log",
                result=cmd.result(directory, 0, snapshot))


def lint_row(folder, manifest, names):
    from ori.check.lint import sha

    dest = folder / "lint"
    dest.mkdir()
    checks = []
    for index, name in enumerate(names):
        log = dest / f"{index}.log"
        log.touch()
        checks.append(dict(name=name, exit_code=0, log=log.name, sha256=sha(log)))
    dump(dest / "checks.json", dict(base=manifest["base"], head=manifest["snapshot"],
                                   checks=checks))
    return dict(name="lint", state="PASS", warnings=0, exit_code=0, checks=checks)


class ReportFixture:
    def __init__(self, repo, root):
        self.repo = repo
        self.head = oid(repo)
        self.root = root
        self.root.mkdir()
        self.base = git(repo, "rev-parse", "HEAD^").decode().strip()

        self.kit = analyzers.analyzer_source()

    def patch_row(self, folder, manifest):
        kit = self.kit.repo
        manifest["osa_k"] = self.kit.commit
        manifest["checkout_probe"] = dict(checkpatch=discovery.probe_checkpatch(
            kit / "osa-k", self.repo, *CHECKS.patches["checkpatch"], None))
        directory = folder / "checkpatch"
        directory.mkdir()
        cmd = analyzers.diff_command(PROJECT, "checkpatch", kit, folder, self.base)
        with (directory / "console.log").open("wb") as log:
            subprocess.run(cmd, cwd=self.repo, stdout=log, stderr=subprocess.STDOUT,
                           check=True, timeout=30)
        digest = reports.pack(kit, directory)
        result = analyzers.verify_native_report(PROJECT, "checkpatch", directory, manifest,
                                                drivers=kit, database_stage=None, work=self.repo)
        return dict(name="checkpatch", state="PASS", exit_code=0, warnings=0,
                    archive_sha256=digest, invocation_id=result["invocation_id"])

    def save(self, failed=None):
        stamp = len(list(self.root.iterdir())) + 1
        folder = self.root / str(stamp)
        folder.mkdir()
        identity = dict(schema=SCHEMA, project="scst", binding="scst", profile="vm",
                        started_at_ns=stamp, target="vm", kernel="release",
                        head=self.head, snapshot=self.head,
                        tree=git(self.repo, "rev-parse", f"{self.head}^{{tree}}").decode().strip())
        options = dict(only=None, parallel=2, timeout=300)
        host = dict(target="vm", cpus=4, ram_gib=12, guest_cpus=2, memory=4096)
        manifest = dict(**identity, base=self.base, transport="rsync", options=options,
                        working_changes=[],
                        configured_hosts=[host], remote=str(folder), environment="b" * 64,
                        execution_sha256=runner_digest(PROJECT))
        planner = CHECKS.plan("scst")
        run = planner.resolve(None)
        manifest["plan"] = run.describe()
        rows = [command_row(folder, n, self.head) for n in run.commands]
        rows.append(self.patch_row(folder, manifest))
        if run.guest:
            options["kunit_backend"] = "qemu"
            guest = GuestFixture()
            guest.prepare(folder, manifest)
            guest.receipt(failed=failed == "kunit-run")
            guest.live()
            rows += [guest.built, guest.row]
        rows.append(lint_row(folder, manifest, ["git diff --check", "scs_lint", "source"]))
        for row in rows:
            row["host"] = manifest["target"]
        files = ["scst/src/scst_main.c"]
        dump(folder / "lint/result.json", dict(tool="scs_lint", outcome="clean", exit_code=0,
                                                remaining=0, selected_files=files,
                                                checked_files=files, diagnostics=[]))
        (folder / "lint/console.log").write_text("0 violation(s), 1 file(s) checked")
        dump(folder / "input.json", manifest)
        scope = run.coverage.scope(None)
        summary = dict(**identity, stages=rows, expected=run.stages, scope=scope,
                       input_sha256=input_id(manifest), **outcome(run, rows, scope, []))
        verify_collected(self.repo, folder, summary, project=PROJECT, drivers=self.kit)
        lost = [r["reason"] for r in rows if r.get("evidence_lost")]
        if lost:
            raise AssertionError(f"unverified SCST fixture evidence: {lost}")
        dump(folder / "summary.json", summary)
        return folder
