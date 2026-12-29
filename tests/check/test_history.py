"""Exercise receipt selection without a remote execution host."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ori.check.cli import local
from ori.check.common import Source, dump, git, oid, read_object
from ori.check.history import lookup, report_directory, validate_manifest, verify_collected
from ori.check.report import SCHEMA, input_id, outcome, runner_digest
from ori.check.rewrites import directory, record_rewrite
from ori.cli import execute, parse_args
from ori.osak import analyzers
from ori.project import registry
from ori.report.verify import check_report
from tests.check.check_fixtures import KIT, fixture, read_export, read_response
from tests.check.driver_reports import DriverReports, write_guest
from tests.check.test_source import init


class CheckHistory(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(tmp / "config"),
                                     XDG_STATE_HOME=str(tmp / "state")))
        self.enterContext(patch.object(analyzers.kit_reports, "verified", read_response))
        self.enterContext(patch("integrations.osa_k.compilation.verified", read_export))
        self.project = fixture("driver")
        self.repo = tmp / "driver"
        init(self.repo)
        git(self.repo, "config", "harness.project", self.project.name)
        git(self.repo, "config", "harness.projectDir", self.project.directory)
        for marker in self.project.required_files:
            path = self.repo / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        (self.repo / "Makefile").write_text("feature")
        git(self.repo, "commit", "-qam", "feature")
        self.head = oid(self.repo)
        self.root = tmp / "reports"
        self.reports = DriverReports(self.repo, self.root)
        self.drivers = Source(KIT, "a" * 40, "a" * 40)
        self.enterContext(patch.object(analyzers, "analyzer_source", return_value=self.drivers))
        self.remote_run = self.enterContext(
            patch("ori.check.controller.with_target", return_value=0)
        )
        self.environment = self.enterContext(patch("ori.check.cli.environment_key",
                                                   return_value="b" * 64))
        self.enterContext(patch("ori.check.controller.confirm_environment"))

    def options(self, *args):
        base = [] if self.project.osak_only else ["--base", self.reports.base]
        return parse_args(["osak" if self.project.osak_only else "check",
            "--config", str(self.reports.config), "--output", str(self.root),
            "--repo", str(self.repo), *base, *args,
        ])

    def save(self, only=None, failed=None):
        drivers = self.drivers if self.project.osak_only else None
        return self.reports.save(only=only, failed=failed, drivers=drivers)

    def test_project_execution_digest_ignores_report_language_but_tracks_check_configuration(self):
        digest = runner_digest(self.project)
        self.assertEqual(digest, runner_digest(replace(self.project, report_language="en")))
        changed = dict(self.project.check, config_dir="elsewhere")
        self.assertNotEqual(digest, runner_digest(replace(self.project, check=changed)))

    def invoke(self, *args):
        self.remote_run.reset_mock()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = local(self.options(*args))
        return rc, out.getvalue()

    def saved(self, rc, folder, *args):
        code, output = self.invoke("--reuse", *args)
        self.assertEqual(code, rc)
        self.assertIn(str(folder), output)
        self.remote_run.assert_not_called()
        return output

    def fresh(self, *args):
        self.assertEqual(self.invoke(*args)[0], 0)
        self.remote_run.assert_called_once()

    def test_reuse_checks_runner_host_and_resolved_stage_plan(self):
        report = self.save()
        args = ("--reuse",)
        self.environment.return_value = "c" * 64
        self.fresh(*args)
        self.environment.return_value = "b" * 64
        with patch("ori.check.history.runner_digest", return_value="d" * 64):
            self.fresh(*args)
        self.saved(0, report)
        path = report / "input.json"
        manifest = json.loads(path.read_bytes())
        manifest["plan"][0]["executor"] = "scan"
        self.update_settings(path, manifest)
        self.fresh(*args)

    def test_named_checks_and_scans_reuse_and_verify_primary_head(self):
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root)))
        git(self.repo, "branch", "previous", self.reports.base)
        registry.register("driver", self.repo, "previous")
        branch = git(self.repo, "branch", "--show-current").decode().strip()
        (self.repo / "local.c").touch()
        for command, project, options in (
            ("check", self.project, ["--base", "previous"]),
            ("osak", self.project.for_osak(), ["--only", "smatch"]),
        ):
            self.reports.root = report_directory(project, self.head)
            self.reports.root.mkdir(parents=True)
            report = (self.reports.save(only=["smatch"], drivers=self.drivers)
                      if project.osak_only else self.save())
            args = [command, "--project", "driver", "--reuse", *options,
                    "--config", str(self.reports.config)]
            self.remote_run.reset_mock()
            with self.subTest(command=command), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(local(parse_args(args)), 0)
                self.remote_run.assert_not_called()
                output = out.getvalue()
                self.assertIn(f"Source   HEAD  {branch}  {self.head[:8]}", output)
                self.assertLess(output.index("Host     lab"), output.index(str(report)))
                verify = ["report", "verify", "--project", "driver", "--require", command]
                result = execute(parse_args([*verify, *options]))
                self.assertEqual(result["status"], "PASS", result)
                self.assertEqual((result["head"], result["report"]), (self.head, str(report)))
                self.assertIn(f"HEAD  {self.head[:8]}", out.getvalue())
                self.assertIn("local changes excluded", out.getvalue())
                self.assertEqual(local(parse_args([*args, "--ref", "previous"])), 0)
                self.remote_run.assert_called_once()
                call = self.remote_run.call_args
                self.assertEqual(call.args[1], self.repo)
                self.assertEqual(call.kwargs["revision"], (self.reports.base, False))
                self.assertIn(f"Revision  previous  {self.reports.base[:8]}", out.getvalue())

    def test_report_folder_does_not_override_the_selected_revision(self):
        folder = self.save()
        git(self.repo, "branch", "topic", self.head)
        git(self.repo, "commit", "--allow-empty", "-qm", "advance HEAD")
        args = ["report", "verify", str(folder), "--repo", str(self.repo), "--json"]

        def verify(*flags):
            return execute(parse_args([*args, *flags]))

        self.assertEqual(verify()["status"], "FAIL")
        for ref in ("topic", "HEAD~1", self.head[:12]):
            with self.subTest(ref=ref):
                result = verify("--ref", ref, "--base", "HEAD~2", "--branch", "topic")
                self.assertEqual(result["status"], "PASS", result)
                self.assertEqual(result["head"], self.head)
        self.assertEqual(verify("--ref", "topic", "--base", "HEAD~1")["status"], "FAIL")
        git(self.repo, "branch", "-f", "topic", "HEAD")
        moved = verify("--ref", self.head, "--branch", "topic")
        self.assertIn("local branch moved", moved["errors"][0])

    def test_worktree_edits_are_visible_before_a_fresh_run(self):
        self.save()
        (self.repo / "local.c").touch()
        code, output = self.invoke("--reuse")
        self.assertEqual(code, 0)
        self.remote_run.assert_called_once()
        self.assertLess(output.index("includes local changes"), output.index("Local reports"))

    def test_implicit_check_cannot_reuse_a_pass_over_hidden_edits(self):
        full = self.save()
        git(self.repo, "update-index", "--assume-unchanged", "Makefile")
        (self.repo / "Makefile").write_text("hidden edit")
        with self.assertRaisesRegex(ValueError, "assume-unchanged"):
            self.invoke("--reuse")
        self.remote_run.assert_not_called()
        self.saved(0, full, "--ref", "HEAD")

    def update_settings(self, path, manifest):
        dump(path, manifest)
        summary = path.with_name("summary.json")
        data = json.loads(summary.read_bytes())
        dump(summary, {**data, "input_sha256": input_id(manifest), "host": manifest["host"]})

    def test_unversioned_pair_cannot_block_a_current_pass(self):
        old = self.save()
        for name in ("input.json", "summary.json"):
            path = old / name
            data = json.loads(path.read_bytes())
            for key in ("schema", "started_at_ns", "input_sha256"):
                data.pop(key, None)
            dump(path, data)
        self.fresh("--reuse")
        self.saved(0, self.save())

    def test_unversioned_report_cannot_supply_a_pass(self):
        path = self.save() / "input.json"
        manifest = json.loads(path.read_bytes())
        del manifest["schema"]
        dump(path, manifest)
        self.fresh("--reuse")

    def test_reuse_matches_only_the_selected_host_limits_and_guest(self):
        report = self.save()
        config = self.reports.config
        config.write_text(config.read_text() + '[hosts.other]\nssh="other"\n')
        self.saved(0, report, "--host", "lab")
        for args in (("--host", "other"), ("--cpu-quota", "400%"), ("--memory-max", "6G"),
                     ("--kunit-cpus", "4"), ("--kunit-memory-gib", "2"), ("--cpu-weight", "25")):
            with self.subTest(args=args):
                self.fresh("--reuse", *args)
        config.write_text(config.read_text().replace('ssh="vm"', 'ssh="new"'))
        self.fresh("--reuse")
        manifest = read_object(report / "input.json")
        manifest["options"]["systemd"]["CPUQuota"] = True
        with self.assertRaisesRegex(ValueError, "CPUQuota"):
            validate_manifest(manifest, self.project)

    def test_other_schema_cannot_supersede_a_current_result(self):
        current = self.save()
        old = self.save(failed="kernel")
        manifest = json.loads((old / "input.json").read_bytes())
        manifest["schema"] = SCHEMA - 1
        dump(old / "input.json", manifest)
        summary = json.loads((old / "summary.json").read_bytes())
        summary.update(schema=SCHEMA - 1, input_sha256=input_id(manifest))
        dump(old / "summary.json", summary)
        self.saved(0, current)

    def test_host_preparation_cannot_reorder_overlapping_runs(self):
        self.save()
        passed = self.save()
        failed = self.save(failed="kunit-run")
        for folder, start, rewritten in ((passed, 2, 5), (failed, 3, 4)):
            path = folder / "input.json"
            dump(path, {**json.loads(path.read_bytes()), "started_at_ns": 1_000_000 + start})
            stamp = 1_000_000 + rewritten
            os.utime(path, ns=(stamp, stamp))
        self.saved(1, failed)

    def test_guest_exit_alone_cannot_prove_a_kunit_failure(self):
        folder = self.save(failed="kunit-run")
        guest = folder / "kunit-run/guest"
        write_guest(guest)
        with self.assertRaisesRegex(ValueError, "guest verdict"):
            lookup(self.repo, self.root, self.head, "check", project=self.project)

    def test_failed_guest_requires_matching_counts_cases_and_ktap(self):
        guest = self.save(failed="kunit-run") / "kunit-run/guest"
        path = guest / "result.json"
        original = json.loads(path.read_bytes())
        for change in (dict(tests=[]), dict(counts=dict(original["counts"], failed=True)),
                       dict(counts=dict(original["counts"], failed=0))):
            dump(path, {**original, **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                lookup(self.repo, self.root, self.head, "check", project=self.project)
        dump(path, original)
        (guest / "ktap/pool.ktap").write_text("ok 1 pool\n")
        with self.assertRaisesRegex(ValueError, "KTAP"):
            lookup(self.repo, self.root, self.head, "check", project=self.project)

    def test_contradictory_stage_cannot_supply_a_saved_pass(self):
        report = self.save()
        path = report / "summary.json"
        original = path.read_bytes()
        for change in (dict(exit_code=1), dict(exit_code=None), dict(exit_code=False),
                       dict(warnings=1), dict(reason="timeout"),
                       dict(missing_artifacts=["kunit-build/console.log"])):
            with self.subTest(change=change):
                data = json.loads(original)
                build = next(s for s in data["stages"] if s["name"] == "kunit-build")
                build.update(change)
                dump(path, data)
                self.fresh("--reuse")

    def test_kunit_pass_requires_complete_consistent_suite_evidence(self):
        report = self.save()
        guest = report / "kunit-run/guest"
        path = guest / "result.json"
        original = json.loads(path.read_bytes())
        for change in (dict(tests=None), dict(suites=["other"]), dict(suite_count=2),
                       dict(suites=["pool", "pool"]), dict(test_status="FAIL")):
            with self.subTest(change=change):
                dump(path, {**original, **change})
                self.fresh("--reuse")
        for status in ("FAIL", "SKIP", "CRASH"):
            bad = json.loads(json.dumps(original))
            bad["tests"]["sub_groups"][0]["test_cases"][0]["status"] = status
            dump(path, bad)
            self.fresh("--reuse")
        dump(path, original)
        ktap = guest / "ktap/pool.ktap"
        ktap.write_text("KTAP version 1")
        self.fresh("--reuse")
        ktap.unlink()
        self.fresh("--reuse")

    def test_base_head_and_host_are_part_of_the_receipt(self):
        full = self.save()
        self.saved(0, full)
        self.fresh("--reuse", "--base", self.head)
        self.fresh("--fresh")
        self.assertIsNone(lookup(self.repo, self.root, self.head, "check",
                                 project=self.project, host="other"))
        settings = json.loads((full / "input.json").read_bytes())
        self.update_settings(full / "input.json", dict(settings, tree="e" * 40))
        self.fresh("--reuse")

    def rewrite(self, subject="regrouped"):
        previous = oid(self.repo)
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip()
        base = self.reports.base
        final = git(self.repo, "commit-tree", tree, "-p", base, "-m", subject).decode().strip()
        git(self.repo, "checkout", "-q", "--detach", final)
        git(self.repo, "branch", "-f", self.project.base_branch, base)
        record_rewrite(self.repo, base, previous, final, tree)
        return final

    def test_project_reports_are_shared_across_worktrees_and_custom_output_is_explicit(self):
        base = self.reports.base
        project = Path(os.environ["XDG_STATE_HOME"]) / "ori/projects/driver"
        self.assertEqual(report_directory(self.project, self.head), project / "check" / self.head)
        self.assertEqual(report_directory(self.project.for_osak(), self.head),
                         project / "osak" / self.head)
        custom = self.save()
        self.saved(0, custom)
        result = check_report(self.repo, custom, self.head, None, base=base, for_publication=True)
        self.assertEqual(result["report"], str(custom))
        self.assertFalse(project.parent.parent.exists())

        self.reports.root = project / "check" / self.head
        self.reports.root.mkdir(parents=True)
        report = self.save()
        linked = self.repo.parent / "linked"
        git(self.repo, "worktree", "add", "-q", "--detach", linked)
        result = check_report(linked, None, self.head, None, base=base)
        self.assertEqual(result["report"], str(report))
        self.assertFalse(registry.state_file().exists())

    def test_managed_output_claims_history_without_registering_a_checkout(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:org/driver.git")
        args = self.options()
        args.output = None
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local(args), 0)
        self.remote_run.assert_called_once()
        self.assertNotIn("driver", registry.load().projects)
        git(self.repo, "remote", "set-url", "origin", "git@github.com:other/driver.git")
        with self.assertRaisesRegex(ValueError, "another repository"):
            registry.register("driver", self.repo, "main")
        with self.assertRaisesRegex(ValueError, "another repository"):
            self.invoke("--output", str(report_directory(self.project, self.head)))
        self.remote_run.assert_not_called()
        self.fresh()
        external = self.save()
        self.saved(0, external)
        self.saved(0, self.save())
        result = check_report(self.repo, external, self.head, None, base=self.reports.base)
        self.assertEqual(result["report"], str(external))

    def test_owner_follows_pinned_history_then_registered_origin(self):
        from ori.project import sources

        git(self.repo, "branch", "stable", self.head)
        git(self.repo, "switch", "--orphan", "independent")
        git(self.repo, "commit", "--allow-empty", "-qm", "independent")
        registry.register("driver", self.repo, "stable")
        repos = sources.registry()
        self.assertEqual(sources.pin(repos, "driver")["base"], self.head)
        with self.assertRaisesRegex(ValueError, "another repository"):
            sources.pin(repos, "driver", "independent")
        git(self.repo, "switch", "stable")
        report = self.save()
        git(self.repo, "remote", "add", "origin", "git@github.com:org/driver.git")
        result = check_report(self.repo, report, self.head, None, base=self.reports.base)
        self.assertEqual(result["report"], str(report))
        registry.unbind("driver", self.repo)
        registry.register("driver", self.repo, "stable")
        git(self.repo, "remote", "set-url", "origin", "git@github.com:other/driver.git")
        with self.assertRaisesRegex(ValueError, "another repository"):
            registry.verify_owner("driver", self.repo)

    def test_rewrite_reuses_original_evidence_from_the_checked_sha_directory(self):
        self.reports.root = report_directory(self.project, self.head)
        self.reports.root.mkdir(parents=True)
        full = self.save()
        original = (full / "input.json").read_bytes()
        self.rewrite()
        final = self.rewrite("final subjects")
        output = self.saved(0, full)
        self.assertIn(self.head, output)
        self.assertIn(final, output)
        self.assertEqual((full / "input.json").read_bytes(), original)
        self.fresh("--fresh")
        self.fresh("--reuse", "--base", final)
        with patch("ori.check.history.runner_digest", return_value="changed"):
            self.fresh("--reuse")
        self.environment.return_value = "changed"
        self.fresh("--reuse")
        self.environment.return_value = "b" * 64
        (full / "lint/0.log").write_text("damaged")
        self.fresh("--reuse")

    def test_same_tree_needs_a_delivery_on_the_checked_base(self):
        self.save()
        final = self.rewrite()
        path = directory(self.repo) / f"{final}.json"
        record = read_object(path)
        path.unlink()
        self.fresh("--reuse")
        for change in (dict(base=self.head), dict(head=self.head), dict(original=final),
                       dict(tree="e" * 40), dict(original=self.reports.base)):
            with self.subTest(change=change):
                dump(path, {**record, **change})
                self.fresh("--reuse")
        dump(path, record)
        (self.repo / "Makefile").write_text("different")
        self.fresh("--reuse")
        git(self.repo, "commit", "-qam", "changed source")
        changed = oid(self.repo)
        record_rewrite(self.repo, self.reports.base, self.head, changed, record["tree"])
        self.fresh("--reuse")

    def test_only_pass_transfers_and_newer_attempts_on_either_tip_win(self):
        self.save(failed="kernel")
        final = self.rewrite()
        self.fresh("--reuse")
        self.saved(0, self.save())
        self.reports.head = final
        self.saved(1, self.save(failed="kernel"))
        self.saved(0, self.save())
        self.reports.head = self.head
        self.save(failed="userspace")
        self.fresh("--reuse")
        self.saved(0, self.save())
        pending = self.save()
        (pending / "summary.json").unlink()
        self.fresh("--reuse")

    def test_osak_rewrite_keeps_native_identity_and_selection(self):
        self.project = self.project.for_osak()
        selected = self.save(["smatch", "csa"])
        final = self.rewrite()
        output = self.saved(0, selected, "--only", "csa,smatch")
        self.assertIn(self.head, output)
        self.assertIn(final, output)
        self.fresh("--reuse", "--only", "smatch")
        self.fresh("--reuse")
        full = self.save()
        self.saved(0, full)
        self.save(["smatch"], failed="smatch")
        self.fresh("--reuse")
        self.saved(0, self.save())
        git(self.repo, "branch", "-f", self.project.base_branch, final)
        self.fresh("--reuse")

    def test_active_diagnostics_prevent_reuse_even_with_a_zero_exit(self):
        self.project = self.project.for_osak()
        self.save()

        def active(*args, **kwargs):
            data = read_response(*args, **kwargs)
            for run in data["runs"].values():
                run["diagnostics"]["occurrences"].update(active=1, total=1)
            return data

        with patch.object(analyzers.kit_reports, "verified", active):
            self.fresh("--reuse")

    def test_full_pass_requires_every_command_and_its_original_log(self):
        full = self.save()
        self.saved(0, full)
        path = full / "summary.json"
        original = json.loads(path.read_bytes())
        for change in (dict(command=["true"]), dict(result={"warnings": False}),
                       dict(result={}), dict(state="FAIL")):
            summary = json.loads(path.read_bytes())
            row = next(r for r in summary["stages"] if r["name"] == "kernel")
            row.update(change)
            dump(path, summary)
            self.fresh("--reuse")
            dump(path, original)
        (full / "userspace/console.log").write_text("warning: invalid")
        self.fresh("--reuse")

    def test_latest_failure_and_incomplete_attempt_prevent_stale_reuse(self):
        self.save()
        failed = self.save(failed="userspace")
        self.saved(1, failed)
        pending = self.save()
        (pending / "summary.json").unlink()
        self.fresh("--reuse")

    def test_osak_reuse_requires_the_same_kit_and_complete_export(self):
        self.project = self.project.for_osak()
        folder = self.save()
        self.saved(0, folder)
        with patch.object(analyzers, "analyzer_source", return_value=Source(KIT, "b", "b")):
            self.fresh("--reuse")
        for artifact in ("analyzer-build/export.json", "analyzer-build/compile_commands.json",
                         "csa/compiler-probe.json", "csa/invocation.tar.zst",
                         "cppcheck/shared.json"):
            with self.subTest(artifact=artifact):
                path = folder / artifact
                contents = path.read_bytes()
                path.unlink()
                self.fresh("--reuse")
                path.write_bytes(contents)
        self.saved(0, folder)

    def test_selected_scans_cannot_supply_a_full_pass(self):
        self.project = self.project.for_osak()
        self.save(["smatch"])
        self.fresh("--reuse")
        passed = self.save()
        self.saved(0, passed)
        self.save(["smatch"])
        self.saved(0, passed)
        failed = self.save(["smatch"], failed="smatch")
        self.saved(1, failed)

    def lookup(self, scope="check", **kwargs):
        return lookup(self.repo, self.reports.root, self.reports.head, scope,
                      project=self.project, **kwargs)

    def test_indivisible_plan_requires_all_stages(self):
        full = self.reports.save()
        self.assertEqual(self.lookup()["report"], str(full))
        for scope in ("kunit", "tests", "analyzers", "full"):
            with self.assertRaises(ValueError):
                self.lookup(scope)
        with self.assertRaises(ValueError):
            self.project.checks.plan("driver").resolve(["kunit"])
        receipt = read_object(full / "summary.json")
        receipt["stages"].pop()
        dump(full / "summary.json", receipt)
        with self.assertRaises(ValueError):
            self.lookup()

    def test_local_lint_cannot_certify_a_worker_plan(self):
        folder = self.reports.save()
        summary = read_object(folder / "summary.json")
        lint = next(row for row in summary["stages"] if row["name"] == "lint")
        lint["target"] = "local"
        dump(folder / "summary.json", summary)
        with self.assertRaisesRegex(ValueError, "stage host"):
            self.lookup()

    def test_latest_failed_guest_blocks_older_pass(self):
        self.reports.save()
        failed = self.reports.save(failed="kunit-run")
        self.assertEqual(self.lookup()["report"], str(failed))
        self.assertEqual(self.lookup()["status"], "FAIL")

    def test_interrupted_guest_cannot_supply_a_reusable_failure(self):
        folder = self.reports.save()
        summary = read_object(folder / "summary.json")
        guest = next(r for r in summary["stages"] if r["name"] == "kunit-run")
        guest.update(state="PASS", exit_code=137)
        run = self.project.checks.plan("driver").resolve(None)
        summary.update(outcome(run, summary["stages"], "check", []))
        dump(folder / "summary.json", summary)
        self.assertEqual(self.lookup()["status"], "INCOMPLETE")

    def test_failed_guest_cannot_outlive_its_build_evidence(self):
        failed = self.reports.save(failed="kunit-run")
        self.assertEqual(self.lookup()["status"], "FAIL")
        (failed / "kunit-build/console.log").unlink()
        with self.assertRaisesRegex(ValueError, "missing artifacts for kunit-build"):
            self.lookup()

    def test_collection_and_reuse_reject_the_same_damaged_evidence(self):
        for path, stage in (
            ("kunit-run/guest/ktap/pool.ktap", "kunit-run"),
            ("kunit-run/guest/result.json", "kunit-run"),
            ("lint/0.log", "lint"),
        ):
            with self.subTest(path=path):
                full = self.reports.save()
                (full / path).write_text("{}")
                with self.assertRaises((ValueError, KeyError)):
                    self.lookup()
                summary = read_object(full / "summary.json")
                verify_collected(self.repo, full, summary, project=self.project)
                lost = [r["name"] for r in summary["stages"] if r.get("evidence_lost")]
                self.assertEqual(lost, [stage])
