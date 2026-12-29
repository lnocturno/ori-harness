"""Measure only managed stores, without relying on a configured project or host."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ori import cli
from ori.mr import state
from ori.project import registry
from ori.storage import paths


class LocalStorage(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.home / "cache"),
                                     XDG_CONFIG_HOME=str(self.home / "config"),
                                     XDG_STATE_HOME=str(self.home)))

    def inspect(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["storage", *args, "--json"]), 0)
        return json.loads(out.getvalue())

    def test_empty_state_stays_empty_and_sqlite_sidecars_count(self):
        self.assertEqual(self.inspect()["bytes"], 0)
        self.assertEqual(list(self.home.iterdir()), [])
        db = self.home / "ori/registry.sqlite3"
        db.parent.mkdir()
        wal = db.with_name(db.name + "-wal")
        for path in (db, wal):
            path.write_bytes(b"fixture")
        result = self.inspect()
        self.assertEqual(result["bytes"], (db.stat().st_blocks + wal.stat().st_blocks) * 512)
        self.assertIn(str(db), [item["path"] for item in result["stores"]])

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
        self.assertEqual(len([s for s in self.inspect()["stores"] if s["group"] == "Cache"]), 2)
        result = self.inspect("--project", "one")
        row, = result["stores"]
        self.assertEqual(row["path"], str(db))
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
        run("osak", "two")
        self.assertEqual(len(self.inspect()["reports"]), 2)
        result = self.inspect("--project", "one")
        report, = result["reports"]
        self.assertEqual((report["runs"], report["repair_packs"]), (1, 1))
        self.assertEqual(result["stores"], [])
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
        self.assertEqual(self.inspect("--project", "unknown")["stores"], [])
        item, = self.inspect("--project", "app")["stores"]
        self.assertEqual(Path(item["path"]), self.home / "ori/projects/app/journal.sqlite3")
        self.assertGreater(item["bytes"], 0)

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
        items = [Path(row["path"]) for row in self.inspect()["stores"]]
        self.assertEqual(items.count(locks), 1)
        items = self.inspect("--project", "app")["stores"]
        self.assertEqual({Path(item["path"]).name for item in items},
                         {"journal.sqlite3", "review-tasks"})
        self.assertTrue(all(Path(item["path"]).parent.name == "app" for item in items))

    def test_project_filter_includes_its_run_files_and_journal(self):
        for name in ("app", "other"):
            directory = self.home / "ori/projects" / name
            folder = directory / "runs/audit/abc"
            folder.mkdir(parents=True)
            (folder / "run.json").write_text("{}")
            (directory / "journal.sqlite3").write_bytes(b"fixture")
        paths = {Path(row["path"]) for row in self.inspect("--project", "app")["stores"]}
        app = self.home / "ori/projects/app"
        self.assertEqual(paths, {app / "journal.sqlite3", app / "runs"})
