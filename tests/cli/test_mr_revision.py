"""Run two published MR versions through the monitor CLI and a local GitLab fixture."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import ori.mr.review.passes as mr_passes
from ori.mr.review import planner, revision, tasks

TESTS = Path(__file__).resolve().parents[1]
FIXTURE = TESTS / "evals/mr_review/two_versions.py"
MR = "projects/7/merge_requests/1"
MR_CLI = [sys.executable, "-B", TESTS.parent / "bin/ori", "mr"]


class TwoVersionReview(unittest.TestCase):
    def test_subdirectory_does_not_limit_review_coverage(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subdir = root / "app"
        subdir.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Reviewer", "-c", "user.email=review@example.org",
                 *args], cwd=root, text=True,
            ).strip()

        git("init", "-q")
        git("config", "diff.relative", "true")
        git("commit", "--allow-empty", "-qm", "Base")
        base = git("rev-parse", "HEAD")
        (root / "README.md").write_text("outside")
        (subdir / "module.c").write_text("inside")
        git("add", ".")
        git("commit", "-qm", "Cover both paths")
        head = git("rev-parse", "HEAD")
        paths = ["README.md", "app/module.c"]
        previous = dict(base=base, head=base)
        current = dict(base=base, head=head)
        changes = mr_passes.revision_changes(subdir, current, previous)
        self.assertEqual([new for _, new in changes], paths)
        out = subprocess.check_output(
            [*MR_CLI, "review", "file-coverage", base, head, "--json"],
            cwd=subdir, text=True,
        )
        self.assertEqual(sorted(json.loads(out)["unreviewed"]), paths)

    def repository(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Reviewer", "-c", "user.email=review@example.org",
                 *args], cwd=root, text=True,
            ).strip()

        def commit(message):
            git("add", "-A")
            git("commit", "-qm", message)
            return git("rev-parse", "HEAD")

        git("init", "-q")
        return root, git, commit

    def update_plan(self, root, base, old, head, *, target=None):
        review = Mock()
        review.api.repo = root
        review.threads.candidates.return_value = {}
        review.state.checkpoint.return_value = dict(version=dict(base=base, head=old))
        plan = dict(action="incremental_review", profile={})
        return planner.create(review, 1, dict(version=dict(base=target or base, head=head)),
                              plan, "kernel", ())

    def test_rename_becomes_a_copy_when_the_source_returns(self):
        root, git, commit = self.repository()
        (root / "old.c").write_text("int value;\n")
        base = commit("Base")
        git("mv", "old.c", "new.c")
        old = commit("Rename source")
        git("restore", "--source", base, "--", "old.c")
        head = commit("Restore source")
        plan = self.update_plan(root, base, old, head)
        self.assertCountEqual(plan["paths"], ["old.c", "new.c"])
        self.assertCountEqual(tasks.paths_for(plan, {})["code"], plan["paths"])

    def test_mixed_rename_between_heads_uses_the_destination_once(self):
        root, git, commit = self.repository()
        (root / "README.md").write_text("Original\n")
        base = commit("Base")
        (root / "driver.c").write_text("int value;\n")
        source = commit("Add driver")
        git("mv", "driver.c", "driver.md")
        renamed = commit("Rename driver")
        added = self.update_plan(root, base, source, renamed)
        self.assertEqual(added["paths"], ["driver.md"])
        self.assertEqual(tasks.paths_for(added, {}), dict(
            code=["driver.md"], kernel=["driver.md"], tests=["driver.md"],
        ))

        git("mv", "driver.md", "driver.c")
        (root / "README.md").write_text("Updated\n")
        restored = commit("Restore driver and edit the guide")
        plan = self.update_plan(root, source, renamed, restored)
        self.assertCountEqual(plan["paths"], ["driver.c", "README.md"])
        paths = tasks.paths_for(plan, {})
        self.assertEqual(paths["code"], ["driver.c"])
        self.assertEqual(paths["kernel"], ["driver.c"])
        self.assertIn("README.md", paths["tests"])

    def test_rebase_keeps_only_mr_endpoints_of_target_renames(self):
        root, git, commit = self.repository()
        (root / "README.md").write_text("Original\n")
        (root / "obsolete.py").write_text("# Restored\n")
        (root / "restore.md").write_text("# Restored\n")
        base = commit("Base")
        (root / "intro.md").write_text("# Package\n")
        (root / "restore.md").unlink()
        old = commit("Replace guide")
        git("checkout", "-q", "--detach", base)
        (root / "module.py").write_text("# Package\n")
        (root / "obsolete.py").unlink()
        target = commit("Replace module")
        (root / "README.md").write_text("Updated\n")
        head = commit("Edit README instead")

        updates = mr_passes.changed_files(root, old, head)
        self.assertIn(("intro.md", "module.py"), updates)
        self.assertIn(("obsolete.py", "restore.md"), updates)
        plan = self.update_plan(root, base, old, head, target=target)
        self.assertCountEqual(plan["paths"], ["README.md", "intro.md", "restore.md"])
        self.assertEqual(plan["required"], ["tests"])
        self.assertEqual(plan["renames"], [])

    def test_rebase_losing_a_fix_before_a_series_rename(self):
        root, git, commit = self.repository()
        original = "int read_replica(void)\n{\n    return 0;\n}\n"
        (root / "old.c").write_text(original)
        base = commit("Base")
        git("mv", "old.c", "new.c")
        old = commit("Rename source")
        git("checkout", "-q", "--detach", base)
        (root / "old.c").write_text(original.replace("0", "1"))
        advanced = commit("Fix read result")
        git("mv", "old.c", "new.c")
        (root / "new.c").write_text(original)
        head = commit("Rename source and lose the fix")

        self.assertEqual(git("diff", old, head), "")
        previous = dict(base=base, head=old)
        current = dict(base=advanced, head=head)
        self.assertEqual(mr_passes.revision_changes(root, current, previous), [("old.c", "new.c")])

    def test_clean_rebase_and_amend_reuse_review_without_touching_index(self):
        from tests.cli.mr_database import journal
        from tests.cli.test_mr_monitor import (
            FakeGitLab,
            note,
            ori_monitor,
            register_thread,
            submit_passes,
            version,
        )

        root, git, commit = self.repository()
        source = root / "file.c"
        source.write_text("before\\n")
        base = commit("Base")
        source.write_text("after\\n")
        old = commit("Change")
        api = FakeGitLab()
        api.repo = root
        item = api.add(1, version=version(20, base, old))
        review = ori_monitor(api, self.enterContext(journal()))
        thread = dict(id="old", status="open", outdated=False, notes=[note(1, 1)])
        item["discussions"].append(thread)
        register_thread(review, 1, "old", 1)
        token = review.start(1)["token"]
        submit_passes(review, token)
        review.complete(1, 20, token, review.show(1, token)["threads_at"])
        git("commit", "--amend", "-qm", "Rename change")
        item["version"] = version(21, base, git("rev-parse", "HEAD"))
        self.assertFalse(review.start(1)["claimed"])
        git("checkout", "-q", "--detach", base)
        (root / "unrelated").write_bytes(b"target")
        target = commit("Advance base")
        git("cherry-pick", old)
        new = git("rev-parse", "HEAD")
        item["version"] = version(22, target, new)
        thread.update(outdated=True)
        thread["notes"][0]["position"] = dict(line=12)
        source.write_text("local edits")
        git("add", "file.c")
        index = git("write-tree")
        child = root / "subdirectory"
        child.mkdir()
        self.assertTrue(revision.equivalent(child, version(20, base, old), item["version"]))
        self.assertFalse(revision.equivalent(child, version(20, base, old),
                                             version(23, target, target)))
        snap = review.start(1)
        self.assertFalse(snap["claimed"])
        self.assertEqual(snap["reviewed_as"]["head"], old)
        self.assertEqual(snap["version"]["head"], new)
        self.assertEqual(snap["discussions"][0]["verdict"]["status"], "unchanged")
        self.assertFalse(review.start(1)["claimed"])
        self.assertEqual(git("write-tree"), index)
        changed = commit("Genuine change")
        self.assertFalse(revision.equivalent(root, version(20, base, old),
                                             version(23, target, changed)))
        item["version"] = version(23, target, changed)
        self.assertEqual(review.start(1)["action"], "incremental_review")

    def test_amended_fix_and_new_finding(self):
        self.check_update("amend")

    def test_rebased_fix_and_new_finding(self):
        self.check_update("rebase-amend")

    def check_update(self, update):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "fixture"

            def fixture(step):
                subprocess.run([sys.executable, "-B", FIXTURE, step, root], check=True)

            fixture("create")
            config = Path(temp) / "ori-harness/config.toml"
            config.parent.mkdir()
            config.write_text(f'[projects.app]\nrepository = "{root}/app"\nreview = "others"\n')
            env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ["PATH"],
                       XDG_CONFIG_HOME=temp, XDG_CACHE_HOME=str(root / "cache"),
                       XDG_STATE_HOME=str(root / "state"))

            def run(args, payload=None):
                out = subprocess.check_output(
                    args,
                    cwd=root / "app",
                    env=env,
                    text=True,
                    input=json.dumps(payload) if isinstance(payload, dict) else payload,
                )
                return json.loads(out)

            def monitor(*args, payload=None):
                group = "monitor" if args[0] in {"scan", "next", "release"} else "review"
                result = run([*MR_CLI, group, *args, "--json"], payload)
                self.assertEqual(result.pop("status"), "PASS", result)
                return result

            def record_passes(version, token):
                snap = monitor("show", "1", "--token", token)
                plan = monitor("plan-passes", "1", "standard", "--token", token)
                expected = ["code", "tests"] + ([] if version == "1" else ["threads"])
                self.assertEqual(plan["required"], expected)
                self.assertEqual(plan["ready_roles"], expected)
                self.assertEqual(plan["paths"], ["replica.c"])
                questions = "Check local and remote reads.\nDefer counter wraparound."
                intent = f"Update replica reads in revision {version}."
                inputs = dict(instructions=questions, intent=intent)
                tasks = monitor("tasks", "1", "--token", token, "--input-stdin",
                                payload=inputs)
                access = {}
                attempts = {}
                self.assertEqual(tasks["next_action"], "dispatch")
                self.assertCountEqual([t["role"] for t in tasks["tasks"]], expected)
                for task in tasks["tasks"]:
                    text = Path(task["prompt"]).read_text()
                    self.assertIn(Path(snap["guide"]).read_text().strip(), text)
                    user = text.split("## User instructions\n\n")[1]
                    request, change = user.split("\n\n## Proposed change\n\n")
                    self.assertEqual(request, questions)
                    change, evidence = change.split("\n\n## Review evidence\n\n")
                    self.assertEqual(json.loads(change)["author_intent"], intent)
                    data = json.loads(evidence.split("\n\n## Expected report")[0])
                    if version != "1":
                        self.assertEqual(data["previous"], previous)
                    self.assertNotIn(token, text)
                    self.assertTrue({"candidates", "known", "discussions"}.isdisjoint(data))
                    attempts[task["role"]] = task["attempt"]
                    access[task["role"]] = data["assignment_file"]
                for role in expected:
                    report = dict(ids=[])
                    if role == "code":
                        finding = dict(location="replica.c", cause="wrong units",
                                       trigger="multi-sector read", effect="inflated count",
                                       evidence=["head: adds sectors per request"])
                        if version == "1":
                            finding.update(cause="lag ignored", trigger="remote read",
                                           effect="stale copy", evidence=["head: no lag check"])
                        entry = run([*MR_CLI[:-1], "journal", "--assignment",
                                     access[role], "add", "--json"], finding)
                        report["ids"].append(entry["id"])
                    if role == "threads":
                        run([*MR_CLI[:-1], "journal", "--assignment", access[role],
                             "verdict", stale, "--json"], {
                            "seen_at": next(d["seen_at"] for d in snap["discussions"]
                                            if d["id"] == stale),
                            "status": "partial", "evidence": "replica.c checks local lag",
                            "remaining": "remote reads still accept stale copies",
                        })
                    elif role == "code" and version == "1":
                        report["coverage"] = dict(
                            reviewed=[], skipped={"replica.c": "partial inspection"}
                        )
                    else:
                        paths = plan["assigned_paths"][role]
                        report["coverage"] = {"reviewed": paths}
                    step = monitor(
                        "record-pass", "1", attempts[role], role,
                        "--model", f"model-v{version}", "--token", token,
                        payload=report,
                    )
                    self.assertNotIn("results", step)
                self.assertEqual(step["next_action"], "triage")
                task = monitor("triage", "1", "--token", token)["task"]
                command = [*MR_CLI[:-1], "journal", "--assignment", task["assignment"]]
                entry, = run([*command, "show", "--remaining", "--json"])["items"]
                run([*command, "assess", entry["id"], "confirmed", "--attribution",
                     "introduced", "--reason", "Missing guard", "--evidence",
                     "head:replica.c", "--json"])
                agent = "/root/" + task["dispatch"]["task_name"]
                result = monitor("record-triage", "1", task["attempt"], agent, "--token", token)
                self.assertEqual(result["next_action"], "reconcile")
                missing = {"replica.c": "partial inspection"} if version == "1" else {}
                self.assertEqual(monitor("show", "1", "--token", token)["file_coverage"],
                                 dict(total=1, reviewed=1 - len(missing), unreviewed=missing))

            def publish(token, payload):
                snap = monitor("show", "1", "--token", token)
                candidate, = snap["pending_candidates"]
                monitor("confirm", "1", candidate, "--token", token, "--reason",
                        "Checked both pinned implementations.", "--discussion-at",
                        snap["discussion_at"], payload=payload)
                return monitor("publish-ready", "1", "--token", token)

            def finish(version, token):
                snap = monitor("show", "1", "--token", token)
                return monitor(
                    "complete", "1", version, "--token", token, "--threads-at", snap["threads_at"]
                )

            first = monitor("start", "1")
            self.assertEqual(first["action"], "full_review")
            guide = TESTS / "fixtures/app/review.md"
            self.assertEqual(Path(first["guide"]), guide)
            context = monitor("show", "1")
            self.assertEqual(Path(context["guide"]), guide)
            for snapshot in (first, context):
                self.assertEqual(snapshot["review_language"], "ru")
                self.assertEqual(snapshot["report_language"], "en")
            refs = context["version"]
            draft_coverage = monitor(
                "file-coverage", refs["base"], refs["head"],
                "--reports-stdin",
                payload=json.dumps([
                    {"reviewed": [], "skipped": {"replica.c": "unavailable to one reviewer"}},
                    {"reviewed": ["replica.c"]},
                ]),
            )
            self.assertEqual(draft_coverage, {"total": 1, "reviewed": 1, "unreviewed": {}})
            record_passes("1", first["token"])
            stale = publish(first["token"], {
                "finding": {"priority": "medium", "body": "Both read paths can serve a stale copy."}
            })["discussion"]
            initial = finish(refs["id"], first["token"])
            self.assertEqual(initial["completeness"], "partial")
            previous = initial["reviewed"]
            old = previous["head"]
            fixture(update)
            skipped = monitor("next", "--include-own", "--review-existing",
                              "--skip-iid", "42", "--skip-iid", "1")
            self.assertEqual(skipped["reason"], "no_work")
            second = monitor("next", "--include-own", "--review-existing", "--worker", "second")
            self.assertEqual(second["action"], "incremental_review")
            self.assertEqual(Path(second["guide"]), guide)
            self.assertEqual(second["previous_version"], previous)
            token = second["token"]
            status = monitor("status")
            row, = status["projects"][0]["merge_requests"]
            review = row["review"]
            self.assertEqual((review["state"], review["step"]), ("running", "update"))
            self.assertNotIn("second", json.dumps(row))
            self.assertNotIn(token, json.dumps(status))
            self.assertEqual(monitor("next", "--worker", "other")["reason"], "no_work")
            snap = monitor("show", "1", "--token", token)
            current_id = snap["version"]["id"]
            head = snap["version"]["head"]
            git = ["git", "-C", root / "app"]
            self.assertEqual(
                subprocess.run([*git, "merge-base", "--is-ancestor", old, head]).returncode, 1
            )
            changes = subprocess.check_output([*git, "diff", old, head], text=True)
            if update == "rebase-amend":
                old_base = previous["base"]
                new_base = snap["version"]["base"]
                self.assertNotEqual(old_base, new_base)
                self.assertIn("target-only.txt", changes)
                monitor("promote-full", "1", "--token", token)
                self.assertEqual(monitor("repeat", "1", current_id)["reason"], "in_progress")
                switched = monitor("repeat", "1", current_id, "--token", token)
                self.assertEqual(switched, {k: second[k] for k in (
                    "claimed", "token", "action", "previous_version", "guide", "kernel_review",
                    "review_language", "report_language", "forge", "allowed_attributions",
                )})
                plan = monitor("show", "1", "--token", token)["review_plan"]
                self.assertEqual(plan["action"], "incremental_review")
                self.assertEqual(plan["reviewed_from"], old)
                self.assertTrue(monitor("release", "1", token)["released"])
                manual = monitor("repeat", "1", current_id)
                self.assertEqual(manual["action"], "incremental_review")
                self.assertEqual(manual["previous_version"], previous)
                self.assertNotEqual(manual["token"], token)
                token = manual["token"]
                for base, tip in ((old_base, old), (new_base, head)):
                    paths = subprocess.check_output([*git, "diff", "--name-only", base, tip])
                    self.assertEqual(paths.splitlines(), [b"replica.c"])
            self.assertIn("+    return r->online && !r->lag;", changes)
            self.assertIn("+    r->reads_completed += sectors;", changes)
            self.assertEqual(snap["outstanding_agent_threads"], [stale])
            planned = monitor("plan-passes", "1", "standard", "--token", token)
            self.assertEqual(planned["thread_ids"], [stale])
            self.assertEqual(planned["paths"], ["replica.c"])
            reply = "Local reads are fixed. Remote reads still accept a stale copy."
            at = next(d["seen_at"] for d in snap["discussions"] if d["id"] == stale)
            command = ("reply", "1", stale, "--token", token, "--seen-at", at,
                       "--model", "reply-writer")
            receipt = monitor(*command, payload=reply)
            self.assertEqual(monitor(*command, payload=reply), receipt)
            payload = {
                "finding": {
                    "priority": "medium",
                    "body": "A multi-sector read now counts as multiple requests.",
                },
                "anchor": {"path": "replica.c", "quote": "    r->reads_completed += sectors;"},
            }
            draft = monitor("preview-thread", "1", str(snap["diff"]["id"]), payload={
                **payload, "finding": dict(payload["finding"], attribution="introduced",
                                           models=["model-v2"])
            })
            self.assertIn("new_line", draft["position"])
            self.assertEqual(draft["position"]["head"], head)
            record_passes("2", token)
            added = publish(token, payload)
            self.assertEqual(monitor("publish-ready", "1", "--token", token),
                             {"retired": [initial["completion_note_id"]]})
            self.assertEqual(monitor("publish-ready", "1", "--token", token), {})
            saved = monitor("show", "1", "--token", token)
            self.assertEqual(saved["pending_candidates"], [])
            result = finish(current_id, token)
            saved = monitor("show", "1")["checkpoint"]["passes"]["results"]["threads"]
            self.assertEqual(saved["thread_verdicts"][stale]["status"], "partial")
            self.assertEqual(set(result["outstanding_agent_threads"]), {stale, added["discussion"]})
            self.assertIsNone(result["completion_note_id"])
            threads = [d for d in monitor("show", "1")["discussions"] if d["status"] != "comment"]
            self.assertEqual(threads[-1]["notes"][0]["position"], draft["position"])
            self.assertEqual(threads[-1]["notes"][0]["body"].rsplit("\n\n", 1)[0], draft["body"])
            self.assertEqual(
                [(t["id"], t["status"]) for t in threads],
                [("deferred", "resolved"), (stale, "open"), (added["discussion"], "open")],
            )
            self.assertEqual(len(threads[1]["notes"]), 2)
            self.assertEqual(threads[1]["notes"][1]["body"].rsplit("\n\n", 1)[0],
                             reply + "\n\n— LLM Codex · `reply-writer`")
            run(
                ["glab", "api", "--method", "PUT", f"{MR}/discussions/{stale}", "--input", "-"],
                {"resolved": True},
            )
            follow = monitor("start", "1", "--version", current_id)
            self.assertEqual(follow["action"], "follow_up")
            current = monitor("show", "1", "--token", follow["token"])
            inspected = next(d for d in current["discussions"] if d["id"] == added["discussion"])
            monitor("thread-verdict", "1", inspected["id"], "--token", follow["token"],
                    "--seen-at", inspected["seen_at"], payload={
                        "status": "fixed", "evidence": "verified on version 2", "remaining": None,
                    })
            monitor("resolve", "1", inspected["id"], "--token", follow["token"])
            self.assertIsNotNone(finish(current_id, follow["token"])["completion_note_id"])
            body = monitor("show", "1")["discussions"][-1]["notes"][0]["body"]
            self.assertIn(f"`{old[:9]}` → `{head[:9]}`", body)
            self.assertEqual(body.splitlines()[-4], "— LLM Codex · `model-v2`")
            self.assertFalse(monitor("scan", "--summary")["merge_requests"][0]["review_needed"])
