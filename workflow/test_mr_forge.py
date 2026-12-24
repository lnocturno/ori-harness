"""Check project selection before a remote call or a local review claim."""

import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import mr_monitor
import mr_publication
import ori_cli
from fixture_projects import FIXTURES, bind_fixture, fixture
from git_ops import git
from mr_forge import open_forge, projects
from mr_gitlab import GitLab
from test_mr_monitor import FakeGitLab


class BoundMRTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = self.root / "app"
        self.checkout.mkdir()
        (self.checkout / "Makefile").touch()
        git(self.root, "init", "-q")
        git(self.root, "update-index", "--add", "--cacheinfo", f"160000,{'1'*40},app/lib")
        self.adapter = self.enterContext(patch("mr_forge.GitLab"))

    def test_commands_require_a_bound_worktree_before_any_remote_access(self):
        db = self.root / "journal.db"

        def rejected(reason):
            argv = ["cmd", "--repo", str(self.checkout), "--database", str(db), "next"]
            with (patch.object(sys, "argv", argv),
                  patch.object(sys, "stderr", io.StringIO()) as stderr,
                  self.assertRaises(SystemExit) as result):
                mr_monitor.main()
            self.assertIn(reason, stderr.getvalue() + str(result.exception))
            self.assertFalse(db.exists())
            for args in (
                ["prepare"],
                ["publish", "--plan", "plan", "--title", "MR",
                 "--description-file", "message", "--report-dir", "folder"],
                ["verify", "--plan", "plan"],
            ):
                with patch.object(sys, "stdout", io.StringIO()) as out:
                    code = ori_cli.main(["mr", *args, "--repository", str(self.checkout), "--json"])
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
            open_forge(self.checkout, "publish")
        with patch.object(projects, "declared_project", return_value=replace(
            project, forge="other"
        )), self.assertRaisesRegex(ValueError, "unsupported MR forge"):
            open_forge(self.checkout, "review")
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
        argv = ["cmd", "--repo", str(self.checkout), "format-finding"]
        finding = dict(priority="high", body="Evidence")
        with (patch.object(sys, "argv", argv),
              patch.object(sys, "stdin", io.StringIO(json.dumps(finding))),
              patch.object(sys, "stdout", io.StringIO()) as out):
            mr_monitor.main()
        self.assertIn("Высокий приоритет", out.getvalue())
        self.adapter.assert_not_called()

    def test_invalid_guide_stops_before_claiming_work(self):
        bind_fixture(self.root, "app")
        db = self.root / "journal.db"
        argv = ["cmd", "--repo", str(self.checkout), "--database", str(db)]
        for args in (["next"], ["start", "1"], ["repeat", "1", "2"]):
            with (patch.object(sys, "argv", argv + args),
                  patch.object(sys, "stderr", io.StringIO()) as err,
                  patch.object(projects.Project, "guide", side_effect=ValueError("invalid guide")),
                  self.assertRaises(SystemExit)):
                mr_monitor.main()
            self.assertIn("invalid guide", err.getvalue())
            self.assertFalse(db.exists())

    def test_review_without_guide_still_accepts_one_kernel_assignment(self):
        bind_fixture(self.root, "app")
        api = FakeGitLab()
        self.adapter.return_value = api
        api.add(1)
        argv = ["cmd", "--repo", str(self.root), "--database", str(self.root / "shared.db")]

        def monitor(*args):
            with (patch.object(sys, "argv", [*argv, *args]),
                  patch.object(sys, "stdout", io.StringIO()) as out):
                mr_monitor.main()
            return json.loads(out.getvalue())

        with patch.object(projects.Project, "guide", return_value=None):
            claim = monitor("start", "1")
            self.assertTrue(claim["claimed"])
            self.assertNotIn("guide", claim)
            self.assertNotIn("guide", monitor("show", "1"))
        with patch("mr_passes.changed_files", return_value=[("shared.c", "shared.c")]):
            plan = monitor("plan-passes", "1", "kernel", "--token", claim["token"])
        self.assertEqual(plan["ready_roles"], ["code", "tests", "kernel"])
        self.assertEqual(plan["required"], ["code", "tests", "kernel", "series"])
        monitor("release", "1", claim["token"])
        disabled = replace(fixture("app"), kernel_review=False)
        with (patch.object(projects, "declared_project", return_value=disabled),
              patch.object(sys, "stderr", io.StringIO()) as err, self.assertRaises(SystemExit)):
            monitor("start", "1")
        self.assertIn("kernel review is disabled", err.getvalue())
        self.assertIn("kernel", monitor("start", "1")["ready_roles"])

    def test_same_iid_in_app_and_library_has_independent_claims_and_guides(self):
        state = self.root / "shared.db"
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
            with (patch("mr_gitlab.shutil.which", return_value="glab"),
                  patch.object(api, "get", side_effect=[{"id": project_id}, {"id": 8}])):
                GitLab.__init__(api, repo)
            api.add(1, target_branch=target)
            return api

        def monitor(api, *args):
            self.adapter.return_value = api
            argv = ["cmd", "--repo", str(api.repo), "--database", str(state), *args]
            with patch.object(sys, "argv", argv), patch.object(sys, "stdout", io.StringIO()) as out:
                mr_monitor.main()
            return json.loads(out.getvalue())

        app = client(self.root, "app", 11, "develop")
        lib_api = client(library, "lib", 12, "main")
        first = monitor(app, "start", "1")
        second = monitor(lib_api, "next", "--review-existing")
        self.assertTrue(first["claimed"] and second["claimed"])
        self.assertNotEqual(first["token"], second["token"])
        guide = str(FIXTURES / "app/review.md")
        self.assertEqual(first["guide"], guide)
        self.assertEqual(monitor(app, "show", "1")["guide"], guide)
        self.assertNotIn("guide", second)
        self.assertNotIn("guide", monitor(lib_api, "show", "1"))
        for api in (app, lib_api):
            self.assertFalse(monitor(api, "start", "1")["claimed"])
        with patch("mr_passes.changed_files", return_value=[("codec/x.c", "codec/x.c")]):
            plan = monitor(lib_api, "plan-passes", "1", "kernel", "--token", second["token"])
        self.assertEqual(plan["required"], ["code", "tests", "kernel", "series"])
        monitor(lib_api, "release", "1", second["token"])
        self.assertFalse(monitor(app, "start", "1")["claimed"])
        self.assertTrue(monitor(lib_api, "start", "1")["claimed"])

    def test_prepare_uses_project_base_unless_overridden(self):
        bind_fixture(self.root, "app")
        project = replace(fixture("app"), base_branch="trunk")
        for flags, target in (([], "trunk"), (["--target", "release"], "release")):
            argv = ["mr", "prepare", "--repository", str(self.checkout), "--json", *flags]
            with (patch.object(sys, "stdout", io.StringIO()) as out,
                  patch.object(projects, "declared_project", return_value=project),
                  patch.object(mr_publication, "prepare",
                               return_value={"target": target}) as prepare):
                self.assertEqual(ori_cli.main(argv), 0, out.getvalue())
            self.adapter.assert_called_with(self.root)
            prepare.assert_called_once_with(self.adapter.return_value, None, target, None)
            plan = json.loads(out.getvalue())
            self.assertEqual(plan["target"], target)
            self.assertEqual(Path(plan["guide"]), Path(__file__).resolve().parents[1]
                             / "workflow/fixtures/app/publish.md")
