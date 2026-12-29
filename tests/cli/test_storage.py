"""Measure only managed stores, without relying on a configured project or host."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ori import cli
from ori.host import history
from ori.investigation import workspace
from ori.journal import query, stats
from ori.mr import state
from ori.project import registry
from ori.storage import paths


class LocalStorage(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.home / "cache"),
                                     XDG_CONFIG_HOME=str(self.home / "config"),
                                     XDG_STATE_HOME=str(self.home)))

    def inspect(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["storage", *args, "--json"]), code, out.getvalue())
        return json.loads(out.getvalue())

    def test_empty_state_stays_empty_and_sqlite_sidecars_count(self):
        self.assertEqual(self.inspect()["bytes"], 0)
        self.assertEqual(list(self.home.iterdir()), [])
        db = self.home / "ori/registry.sqlite3"
        db.parent.mkdir()
        wal = db.with_name(db.name + "-wal")
        for path in (db, wal):
            path.write_bytes(b"fixture")
        result = self.inspect("--paths")
        self.assertEqual(result["bytes"], (db.stat().st_blocks + wal.stat().st_blocks) * 512)
        self.assertEqual({str(db), str(wal)}, {item["path"] for item in result["shared"]["paths"]})

    def test_registry_and_dispatcher_preview_leave_no_state(self):
        self.assertEqual(registry.load().projects, {})
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["mr", "dispatcher", "plan", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["launch"], [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_skip_inventory_below_a_linked_cache_root(self):
        target = self.home / "other"
        (target / "cache/projects/app").mkdir(parents=True)
        (self.home / "cache").mkdir()
        (self.home / "cache/ori").symlink_to(target)
        self.assertEqual(list(paths.projects(cached=True)), [])

    def test_coincident_roots_keep_disposable_cache_separate(self):
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.home)):
            inventory = paths.inventory("one").parent
            self.assertFalse(paths.project("one").is_relative_to(inventory))
            self.assertFalse(inventory.is_relative_to(paths.project("one")))

    def test_inventory_filter_measures_only_the_selected_cache_and_side_files(self):
        cache = self.home / "cache/ori/cache/projects"
        for name in ("one", "two"):
            folder = cache / name
            folder.mkdir(parents=True)
            (folder / "inventory.sqlite3").write_bytes(b"fixture")
        (cache / "link").symlink_to(cache / "one")
        db = cache / "one/inventory.sqlite3"
        wal = db.with_suffix(".sqlite3-wal")
        wal.write_bytes(b"fixture")
        self.assertEqual(len(self.inspect()["projects"]), 2)
        result = self.inspect("--project", "one", "--paths")
        row, = result["projects"]
        self.assertEqual({str(db), str(wal)}, {item["path"] for item in row["paths"]})
        self.assertEqual(row["cache"], result["bytes"])
        self.assertEqual(result["bytes"], (db.stat().st_blocks + wal.stat().st_blocks) * 512)
        self.assertFalse((self.home / "ori").exists())

    def test_unique_blocks_in_current_run_folders_and_project_filter(self):
        def run(root, name):
            folder = self.home / "ori/projects" / name / root / ("b" * 40) / "20261229-123456-run"
            folder.mkdir(parents=True)
            return folder

        folder = run("check", "one")
        packs = folder / "repair-packs"
        packs.mkdir()
        pack = packs / "local.pack"
        pack.write_bytes(b"123")
        (folder / "copy").hardlink_to(pack)
        (folder / "link").symlink_to(self.home)
        (folder.parents[2] / folder.name).mkdir()
        (folder.parents[1] / ("c" * 40)).symlink_to(folder.parent)
        (folder.parent / "backup").mkdir()
        osak = run("osak", "two")
        report = osak / "report.txt"
        report.write_text("OSA-K")
        rows = {r["project"]: r for r in self.inspect()["projects"]}
        self.assertEqual(set(rows), {"one", "two"})
        self.assertEqual(rows["two"]["osak"],
                         sum(p.stat().st_blocks * 512 for p in (osak, report)))
        self.assertEqual(rows["two"]["check"], 0)
        result = self.inspect("--project", "one")
        row, = result["projects"]
        self.assertEqual(row["check"], result["bytes"])
        self.assertEqual(row["osak"], 0)
        self.assertEqual(result["bytes"], sum(p.stat().st_blocks for p in (folder, packs, pack))
                         * 512)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["storage"]), 0)
        self.assertIn("OSA-K", out.getvalue())

    def test_journal_inventory_includes_only_existing_project_databases(self):
        for name in ("app", "other"):
            directory = self.home / "ori/projects" / name
            directory.mkdir(parents=True)
            (directory / "journal.sqlite3").write_bytes(b"fixture")
        self.assertEqual(self.inspect("--project", "unknown")["projects"], [])
        row, = self.inspect("--project", "app", "--paths")["projects"]
        item, = row["paths"]
        self.assertEqual(Path(item["path"]), self.home / "ori/projects/app/journal.sqlite3")
        self.assertGreater(row["journal"], 0)

    def test_shared_locks_and_project_review_workspaces(self):
        with state.reader("app") as db:
            self.assertIsNone(state.ReviewJournal(db, "forge").lock_dir)
        with state.writer("app") as db:
            locks = state.ReviewJournal(db, "forge").lock_dir
        locks.mkdir(parents=True)
        (locks / "input").write_text("shared")
        for name in ("app", "lib"):
            root = self.home / "ori/projects" / name / "review-tasks"
            root.mkdir(parents=True)
            (root / "input").write_text("private")
        shared, = self.inspect("--paths")["shared"]["paths"]
        self.assertEqual(Path(shared["path"]), locks)
        app, = self.inspect("--project", "app", "--paths")["projects"]
        items = [Path(row["path"]) for row in app["paths"]]
        self.assertEqual({item.name for item in items}, {"journal.sqlite3", "review-tasks"})
        self.assertTrue(all(item.parent.name == "app" for item in items))

    def test_shared_review_locks_and_project_assignments_are_counted_separately(self):
        locks = self.home / "ori/mr-locks"
        projects = self.home / "ori/projects"
        for root in (locks, projects / "app/review-tasks", projects / "lib/review-tasks"):
            root.mkdir(parents=True)
            (root / "input").write_text("private")

        def size(root):
            return sum(p.stat().st_blocks * 512 for p in (root, root / "input"))

        result = self.inspect("--paths")
        shared, = result["shared"]["paths"]
        self.assertEqual(Path(shared["path"]), locks)
        self.assertEqual(result["shared"]["bytes"], size(locks))
        rows = {r["project"]: r["bytes"] for r in result["projects"]}
        expected = {p: size(projects / p / "review-tasks") for p in ("app", "lib")}
        self.assertEqual(rows, expected)
        self.assertEqual(result["bytes"], sum(expected.values()) + size(locks))
        row, = self.inspect("--project", "app", "--paths")["projects"]
        item, = row["paths"]
        self.assertEqual(row["runs"], row["bytes"])
        self.assertEqual(Path(item["path"]), self.home / "ori/projects/app/review-tasks")

    def test_unreadable_project_or_report_root_does_not_hide_healthy_siblings(self):
        projects = self.home / "ori/projects"
        bad = projects / "app"
        bad.mkdir(parents=True)
        cache = self.home / "cache/ori/cache/projects/app/inventory.sqlite3"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"cache")
        run = projects / "lib/check" / ("b" * 40) / "20261229-123456-run"
        run.mkdir(parents=True)
        telemetry = run / "telemetry.json"
        telemetry.write_text("{}")
        journal = projects / "lib/journal.sqlite3"
        journal.write_bytes(b"fixture")
        audit = projects / "lib/runs/audit/current"
        audit.mkdir(parents=True)
        (audit / "run.json").write_text("{}")
        lstat = Path.lstat

        def guarded(path):
            if path == denied:
                raise PermissionError(f"Access denied to {path}")
            return lstat(path)

        for denied in (bad, bad / "check"):
            with self.subTest(path=denied), patch.object(Path, "lstat", guarded):
                self.assertEqual(list(history.folders()), [telemetry])
                self.assertEqual(workspace.locate("current"), audit)
                if denied == bad:
                    with redirect_stderr(io.StringIO()) as error:
                        self.assertEqual(cli.main(["audit", "status"]), 1)
                    self.assertIn(f"Access denied to {bad}", error.getvalue())
                    with self.assertRaises(PermissionError):
                        query.scopes(None, [])
                    with self.assertRaises(PermissionError):
                        stats.status(None)
                result = self.inspect(code=2)
                self.assertEqual(result["status"], "INCOMPLETE")
                self.assertIn(str(denied), result["errors"][0])
                rows = {r["project"]: r for r in result["projects"]}
                self.assertIsNone(rows["app"]["bytes"])
                self.assertIsNone(rows["app"]["check"])
                self.assertEqual(rows["app"]["journal"], None if denied == bad else 0)
                self.assertEqual(rows["app"]["cache"], cache.stat().st_blocks * 512)
                self.assertEqual(rows["lib"]["journal"], journal.stat().st_blocks * 512)
                self.assertIsNotNone(rows["lib"]["bytes"])

    def test_project_filter_includes_its_run_files_and_journal(self):
        for name in ("app", "other"):
            directory = self.home / "ori/projects" / name
            folder = directory / "runs/audit/abc"
            folder.mkdir(parents=True)
            (folder / "run.json").write_text("{}")
            (directory / "journal.sqlite3").write_bytes(b"fixture")
        row, = self.inspect("--project", "app", "--paths")["projects"]
        paths = {Path(item["path"]) for item in row["paths"]}
        app = self.home / "ori/projects/app"
        self.assertEqual(paths, {app / "journal.sqlite3", app / "runs"})

    def test_summary_combines_state_and_cache_without_opening_databases(self):
        state = self.home / "ori"
        app = state / "projects/zeta"
        cache = self.home / "cache/ori/cache/projects/zeta/inventory.sqlite3"
        cache.parent.mkdir(parents=True)
        app.mkdir(parents=True)
        shared = [state / "registry.sqlite3", state / "dispatcher.sqlite3"]
        journal = [app / ("journal.sqlite3" + ext) for ext in ("", "-shm", "-journal")]
        for file in [*shared, *journal, cache]:
            file.write_bytes(b"fixture")
        for name in ("beta", "alpha"):
            directory = state / "projects" / name
            directory.mkdir()
            (directory / "journal.sqlite3").write_bytes(b"item")
        (app / "runs").mkdir()
        (app / "runs/copy").hardlink_to(journal[0])
        (app / "journal.sqlite3-wal").symlink_to(shared[0])
        (state / "delegate").mkdir()
        with patch("sqlite3.connect", side_effect=AssertionError):
            result = self.inspect()
            selected = self.inspect("--project", "zeta")
        self.assertNotIn(str(self.home), json.dumps(result))
        self.assertEqual([r["project"] for r in result["projects"]], ["zeta", "alpha", "beta"])
        first = result["projects"][0]
        self.assertEqual(first["journal"], sum(p.stat().st_blocks * 512 for p in journal))
        self.assertEqual(first["cache"], cache.stat().st_blocks * 512)
        self.assertEqual(first["runs"], (app / "runs").stat().st_blocks * 512)
        self.assertEqual(first["bytes"], first["journal"] + first["cache"] + first["runs"])
        common = sum(p.stat().st_blocks * 512 for p in [*shared, state / "delegate"])
        self.assertEqual(result["shared"]["bytes"], common)
        self.assertEqual(result["bytes"], common + sum(r["bytes"] for r in result["projects"]))
        self.assertNotIn("shared", selected)
        self.assertEqual(selected["projects"], [first])
        self.assertEqual(selected["bytes"], first["bytes"])

    def test_inaccessible_runs_do_not_hide_other_stores_or_affect_filtered_reads(self):
        projects = self.home / "ori/projects"
        denied = projects / "app/check"
        denied.mkdir(parents=True)
        (denied.parent / "journal.sqlite3").write_bytes(b"item")
        (projects / "lib/runs").mkdir(parents=True)
        iterdir = Path.iterdir

        def guarded(path):
            if path == denied:
                raise PermissionError(f"Access denied to {path}")
            return iterdir(path)

        with patch.object(Path, "iterdir", guarded):
            result = self.inspect("--paths", code=2)
            self.assertEqual(self.inspect("--project", "lib")["status"], "PASS")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn(str(denied), result["errors"][0])
        self.assertIsNone(result["bytes"])
        lib, app = result["projects"]
        self.assertEqual(lib["project"], "lib")
        self.assertIsNone(app["check"])
        self.assertIsNone(app["bytes"])
        self.assertGreater(app["journal"], 0)

        denied = self.home / "cache/ori/cache/projects"
        denied.mkdir(parents=True)
        with patch.object(Path, "iterdir", guarded):
            result = self.inspect(code=2)
        rows = {r["project"]: r for r in result["projects"]}
        self.assertEqual(set(rows), {"app", "lib"})
        journal = projects / "app/journal.sqlite3"
        self.assertEqual(rows["app"]["journal"], journal.stat().st_blocks * 512)
        self.assertEqual(rows["lib"]["runs"], (projects / "lib/runs").stat().st_blocks * 512)
        for row in result["projects"]:
            self.assertIsNone(row["cache"])
            self.assertIsNone(row["bytes"])

    def test_storage_never_follows_managed_root_links(self):
        target = self.home / "outside"
        target.mkdir()
        (target / "registry.sqlite3").write_bytes(b"fixture")
        (target / "projects/app/runs").mkdir(parents=True)
        inventory = target / "cache/projects/app/inventory.sqlite3"
        inventory.parent.mkdir(parents=True)
        inventory.write_bytes(b"fixture")
        (self.home / "ori").symlink_to(target)
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.home)):
            self.assertEqual(self.inspect("--project", "app", "--paths")["projects"], [])
        self.assertEqual(self.inspect()["bytes"], 0)
        self.assertEqual(self.inspect("--project", "app")["projects"], [])
        self.assertEqual(self.inspect("--project", "../outside", code=1)["status"], "FAIL")

    def test_paths_are_opt_in_and_narrow_terminals_keep_the_breakdown(self):
        folder = self.home / "ori/projects/app"
        folder.mkdir(parents=True)
        (folder / "journal.sqlite3").write_bytes(b"item")

        def render(*args, width=100):
            output = io.StringIO()
            output.isatty = lambda: True
            with (redirect_stdout(output), patch.dict(os.environ, TERM="xterm", NO_COLOR="1",
                                                      COLUMNS=str(width))):
                self.assertEqual(cli.main(["storage", *args]), 0)
            return output.getvalue()

        wide = render()
        self.assertRegex(wide, r"Project\s+Journal\s+Runs\s+Check\s+OSA-K\s+Cache\s+Total")
        self.assertNotIn("journal.sqlite3", wide)
        self.assertIn("journal.sqlite3", render("--paths"))
        narrow = render(width=30)
        self.assertLessEqual(max(map(len, narrow.splitlines())), 30)
        for label in ("app", "Journal", "Shared", "Total"):
            self.assertIn(label, narrow)
        self.assertNotIn("Shared", render("--project", "app"))
