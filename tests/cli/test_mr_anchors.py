"""Verify GitLab placement against version-specific hunks without posting."""

import subprocess
import unittest
from unittest.mock import Mock, patch

from ori.mr.forge.gitlab import GitLab
from ori.mr.review.findings import render_thread
from ori.mr.review.messages import Messages


class QuotePlacementTest(unittest.TestCase):
    def setUp(self):
        self.refs = dict(id=17, base_commit_sha="b", start_commit_sha="s", head_commit_sha="h")
        self.header = dict(old_path="old.h", new_path="new.h", diff="@@ -1 +1 @@\n-a\n+b\n")
        self.code = dict(old_path="code.c", new_path="code.c", diff=(
            "@@ -7,3 +7,3 @@\n context\n-old\n+new\n tail\n"
            "@@ -24 +24 @@\n-old again\n+new\n\\ No newline at end of file\n"
        ))
        self.version = {**self.refs, "real_size": "2", "diffs": [self.header, self.code]}
        self.api = object.__new__(GitLab)
        self.api.mrs, self.api.repo = "projects/1/merge_requests", "checkout"
        self.api.get = Mock(return_value=self.version)
        self.read = self.enterContext(patch("ori.mr.review.anchors.subprocess.check_output"))
        self.read.return_value = b"\n" * 6 + b"context\r\nnew\r\ntail"

    def render(self, path, quote, **fields):
        version = dict(id=17, base="b", start="s", head="h")
        return render_thread(self.api, Messages("ru"), 1, 17, {
            "finding": {"priority": "medium", "body": "Explanation"},
            "anchor": {"path": path, "quote": quote, **fields},
        }, expected=version)

    def test_sides_context_multiline_and_renamed_paths(self):
        pos = self.render("code.c", "context\nnew")["position"]
        self.assertEqual(pos["new_line"], 8)
        self.assertNotIn("old_line", pos)
        pos = self.render("code.c", "tail")["position"]
        self.assertEqual((pos["old_line"], pos["new_line"]), (9, 9))
        self.assertEqual(self.read.call_args.args[0][-1], "h:code.c")
        self.read.return_value = b"a\n"
        pos = self.render("old.h", "a", side="old")["position"]
        self.assertEqual(self.read.call_args.args[0][-1], "b:old.h")
        self.assertEqual((pos["old_path"], pos["new_path"], pos["old_line"]), ("old.h", "new.h", 1))
        self.assertNotIn("new_line", pos)

    def test_quote_must_be_unique_at_the_pinned_line_in_the_whole_file(self):
        for blob in (b"\n" * 8 + b"tail\nother\ntail\n", b"tail\n", b"detail\n"):
            self.read.return_value = blob
            draft = self.render("code.c", "tail", symbol="finish")
            self.assertNotIn("position", draft)
            self.assertIn("<code>finish</code>", draft["body"])
        self.read.side_effect = subprocess.CalledProcessError(1, ["git"])
        self.assertNotIn("position", self.render("code.c", "tail"))

    def test_general_thread_keeps_location_for_ambiguous_or_missing_quotes(self):
        for path, snippet in (("code.c", "new"), ("code.c", "tail\nnew"), ("absent.c", "tail")):
            with self.subTest(path=path, quote=snippet):
                result = self.render(path, snippet, symbol="verify")
                self.assertNotIn("position", result)
                self.assertIn(f"<code>{path}</code> · <code>verify</code>", result["body"])

    def test_unique_quote_in_another_file_preserves_requested_location(self):
        result = self.render("new.h", "tail", symbol="read_block")
        self.assertNotIn("position", result)
        self.assertIn("<code>new.h</code> · <code>read_block</code>", result["body"])

    def test_historical_preview_uses_only_the_requested_diff(self):
        result = render_thread(self.api, Messages("ru"), 1, "17", {
            "finding": {"priority": "medium", "body": "Evidence"},
            "anchor": {"path": "code.c", "quote": "tail"},
        })
        self.api.get.assert_called_once_with("projects/1/merge_requests/1/versions/17")
        self.assertEqual(result["position"], dict(old_path="code.c", new_path="code.c",
                                                  old_line=9, new_line=9, base="b", head="h"))

    def test_missing_hunks_and_absent_sides_never_place_an_inline_note(self):
        for flag in ("too_large", "collapsed", "deleted_file"):
            with self.subTest(flag=flag):
                self.version["diffs"] = [dict(self.code, **{flag: True})]
                self.assertNotIn("position", self.render("code.c", "tail"))
        self.read.assert_not_called()

    def test_mismatched_pin_fails_before_publication(self):
        for field in ("base_commit_sha", "start_commit_sha", "head_commit_sha"):
            with self.subTest(field=field), patch.dict(self.version, {field: "other"}):
                with self.assertRaisesRegex(ValueError, "pinned diff"):
                    self.render("new.h", "b")
        self.read.assert_not_called()
