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


class LocalStorage(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.home / "cache"),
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
