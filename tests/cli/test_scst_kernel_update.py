"""Offline publication data for the SCST nightly inventory reader."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import chdir
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

from ori.common.git import git

SCRIPT = Path(__file__).resolve().parents[2] / "projects/scst/skills/ori-scst-kernel-update/scripts"
spec = spec_from_file_location("upstream_candidates", SCRIPT / "upstream_candidates.py")
reader = module_from_spec(spec)
spec.loader.exec_module(reader)


def index(*versions):
    return "".join(f'<a href="linux-{version}.tar.xz">source</a>' for version in versions)


def feed(*versions):
    return json.dumps(dict(releases=[dict(version=v) for v in versions]))


class KernelInventoryTest(unittest.TestCase):
    def setUp(self):
        self.sources = {
            reader.FEED: feed("6.12.11", "6.14", "6.15-rc1", "next-20260101"),
            reader.ARCHIVE.format(5): index("5.4.99", "5.4.101", "5.3.10"),
            reader.ARCHIVE.format(6): index("6.12.9", "6.12.10", "6.14", "6.15-rc1"),
        }
        self.enterContext(patch.object(reader, "fetch", side_effect=self.sources.__getitem__))

    def test_pinned_input_preserves_local_edits_and_skips_distribution_entries(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            root = Path(tmp)
            git(root, "init", "-q")
            config = root / reader.CONFIG
            config.parent.mkdir(parents=True)
            config.write_text('ABT_KERNELS="  \\\n6.12.9-4-u \\\n5.4.99-f-p \\\n'
                              '5.4.17-2136.el8uek^UEK^8 \\\n"\n')
            git(root, "add", reader.CONFIG)
            git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "-qm", "nightly inventory")
            pin = git(root, "rev-parse", "HEAD").stdout.strip()
            config.write_text('ABT_KERNELS="$(exit 1)"')
            with (patch.object(sys, "argv", ["reader", pin]),
                  patch.object(sys, "stdout", io.StringIO()) as out):
                reader.main()
            result = json.loads(out.getvalue())
            self.assertEqual(config.read_text(), 'ABT_KERNELS="$(exit 1)"')
        self.assertEqual((result["commit"], result["checked_series"]), (pin, 2))
        current, retired = result["updates"]
        self.assertEqual(current["version"], "6.12.11")
        self.assertEqual(current["archive_version"], "6.12.10")
        self.assertEqual((retired["previous"], retired["version"]), ("5.4.99", "5.4.101"))
        self.assertIsNone(retired["feed_version"])
        self.assertEqual([x["version"] for x in result["new_series_for_review"]], ["6.14"])

    def test_archive_can_lead_the_feed_and_never_introduces_unlisted_series(self):
        self.sources[reader.FEED] = feed("6.12.9")
        report = reader.candidates({"6.12": "6.12.9"})
        self.assertEqual(report["updates"][0]["version"], "6.12.10")
        self.assertFalse(report["new_series_for_review"])
        self.assertFalse(reader.candidates({"6.12": "6.12.10"})["updates"])

    def test_ambiguous_or_dynamic_inputs_are_rejected(self):
        for config in ('ABT_KERNELS="$V"', 'ABT_KERNELS="6.1-rc1"', 'ABT_KERNELS="5.1 5.1.2"',
                       'ABT_KERNELS="6.12"\nABT_KERNELS+=" 6.14"', 'ABT_KERNELS="6.12^Rocky"',
                       'ABT_KERNELS="6.12-nc"', 'ABT_KERNELS="6.12"\nABT_KERNELS="6.13"'):
            with self.subTest(config=config), self.assertRaises(ValueError):
                reader.configured(config)

    def test_unavailable_or_stale_sources_cannot_report_success(self):
        for current in ("6.12.12", "6.9"):
            with self.subTest(current=current), self.assertRaises(ValueError):
                reader.candidates({reader.series(current): current})
        for invalid in ("", index("6.10-rc1"), index("5.12.1")):
            self.sources[reader.ARCHIVE.format(6)] = invalid
            with self.subTest(index=invalid), self.assertRaisesRegex(ValueError, "archive"):
                reader.candidates({"6.12": "6.12.9"})
        self.sources[reader.FEED] = feed("6.15-rc1")
        with self.assertRaisesRegex(ValueError, "no final releases"):
            reader.candidates({"6.12": "6.12.9"})
        with (patch.object(reader, "fetch", side_effect=TimeoutError),
              self.assertRaises(TimeoutError)):
            reader.candidates({"6.12": "6.12.9"})
