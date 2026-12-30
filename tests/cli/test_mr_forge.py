"""Check project selection before a remote call or a local review claim."""

import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import ori.mr.publish as mr_publication
from ori import cli as ori_cli
from ori.common.git import git
from ori.mr.forge.bind import open_forge, projects
from ori.mr.forge.gitlab import GitLab
from tests.cli.test_mr_monitor import FakeGitLab
from tests.fixture_projects import FIXTURES, bind_fixture, fixture


class BoundMRTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", XDG_CACHE_HOME=str(self.root / "cache"),
                                     XDG_STATE_HOME=str(self.root / "state"),
                                     XDG_CONFIG_HOME=str(self.root)))
        self.checkout = self.root / "app"
        self.checkout.mkdir()
        (self.checkout / "Makefile").touch()
        git(self.root, "init", "-q")
        git(self.root, "update-index", "--add", "--cacheinfo", f"160000,{'1'*40},app/lib")
        self.adapter = self.enterContext(patch("ori.mr.forge.bind.GitLab"))

    def monitor(self, *args, repo=None, status="PASS"):
        group = "monitor" if args[0] in {"scan", "next", "release"} else "review"
        argv = ["mr", group, *args, "--repo", str(repo or self.checkout), "--json"]
        with patch.object(sys, "stdout", io.StringIO()) as out:
            code = ori_cli.main(argv)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], status, result)
        self.assertEqual(code, {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[status])
        return result

    def test_commands_require_a_bound_worktree_before_any_remote_access(self):
        def rejected(reason):
            self.assertIn(reason, self.monitor("next", status="FAIL")["errors"][0])
            self.assertFalse((self.root / "state/ori/projects/app/journal.sqlite3").exists())
            for args in (
                ["prepare"],
                ["submit", "--plan", "plan", "--title", "MR",
                 "--description-file", "message", "--report-dir", "folder"],
                ["verify", "--plan", "plan"],
            ):
                with patch.object(sys, "stdout", io.StringIO()) as out:
                    code = ori_cli.main(["mr", "publish", *args,
                                         "--repo", str(self.checkout), "--json"])
                self.assertEqual(code, 2)
                self.assertIn(reason, json.loads(out.getvalue())["errors"][0])
            self.adapter.assert_not_called()

        rejected("missing local harness.project")
        git(self.root, "config", "harness.project", "other")
        rejected("unknown harness.project")
        bind_fixture(self.root, "app")
        (self.checkout / "Makefile").unlink()
        rejected("app/Makefile")

    def test_capability_and_forge_have_no_fallback(self):
        bind_fixture(self.root, "app")
        project = fixture("app")
        with patch.object(projects, "declared_project", return_value=replace(
            project, capabilities=("review",)
        )), self.assertRaisesRegex(ValueError, "does not support publish"):
            open_forge(self.root, "publish")
        with patch.object(projects, "declared_project", return_value=replace(
            project, forge="other"
        )), self.assertRaisesRegex(ValueError, "unsupported MR forge"):
            open_forge(self.root, "review")
        self.adapter.assert_not_called()

    def test_review_options_require_review_and_a_boolean_kernel_flag(self):
        path = self.root / "project.toml"
        for capability, option in (("dev", "kernel = false"), ("review", 'kernel = "false"'),
                                   ("review", "kernal = false"), ("review", "kernel = 0"),
                                   ("review", 'language = "missing"'), ("review", "")):
            with self.subTest(capability=capability, option=option):
                path.write_text(f"""
[project]
name = "sample"
base_branch = "main"
forge = "gitlab"
capabilities = ["{capability}"]
[repository]
required_files = ["Makefile"]
required_submodules = []
[review]
{option}
""")
                with self.assertRaisesRegex(ValueError, "review"):
                    projects.Project.load(path)

    def test_draft_uses_the_bound_language_without_opening_a_remote_session(self):
        bind_fixture(self.root, "app")
        argv = ["mr", "review", "format-finding", "--repo", str(self.checkout)]
        finding = dict(priority="high", body="Evidence")
        with (patch.object(sys, "stdin", io.StringIO(json.dumps(finding))),
              patch.object(sys, "stdout", io.StringIO()) as out):
            self.assertEqual(ori_cli.main(argv), 0, out.getvalue())
        self.assertIn("Высокий приоритет", out.getvalue())
        draft = out.getvalue().rstrip()
        with (patch.object(sys, "stdin", io.StringIO(json.dumps(finding))),
              patch.object(sys, "stdout", io.StringIO()) as out):
            self.assertEqual(ori_cli.main([*argv, "--json"]), 0, out.getvalue())
        self.assertEqual(json.loads(out.getvalue()), {"status": "PASS", "body": draft})
        self.adapter.assert_not_called()

    def test_invalid_guide_stops_before_claiming_work(self):
        bind_fixture(self.root, "app")
        with patch.object(projects.Project, "guide", side_effect=ValueError("invalid guide")):
            for args in (["next"], ["start", "1"], ["repeat", "1", "2"]):
                self.assertIn("invalid guide", self.monitor(*args, status="FAIL")["errors"][0])
                self.assertFalse((self.root / "state/ori/projects/app/journal.sqlite3").exists())

    def test_resume_rechecks_kernel_review_policy(self):
        bind_fixture(self.root, "app")
        api = FakeGitLab()
        self.adapter.return_value = api
        api.add(1)
        monitor = self.monitor
        claim = monitor("start", "1")
        self.assertTrue(claim["claimed"])
        with patch("ori.mr.review.passes.changed_files", return_value=[("shared.c", "shared.c")]):
            plan = monitor("plan-passes", "1", "kernel", "--token", claim["token"])
        self.assertEqual(plan["ready_roles"], ["code", "tests", "kernel"])
        self.assertEqual(plan["required"], ["code", "tests", "kernel"])
        monitor("release", "1", claim["token"])
        disabled = replace(fixture("app"), kernel_review=False)
        with patch.object(projects, "declared_project", return_value=disabled):
            error = monitor("start", "1", status="FAIL")
        self.assertIn("kernel review is disabled", error["errors"][0])
        self.assertIn("kernel", monitor("start", "1")["ready_roles"])

    def test_same_iid_in_app_and_library_has_independent_claims_and_guides(self):
        library = self.root / "standalone"
        git(self.root, "init", "-q", str(library))
        for marker in fixture("lib").required_files:
            path = library / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

        def client(repo, name, project_id, target):
            bind_fixture(repo, name)
            git(repo, "remote", "add", "origin", f"https://gitlab.test/team/{name}.git")
            api = FakeGitLab()
            with (patch("ori.mr.forge.gitlab.shutil.which", return_value="glab"),
                  patch.object(api, "get", side_effect=[{"id": project_id}, {"id": 8}])):
                GitLab.__init__(api, repo)
            api.add(1, target_branch=target)
            return api

        def monitor(api, *args):
            self.adapter.return_value = api
            return self.monitor(*args, repo=api.repo)

        app = client(self.root, "app", 11, "develop")
        lib_api = client(library, "lib", 12, "main")
        first = monitor(app, "start", "1")
        second = monitor(lib_api, "next", "--review-existing")
        self.assertTrue(first["claimed"] and second["claimed"])
        self.assertNotIn("coordinator_guide", first)
        self.assertNotEqual(first["token"], second["token"])
        guide = str(FIXTURES / "app/review.md")
        self.assertEqual(first["guide"], guide)
        self.assertEqual(monitor(app, "show", "1")["guide"], guide)
        config = self.root / "ori-harness/execution.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text('[fix]\nexecutor = "other"\n')
        snapshot = monitor(app, "show", "1")
        config.unlink()
        self.assertEqual(snapshot["guide"], guide)
        self.assertIn("ci", snapshot)
        self.assertNotIn("reviewer", snapshot)
        self.assertIn("[fix] requires executor", snapshot["reviewer_error"])
        library_guide = str(FIXTURES / "lib/review.md")
        self.assertEqual(second["guide"], library_guide)
        self.assertEqual(monitor(lib_api, "show", "1")["guide"], library_guide)
        for api in (app, lib_api):
            self.assertFalse(monitor(api, "start", "1")["claimed"])
        with patch("ori.mr.review.passes.changed_files", return_value=[("codec/x.c", "codec/x.c")]):
            plan = monitor(lib_api, "plan-passes", "1", "kernel", "--token", second["token"])
        self.assertEqual(plan["required"], ["code", "tests", "kernel"])
        monitor(lib_api, "release", "1", second["token"])
        self.assertFalse(monitor(app, "start", "1")["claimed"])
        self.assertTrue(monitor(lib_api, "start", "1")["claimed"])

    def test_prepare_uses_project_base_unless_overridden(self):
        bind_fixture(self.root, "app")
        project = replace(fixture("app"), base_branch="trunk")
        for flags, target, source, topic in (
            ([], "trunk", None, None),
            (["--target", "release"], "release", None, None),
            (["--source", "feature", "--autofix-topic", "fix"], "trunk", "feature", "fix"),
        ):
            argv = ["mr", "publish", "prepare",
                    "--repo", str(self.checkout), "--json", *flags]
            with (patch.object(sys, "stdout", io.StringIO()) as out,
                  patch.object(projects, "declared_project", return_value=project),
                  patch.object(mr_publication, "prepare",
                               return_value={"target": target}) as prepare):
                self.assertEqual(ori_cli.main(argv), 0, out.getvalue())
            self.adapter.assert_called_with(self.root, inventory=False)
            prepare.assert_called_once_with(self.adapter.return_value, "app", source, target,
                                            None, topic=topic)
            plan = json.loads(out.getvalue())
            self.assertEqual(plan["target"], target)
            self.assertEqual(Path(plan["guide"]), Path(__file__).resolve().parents[2]
                             / "tests/fixtures/app/publish.md")
