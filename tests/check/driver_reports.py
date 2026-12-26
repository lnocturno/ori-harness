"""Generate complete offline receipts for the synthetic driver and its scan plan."""

from ori.check.common import dump, git, oid
from ori.check.history import verify_collected
from ori.check.lint import sha
from ori.check.profile import host_settings, load_profile
from ori.check.project import assignment_key
from ori.check.report import SCHEMA, input_id, outcome, runner_digest
from ori.cli import parse_args
from tests.check.check_fixtures import archive, fixture, validation, write_scans


def write_guest(directory, *, failed=False):
    status = "FAIL" if failed else "PASS"
    counts = dict(passed=int(not failed), skipped=0, failed=int(failed), crashed=0, errors=0)
    stats = dict(tests=1, **counts)
    suite = dict(name="pool", test_cases=[dict(name="create", status=status)],
                 sub_groups=[], misc=stats)
    (directory / "ktap").mkdir(parents=True, exist_ok=True)
    verdict = "not ok" if failed else "ok"
    (directory / "ktap/pool.ktap").write_text(
        f"KTAP version 1\n1..1\n    {verdict} 1 create\n{verdict} 1 pool\n"
    )
    dump(directory / "result.json", dict(
        status=status, test_status=status, suite_count=1, suites=["pool"], counts=counts,
        tests=dict(name="KUnit Test Group", sub_groups=[suite], test_cases=[], misc=stats),
    ))


def write_lint(folder, manifest):
    directory = folder / "lint"
    directory.mkdir()
    log = directory / "0.log"
    log.touch()
    checks = [dict(name="git diff --check", exit_code=0, log=log.name, sha256=sha(log))]
    dump(directory / "checks.json", dict(base=manifest["base"], head=manifest["snapshot"],
                                         checks=checks))
    return checks


class DriverReports:
    def __init__(self, repo, root):
        self.repo = repo
        self.root = root
        self.root.mkdir()
        self.head = oid(repo)
        self.base = git(repo, "rev-parse", "HEAD^").decode().strip()
        self.config = root / "config.toml"
        self.config.write_text(
            'default="fast"\n[hosts.vm]\nssh="vm"\ncpus=8\nram_gib=12\n'
            'guest_cpus=2\nguest_mib=1024\n[profiles.fast]\nparallel=2\nhosts=[{host="vm"}]\n'
        )
        self.sequence = 0

    def save(self, *, failed=None, only=None, drivers=None):
        self.sequence += 1
        folder = self.root / str(self.sequence)
        folder.mkdir()
        project = fixture("osak:driver" if drivers else "driver")
        args = parse_args(["osak" if project.osak_only else "check",
                           "--config", str(self.config)])
        profile, hosts, parallel = load_profile(args)
        checks = project.checks
        data = validation(project.name) if drivers else None
        run = checks.plan(project.name, data).resolve(only)
        scope = run.coverage.scope(only)
        identity = dict(schema=SCHEMA, project=project.name, binding=assignment_key(project),
                        profile=profile, started_at_ns=1_000_000 + self.sequence, target="vm",
                        head=self.head, snapshot=self.head,
                        tree=git(self.repo, "rev-parse", f"{self.head}^{{tree}}").decode().strip())
        options = dict(only=only, timeout=args.timeout, parallel=parallel)
        manifest = dict(**identity, transport="rsync", plan=run.describe(), options=options,
                        configured_hosts=host_settings(hosts), working_changes=[],
                        execution_sha256=runner_digest(project), environment="b" * 64)
        if drivers:
            write_scans(folder, manifest, run.stages, drivers.commit, failed={failed})
        else:
            manifest["base"] = self.base
            options["kunit_backend"] = "qemu"
        dump(folder / "input.json", manifest)
        rows = []
        for name in run.stages:
            code = int(name == failed)
            row = dict(name=name, host="vm", state="FAIL" if code else "PASS",
                       exit_code=code, warnings=0)
            stage = folder / name
            if name in run.scans:
                row.update(archive_sha256=archive(stage), invocation_id="a" * 32)
                if run.database_for(name):
                    row["compiler_observation"] = "b" * 64
            elif name == "lint":
                row["checks"] = write_lint(folder, manifest)
            elif name == "kunit-run":
                write_guest(stage / "guest", failed=bool(code))
            elif name in run.commands or name == "kunit-build":
                stage.mkdir()
                (stage / "console.log").write_text("built")
                row["log"] = f"{name}/console.log"
                if name in run.commands:
                    cmd = checks.commands[name]
                    row.update(command=cmd.argv, result=cmd.result(stage, code, self.head))
            rows.append(row)
        summary = dict(**identity, stages=rows, expected=run.stages, scope=scope,
                       input_sha256=input_id(manifest), **outcome(run, rows, scope, []))
        verify_collected(self.repo, folder, summary, project=project, drivers=drivers)
        lost = [r["reason"] for r in rows if r.get("evidence_lost")]
        if lost:
            raise AssertionError(f"unverified fixture evidence: {lost}")
        dump(folder / "summary.json", summary)
        return folder
