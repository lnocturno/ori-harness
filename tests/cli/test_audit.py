"""Offline audit workflows in disposable clones with no model or app checks."""

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from ori import cli as ori_cli
from ori.agents import execution
from ori.common.git import CheckBlocked, CheckError, git
from ori.investigation import cli, records
from ori.investigation import workflow as runner
from ori.investigation.runner import Assignment
from ori.investigation.workspace import read, save
from ori.journal import cli as journal_cli
from ori.journal import database, repair
from ori.project import sources as projects
from tests.fixture_projects import FIXTURES, bind_fixture

TEST = "app/parser/tests/test_counter.c"
SECOND = "app/parser/tests/test_errors.c"
OTHER = "app/io/tests/test_stream.c"
SOURCE = "app/parser/counter.c"
HEADER = "app/include/parser/counter.h"
GUI = "doc/TESTING.md"
BUILD = "app/Kbuild"
TASK = ("--prompt", "Assess the existing tests.")
NATIVE = ("--executor", "native", "--model", "live-native")
DEFER = ("--triage", "none")
BOTH = ("--executor", "native,kimi", "--model", "A-1=live-native")

COMMAND = Path(__file__).resolve().parents[2] / "bin/ori"


def record_findings(workspace, *items):
    """Stand in for an auditor saving observations separately from the report."""
    for i, item in enumerate(items):
        attempt = read(workspace.parent / "job.json")["history"][-1]["id"]
        save(workspace.parent / "observations" / f"{i:04d}.json",
             dict(item, attempt=attempt))


def issue(path, title="Simplify setup"):
    return dict(path=path, title=title, description="private evidence at file:9")


def commit_series(workspace, *groups):
    """Stand in for an editor that uses Git according to its actual assignment."""
    import shlex

    prompt = (workspace.parent / "prompt.txt").read_text()
    command = next(line for line in prompt.splitlines() if line.startswith("git -C "))
    subprocess.run(shlex.split(command), cwd=workspace, capture_output=True, check=True)
    primary = workspace / shlex.split(command)[2]
    for i, paths in enumerate(groups, 1):
        git(primary, "add", "-A", "--", *paths)
        git(primary, "commit", "-qm", f"test(parser): update step {i}")
    return git(primary, "rev-parse", "HEAD").stdout.strip()


class InvestigationFixture(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.home / "app"
        self.repo.mkdir()
        self.enterContext(
            patch.dict(os.environ, XDG_STATE_HOME=str(self.home), XDG_CONFIG_HOME=str(self.home),
                       KIMI_CODE_HOME=str(self.home))
        )
        self.config = self.home / "ori-harness/execution.toml"
        self.config.parent.mkdir()
        self.config.write_text('[audit]\nexecutor = "kimi"\n[fix]\nexecutor = "kimi"\n')
        (self.home / "config.toml").write_text(
            '[models."kimi-code/k3.1-pro"]\nprovider="managed:kimi-code"\n'
            'model="k3.1-pro"\ndefault_effort="high"\n'
        )
        self.git("init", "-q", "-b", "develop")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "harness.branchPrefix", "alice")
        bind_fixture(self.repo, "app")
        for p in (
            TEST,
            SECOND,
            OTHER,
            SOURCE,
            HEADER,
            "Makefile",
            "AGENTS.md",
            "app/AGENTS.md",
            "app/parser/AGENTS.md",
            "README.md",
            GUI,
            "doc/FORMAT.md",
            "doc/STATIC_ANALYSIS.md",
            "scripts/README.md",
            ".gitlab-ci.yml",
            "doc/CONTRIBUTING.md",
            "test/unlisted/example_test.go",
        ):
            path = self.repo / p
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(p + "\n")
        (self.repo / BUILD).write_text(
            "tests += "
            "parser/tests/test_counter.o\nproduction := keep\n"
        )
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        projects.register("app", self.repo)

    def empty_registry(self):
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home / "empty")))

    def git(self, *args):
        return git(self.repo, *args).stdout.strip()

    def call(self, *args, text="", repo=None, fix=False, kind="audit"):
        kind = "fix" if fix else kind
        prefix = {"audit": ["audit"], "fix": ["journal", "fix"],
                  "triage": ["journal", "triage"]}[kind]
        options = ori_cli.parse_args([*prefix, *args])
        return cli.dispatch(repo or self.repo, options, io.StringIO(text))

    def full_plan(self, *args, **kw):
        return self.call("plan", "--full", *args, **kw)

    def entry(self, *args, repo=None):
        return journal_cli.dispatch(repo or self.repo, ori_cli.parse_args(["journal", *args]))

    def findings(self, *args, **kw):
        return self.entry("show", *args, **kw)["items"]

    def discoveries(self, *args, **kw):
        return self.findings("--assessment", "all", *args, **kw)

    def approve(self, result):
        job = result if "triage" in result else self.triage("--run", result["id"])
        work = self.assessor_workspace(job)
        rows = self.journal(work, "list")["items"]
        batch = "".join(f"{row['id']} confirmed normal confirmed\n" for row in rows)
        self.journal(work, "assess", "-", text=batch)
        self.submit(job, "Confirmed")

    def accepted(self, *paths):
        self.approve(self.seed(*paths))

    def seed(self, *paths):
        job = self.call("run", *TASK, *paths, *NATIVE, *DEFER)
        return self.audit_reply(job, [issue(p) for p in paths])

    def audit_records(self, job):
        return self.call("status", job["id"], "--reports")["observations"]

    def audit_reply(self, job, findings, *args, report="Assessment"):
        task = job["passes"]["A-1"]["task"]
        record_findings(Path(task["workspace"]), *findings)
        return self.submit(job, report, *args)

    def fix(self, *args):
        return self.call("run", *args, fix=True)

    def submit(self, state, answer, *extra, name=None):
        name = name or state.get("triage", {}).get("slot", "A-1")
        task = state["passes"][name]["task"]
        self.assertEqual(task["submit"][0], "ori")
        self.assertEqual(task["dispatch"]["task_name"], "ori_" + task["attempt"])
        self.assertEqual(task["dispatch"]["fork_turns"], "none")
        options = ori_cli.parse_args([*task["submit"][1:], "--agent", "agent-1", *extra])
        return cli.dispatch(self.repo, options, io.StringIO(answer))

    def commit(self, job, *groups):
        workspace = Path(job["passes"]["A-1"]["task"]["workspace"])
        head = commit_series(workspace, *groups)
        done = self.submit(job, "Prepared changes")
        group = done["groups"][job["active"]] if "active" in job else done
        self.assertEqual(group["head"], head)
        return done

    def close(self, job, *ids):
        root = Path(job["passes"]["A-1"]["task"]["workspace"])
        for identity in ids or ("F-1",):
            self.journal(root, "close", identity, "--reason", "already fixed on base")
        return self.submit(job, "Already resolved")

    def triage(self, *args):
        return self.call("run", *args, "--model", "independent-native", kind="triage")

    def assessor_workspace(self, job):
        name = job.get("triage", {}).get("slot", "A-1")
        return Path(job["passes"][name]["task"]["workspace"])

    def decisions(self, job, *states):
        work = self.assessor_workspace(job)
        rows = self.journal(work, "list", "--remaining", "--limit", str(len(states)))["items"]
        for row, state in zip(rows, states, strict=True):
            options = ("--priority", "normal") if state == "confirmed" else ()
            self.journal(
                work, "assess", row["id"], state, *options, "--reason", "evidence for " + row["id"]
            )
        return "Assessment complete."

    def journal(self, root, *args, text="", ok=True):
        options = []
        if root != self.repo:
            work = next((p for p in (root, *root.parents) if p.name == "work"), None)
            if work:
                grant, = work.parent.glob("*.grant")
                options = ["--assignment", grant]
        result = subprocess.run(
            [COMMAND, "journal", *options, *args, "--json"],
            cwd=root,
            text=True,
            capture_output=True,
            input=text,
        )
        inactive = not ok and args[0] == "--assignment"
        self.assertEqual(result.returncode, 0 if ok else 2 if inactive else 1,
                         (result.stderr, result.stdout))
        data = json.loads(result.stdout)
        self.assertEqual(data.pop("status"), "PASS" if ok else "BLOCKED" if inactive else "FAIL")
        return data if ok else "\n".join(data["errors"])


class Audit(InvestigationFixture):
    def test_clean_install_plans_and_dispatches_astra_for_all_stages(self):
        self.config.unlink()
        (self.home / "config.toml").unlink()
        plan = self.call("plan", *TASK)
        native = plan["assignments"]["A-1"]
        self.assertEqual((native["model"], native["effort"]), ("gpt-6.3-astra", "xhigh"))
        self.assertEqual(plan["triage"]["executor"], "native")
        job = self.call("run", *TASK)
        review = self.audit_reply(job, [issue(TEST)])
        done = self.submit(review, self.decisions(review, "confirmed"))
        self.assertEqual(done["status"], "completed")
        for stage, slot in ((job, "A-1"), (review, "A-2"), (self.fix(), "A-1")):
            launch = stage["passes"][slot]["task"]["dispatch"]
            self.assertEqual((launch["model"], launch["reasoning_effort"]),
                             (native["model"], native["effort"]))

    def test_shared_kimi_alias_requires_one_effort_across_stages(self):
        self.config.write_text(
            '[audit]\nexecutor="kimi"\nmodel="shared"\neffort="medium"\n'
            '[triage]\nexecutor="kimi"\nmodel="shared"\neffort="high"\n'
        )
        with patch.object(execution, "invoke", side_effect=AssertionError):
            for action in ("plan", "run"):
                with self.assertRaisesRegex(CheckError, "same effort"):
                    self.call(action, *TASK)

    def test_native_stage_profiles_follow_the_handoff(self):
        self.config.write_text(
            '[default]\nmodel="shared"\neffort="xhigh"\n'
            '[audit]\nmodel="investigator"\neffort="medium"\n'
            '[triage]\nmodel="assessor"\neffort="high"\n'
            '[fix]\nmodel="editor"\neffort="low"\n'
        )
        job = self.call("run", *TASK)
        self.config.write_text(self.config.read_text().replace("assessor", "changed")
                               .replace('effort="high"', 'effort="low"'))
        review = self.audit_reply(job, [issue(TEST)])
        self.submit(review, self.decisions(review, "confirmed"))
        for stage, model, effort in ((job, "investigator", "medium"),
                                     (review, "assessor", "high"), (self.fix(), "editor", "low")):
            slot = "A-2" if stage is review else "A-1"
            launch = stage["passes"][slot]["task"]["dispatch"]
            self.assertEqual((launch["model"], launch["reasoning_effort"]), (model, effort))

    def test_mixed_execution_keeps_each_providers_settings(self):
        self.config.write_text(
            '[default]\nmodel = "shared"\neffort = "medium"\n'
            '[triage]\nexecutor = "kimi"\n[audit]\nexecutor = "kimi"\n'
            'model = "kimi-code/k3.1-pro"\neffort = "high"\n'
        )
        plan = self.call("plan", *TASK, "--executor", "kimi,native")
        self.assertEqual(plan["triage"]["executor"], "kimi")
        native, kimi = (plan["assignments"][key] for key in ("A-2", "A-1"))
        self.assertEqual((native["model"], native["effort"]), ("shared", "medium"))
        self.assertEqual((kimi["model"], kimi["effort"]), ("kimi-code/k3.1-pro", "high"))
        job = self.call("run", *TASK, "--executor", "native", "--triage", "native")
        self.config.write_text('[triage]\nexecutor = "kimi"\n')
        self.assertEqual(self.call("resume", job["id"])["passes"], job["passes"])
        result = self.audit_reply(job, [issue(TEST)])
        assessor = result["passes"]["A-2"]
        self.assertEqual(assessor["executor"], "native")
        self.assertEqual((assessor["model"], assessor["effort"]), ("shared", "medium"))

    def test_triage_can_be_deferred_or_run_automatically_with_kimi(self):
        def adapter(root, prompt, folder, settings):
            self.assertTrue(settings["read_only"])
            self.assertEqual(settings["executor"], "kimi")
            self.assertEqual(settings["effort"], "high")
            if settings["triage"]:
                self.assertTrue(settings["observations"])
                (item,) = self.journal(root, "show")["items"]
                self.journal(
                    root, "assess", item["id"], "confirmed", "--priority", "normal",
                    "--reason", "confirmed",
                )
                return "Done", {}
            record_findings(root, issue(TEST, "new" if prompt.endswith("new") else "first"))
            return "Assessment", {}

        with patch.object(execution, "invoke", side_effect=adapter) as invoke:
            deferred = self.call("run", *TASK, "--triage", "none")
            self.assertNotIn("triage", deferred)
            self.assertEqual(len(self.discoveries()), 1)
            result = self.call("run", "--triage", "kimi", "--prompt", "new")
            self.assertEqual(result["triage"]["selected"], 1)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(invoke.call_count, 3)
            self.assertEqual(self.findings()[0]["id"], "F-1")
        with self.assertRaisesRegex(CheckError, "unknown audit"):
            self.triage("--run", "missing")
        with self.assertRaisesRegex(CheckError, "one executor"):
            self.call("run", "--all", *BOTH, kind="triage")

    def test_triage_selects_one_run_and_only_accepted_findings_can_be_repaired(self):
        self.seed(OTHER)
        run = self.seed(TEST, SECOND, SOURCE)
        self.assertEqual(self.findings(), [])
        self.assertEqual(self.journal(self.repo, "list")["items"], [])
        self.assertEqual(self.fix("--all")["targets"], 0)
        with self.assertRaisesRegex(CheckError, "no matching"):
            self.fix("F-2")
        self.git("commit", "-qm", "move branch after discovery", "--allow-empty")
        job = self.triage("--run", run["id"])
        self.assertEqual(job["selected"], 3)
        task = job["passes"]["A-1"]["task"]
        self.assertEqual(task["dispatch"]["reasoning_effort"], "xhigh")
        work = Path(task["workspace"])
        self.assertEqual(git(work, "rev-parse", "HEAD").stdout.strip(), self.base)
        rows = self.journal(work, "show")["items"]
        self.assertEqual([x["id"] for x in rows], ["O-2", "O-3", "O-4"])
        self.assertNotIn("model", rows[0])
        self.assertNotIn("assignment", rows[0])
        self.assertNotIn("checkpoint", rows[0])
        self.assertNotIn("notes", rows[0])
        self.journal(work, "close", "O-2", "--reason", "no", ok=False)
        self.journal(work, "add", TEST, "--title", "no", text="no", ok=False)
        self.journal(work, "show", "O-1", ok=False)
        answer = self.decisions(job, "confirmed", "rejected", "pending")
        result = self.submit(job, answer)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["counts"], dict(duplicate=0, confirmed=1, rejected=1, pending=1))
        self.assertEqual(result["remaining"], 0)
        self.assertNotIn("evidence for O-2", json.dumps(result))
        self.assertNotIn("evidence for O-3", json.dumps(result))
        self.assertNotIn("evidence for O-4", json.dumps(result))
        self.assertFalse(work.exists())
        self.assertEqual(self.call("resume", job["id"], kind="triage"), result)
        report = self.call("status", job["id"], "--reports", kind="triage")
        self.assertEqual(report["passes"]["A-1"]["answer"], answer)
        self.assertEqual(len(self.call("status")["runs"]), 2)
        self.assertEqual(len(self.call("status", kind="triage")["runs"]), 1)
        status = self.call("status", run["id"])
        self.assertNotIn("triage", status)
        self.assertEqual(status["counts"]["pending"], 1)
        (accepted,) = self.journal(self.repo, "show")["items"]
        self.assertEqual(self.findings(), [accepted])
        obs, = accepted["observations"]
        self.assertEqual(obs["model"], "live-native")
        assessor = obs["assessments"][-1]["assessor"]
        self.assertEqual(assessor["model"], "independent-native")
        self.assertEqual(assessor["base"], self.base)
        self.assertEqual((accepted["id"], obs["id"]), ("F-1", "O-2"))
        (rejected,) = self.findings("--assessment", "rejected")
        self.assertNotIn("finding", rejected)
        self.assertEqual(rejected["assessment_reason"], "evidence for O-3")
        with self.assertRaisesRegex(CheckError, "finding IDs"):
            self.fix("O-3")
        self.assertEqual(self.full_plan("--all", fix=True)["plans"]["app"]["targets"], [TEST])
        self.assertEqual(self.full_plan("--project", "app", fix=True)["targets"], [TEST])
        self.assertEqual(self.full_plan("--run", run["id"], fix=True)["targets"], [TEST])
        self.assertEqual(self.full_plan("--run", run["id"], kind="triage")["targets"], 0)
        again = self.full_plan("--reassess", "O-4", kind="triage")
        self.assertEqual(again["known"], rows[2:])
        known = self.full_plan(*TASK)["known"]
        self.assertEqual(known[2]["rejected"], rejected["assessment_reason"])
        self.assertNotIn("description", known[2])
        self.assertEqual(self.full_plan(*TASK, "--blind")["known"], [])

    def test_triage_replay_and_races_preserve_newer_assessments(self):
        run = self.seed(TEST, SECOND)
        first = self.triage("--run", run["id"])
        second = self.triage("O-1")
        self.submit(second, self.decisions(second, "rejected"))
        with patch.object(records, "record", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.submit(first, self.decisions(first, "confirmed", "confirmed"))
        status = self.call("status", first["id"], kind="triage")
        self.assertEqual(status["status"], "pending")
        self.assertEqual(status["error"], "resume to journal the saved decisions")
        with patch.object(execution, "invoke", side_effect=AssertionError):
            done = self.call("resume", first["id"], kind="triage")
            self.assertEqual(done["skipped"], 1)
            report = self.call("status", first["id"], "--reports", kind="triage")
            self.assertEqual(report["skipped_ids"], ["O-1"])
            self.assertEqual(list(report["decisions"]), ["O-2"])
            self.assertEqual(self.triage("--run", run["id"])["targets"], 0)
            self.assertEqual(self.call("run", "--all", kind="triage")["targets"], 0)
        with self.assertRaisesRegex(CheckError, "explicit"):
            self.triage("--reassess", "--all")
        again = self.triage("--reassess", "O-1")
        self.submit(again, self.decisions(again, "confirmed"))
        self.assertEqual(
            [n["verdict"] for n in self.discoveries("O-1")[0]["assessments"]],
            ["rejected", "confirmed"],
        )
        editor = self.fix("F-2", *NATIVE)
        again = self.triage("--reassess", "O-1")
        self.submit(again, self.decisions(again, "rejected"))
        self.assertEqual(self.close(editor, "F-2")["findings"][0]["action"], "finding-changed")
        self.assertEqual(self.findings("--closed"), [])

    def test_triage_cannot_replay_decisions_on_reused_observation_numbers(self):
        run = self.seed(TEST)
        job = self.triage("--run", run["id"])
        self.submit(job, self.decisions(job, "confirmed"))
        database.path("app").unlink()
        with self.assertRaisesRegex(CheckError, "restore the original project journal"):
            self.call("resume", job["id"], kind="triage")
        self.assertFalse(database.path("app").exists())
        other = self.seed(SECOND)
        status = self.call("status", job["id"], kind="triage")
        self.assertIn("restore the original project journal", status["error"])
        with self.assertRaisesRegex(CheckError, "restore the original project journal"):
            self.call("resume", job["id"], kind="triage")
        row, = self.discoveries("O-1")
        self.assertEqual(row["run"], other["id"])
        self.assertEqual(row["assessments"], [])

    def test_triage_rejects_reordered_observations_from_the_same_audit(self):
        run = self.call("run", *TASK, *DEFER, "--executor", "native,native")
        for slot, path in (("A-2", SECOND), ("A-1", TEST)):
            record_findings(Path(run["passes"][slot]["task"]["workspace"]), issue(path))
            self.submit(run, "Done", name=slot)
        self.assertEqual([r["path"] for r in self.discoveries()], [SECOND, TEST])
        job = self.triage("--run", run["id"])
        self.submit(job, self.decisions(job, "confirmed", "rejected"))

        database.path("app").unlink()
        self.call("resume", run["id"])
        self.assertEqual([r["path"] for r in self.discoveries()], [TEST, SECOND])
        status = self.call("status", job["id"], kind="triage")
        self.assertIn("restore the original project journal", status["error"])
        with self.assertRaisesRegex(CheckError, "restore the original project journal"):
            self.call("resume", job["id"], kind="triage")
        self.assertEqual([r["assessments"] for r in self.discoveries()], [[], []])

    def test_reassessment_replays_after_restoring_the_original_decision(self):
        run = self.seed(TEST)
        first = self.triage("--run", run["id"])
        self.submit(first, self.decisions(first, "rejected"))
        again = self.triage("--reassess", "O-1")
        self.submit(again, self.decisions(again, "confirmed"))

        database.path("app").unlink()
        self.call("resume", run["id"])
        self.call("resume", first["id"], kind="triage")
        done = self.call("resume", again["id"], kind="triage")
        self.assertEqual(done["skipped"], 0)
        observation, = self.discoveries()
        self.assertEqual([a["verdict"] for a in observation["assessments"]],
                         ["rejected", "confirmed"])
        self.assertEqual(len(self.findings()), 1)

    def lower_priority(self, observation):
        again = self.triage("--reassess", observation)
        self.journal(self.assessor_workspace(again), "assess", observation, "confirmed",
                     "--priority", "low", "--reason", "Rare")
        self.submit(again, "Done")
        self.assertEqual(self.findings("F-1")[0]["priority"], "low")
        return again["id"]

    def replay_linked_priority(self, *, manual=False, reopen=False):
        run = self.call("run", *TASK, *NATIVE, *DEFER)
        self.audit_reply(run, [issue(TEST), issue(TEST), issue(SECOND)])
        first = self.triage("O-1", "O-2")
        self.submit(first, self.decisions(first, "confirmed", "confirmed"))
        if manual:
            self.entry("assess", "O-2", "confirmed", "--priority", "normal", "--reason", "Valid")
        again = self.lower_priority("O-1")

        database.path("app").unlink()
        self.call("resume", run["id"])
        # Shift assessment IDs without adding a finding event.
        self.entry("assess", "O-3", "rejected", "--reason", "Unrelated")
        self.call("resume", first["id"], kind="triage")
        if manual:
            self.entry("assess", "O-2", "confirmed", "--priority", "high", "--reason", "Valid")
        if reopen:
            self.entry("close", "F-1", "--reason", "Fixed")
            self.entry("reopen", "F-1")
        return self.call("resume", again, kind="triage")

    def test_reassessment_preserves_a_manual_priority_before_a_replayed_link(self):
        run = self.call("run", *TASK, *NATIVE, *DEFER)
        self.audit_reply(run, [issue(TEST), issue(TEST), issue(TEST)])
        first = self.triage("O-1", "O-2")
        self.submit(first, self.decisions(first, "confirmed", "confirmed"))
        link = self.triage("O-3")
        self.submit(link, self.decisions(link, "confirmed"))
        again = self.lower_priority("O-1")

        for priority, reason in (("high", "Frequent"), ("normal", "Reaffirm after review")):
            with self.subTest(priority=priority):
                database.path("app").unlink()
                self.call("resume", run["id"])
                self.call("resume", first["id"], kind="triage")
                self.entry("assess", "O-2", "confirmed", "--priority", priority, "--reason", reason)
                linked = self.call("resume", link["id"], kind="triage")
                self.assertEqual(linked["skipped"], 0)
                done = self.call("resume", again, kind="triage")
                self.assertEqual(done["skipped"], 1)
                self.assertEqual(self.findings("F-1")[0]["priority"], priority)

    def test_reassessment_follows_the_origin_when_findings_are_renumbered(self):
        run = self.call("run", *TASK, *NATIVE, *DEFER)
        self.audit_reply(run, [issue(TEST), issue(TEST), issue(SECOND)])
        confirmations = {}
        for key in ("O-1", "O-3", "O-2"):
            job = self.triage(key)
            self.submit(job, self.decisions(job, "confirmed"))
            confirmations[key] = job["id"]
        again = self.lower_priority("O-2")

        database.path("app").unlink()
        self.call("resume", run["id"])
        for key in ("O-3", "O-1", "O-2"):
            self.call("resume", confirmations[key], kind="triage")
        done = self.call("resume", again, kind="triage")
        self.assertEqual(done["skipped"], 0)
        self.assertEqual(self.findings("F-2")[0]["priority"], "low")
        self.assertEqual(self.findings("F-1")[0]["priority"], "normal")

    def test_reassessment_protects_manual_priority_at_a_reused_event_number(self):
        self.assertEqual(self.replay_linked_priority(manual=True)["skipped"], 1)
        self.assertEqual(self.findings("F-1")[0]["priority"], "high")

    def test_reassessment_skips_a_reopened_finding_with_the_original_priority(self):
        self.assertEqual(self.replay_linked_priority(reopen=True)["skipped"], 1)
        self.assertEqual(self.findings("F-1")[0]["priority"], "normal")

    def test_reassessment_recognizes_the_same_linked_decision_after_reimport(self):
        self.assertEqual(self.replay_linked_priority()["skipped"], 0)
        self.assertEqual(self.findings("F-1")[0]["priority"], "low")

    def test_reassessment_skips_a_reused_verdict_id_after_journal_recovery(self):
        run = self.seed(TEST)
        self.entry("assess", "O-1", "pending", "--reason", "missing trace")
        job = self.triage("--reassess", "O-1")
        self.submit(job, self.decisions(job, "confirmed"))
        self.assertEqual(len(self.findings()), 1)

        database.path("app").unlink()
        self.call("resume", run["id"])
        self.entry("assess", "O-1", "rejected", "--reason", "trace disproves it")
        done = self.call("resume", job["id"], kind="triage")
        self.assertEqual(done["skipped"], 1)
        observation, = self.discoveries()
        decision, = observation["assessments"]
        self.assertEqual((decision["id"], decision["verdict"]), (1, "rejected"))
        self.assertEqual(self.findings(), [])

    def test_triage_requires_decisions_and_preserves_partial_work(self):
        run = self.seed(TEST, SECOND)
        job = self.triage("--run", run["id"])
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        accept = ("confirmed", "--priority", "normal", "--reason")
        self.journal(work, "assess", "O-9999", *accept, "ok", ok=False)
        self.journal(work, "assess", "O-1", *accept, " ", ok=False)
        self.journal(work, "assess", "O-1", "pending", "--reason", "missing trace")
        self.journal(work, "assess", "O-1", *accept, "new", ok=False)
        with self.assertRaisesRegex(CheckError, "1 missing decisions"):
            self.submit(job, "Done")
        job = self.call("resume", job["id"], kind="triage")
        self.assertEqual(job["remaining"], 1)
        self.assertEqual(self.journal(work, "list", "--remaining")["items"][0]["id"], "O-2")
        (work / TEST).write_text("edited")
        self.decisions(job, "confirmed")
        with self.assertRaisesRegex(CheckError, "read-only task"):
            self.submit(job, "Done")
        self.assertEqual(self.findings(), [])

    def test_large_triage_recovers_the_brief_and_retries_only_unfinished_items(self):
        question = "Check the parser.\nKeep this wording."
        run = self.call("run", *DEFER, "--prompt", question, *NATIVE, TEST)
        audit = self.audit_reply(run, [issue(TEST, f"Topic {n}") for n in range(1000)])
        self.assertEqual(audit["counts"]["pending"], 1000)
        self.assertNotIn("O-1", json.dumps(audit))
        (Path(run["folder"]) / "run.json").unlink()
        plan = self.call("plan", "--run", run["id"], kind="triage")
        self.assertEqual((plan["groups"], plan["selected"]), (1, {"app": 1000}))
        first = self.triage("--run", run["id"])
        work = Path(first["passes"]["A-1"]["task"]["workspace"])
        self.assertNotIn("Topic", json.dumps(first))
        self.assertNotIn("O-1", json.dumps(first))
        page = self.journal(work, "show", "--limit", "73")
        self.assertEqual(len(page["items"]), 73)
        lines = "".join(f"O-{i} confirmed high verify rule {i}\n" for i in range(1, 674))
        self.assertEqual(self.journal(work, "assess", "-", text=lines), {"saved": 673})
        self.assertEqual(self.call("status", first["id"], kind="triage")["remaining"], 327)
        paused = self.submit(first, "Interrupted", "--paused")
        self.assertEqual(paused["remaining"], 327)
        self.assertEqual(len(self.findings()), 673)
        retry = self.call("resume", first["id"], kind="triage")
        prompt = Path(retry["passes"]["A-1"]["task"]["prompt"]).read_text()
        self.assertIn(question, prompt)
        self.assertIn(json.dumps([TEST]), prompt)
        self.assertIn("--remaining", prompt)
        page = self.journal(work, "list", "--remaining", "--limit", "400")
        self.assertEqual(page["total"], 327)
        self.assertEqual(page["items"][0]["id"], "O-674")
        lines = "".join(row["id"] + " rejected unrelated\n" for row in page["items"])
        self.journal(work, "assess", "-", text=lines)
        done = self.submit(retry, "Done")
        self.assertEqual(done["counts"], dict(duplicate=0, confirmed=673, rejected=327, pending=0))
        self.assertEqual(done["skipped"], 0)
        self.assertEqual(len(self.findings()), 673)
        self.assertNotIn("O-1", json.dumps(done))
        self.assertEqual(len(self.discoveries("O-1")[0]["assessments"]), 1)

    def test_assess_batch_is_atomic_and_restricted_to_the_assigned_reviewer(self):
        source = self.seed(TEST, SECOND)
        job = self.triage("--run", source["id"])
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        for invalid in ("O-1 rejected twice", "O-9999 pending missing", "O-2 invalid x"):
            batch = "O-1 confirmed normal reason\n" + invalid
            self.journal(work, "assess", "-", text=batch, ok=False)
            self.assertEqual(self.journal(work, "list", "--remaining")["total"], 2)
        self.submit(job, self.decisions(job, "confirmed", "pending"))
        for other in (self.fix(*NATIVE), self.call("run", *TASK, *NATIVE)):
            path = Path(other["passes"]["A-1"]["task"]["workspace"])
            self.journal(path, "assess", "O-1", "confirmed", "--reason", "x", ok=False)
            self.journal(path, "list", "--remaining", ok=False)

    def test_priority_controls_repairs_without_biasing_reassessment(self):
        run = self.seed(TEST, SECOND, OTHER)
        job = self.triage("--run", run["id"])
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "assess", "O-1", "confirmed", "--reason", "missing", ok=False)
        self.journal(
            work, "assess", "O-1", "pending", "--priority", "low", "--reason", "x", ok=False
        )
        self.journal(work, "assess", "-", text="O-1 confirmed invalid reason", ok=False)
        self.journal(
            work, "assess", "-", text="O-1 confirmed low rare\nO-2 confirmed normal useful"
        )
        self.journal(work, "assess", "O-3", "confirmed", "--priority", "high", "--reason", "loss")
        result = self.submit(job, "Done")
        self.assertEqual(result["priorities"], dict(high=1, normal=1, low=1))
        self.assertEqual(self.call("status", run["id"])["priorities"], result["priorities"])
        plan = self.full_plan("--run", run["id"], fix=True)
        self.assertEqual([x["priority"] for x in plan["known"]], ["high", "normal"])
        self.assertEqual(self.call("plan", "--all", fix=True)["selected"], {"app": 2})
        self.assertEqual(self.call("plan", TEST, fix=True)["targets"], 0)
        self.assertEqual(self.call("plan", "F-1", fix=True)["priorities"]["low"], 1)
        self.assertEqual(self.call("plan", TEST, "--priority", "low", fix=True)["groups"], 1)
        all_levels = self.call("plan", "--priority", "all", fix=True)
        self.assertEqual(all_levels["selected"], {"app": 3})
        page = self.journal(self.repo, "list", "--priority", "high", "--limit", "1")
        self.assertEqual((page["total"], page["items"][0]["priority"]), (1, "high"))
        again = self.triage("--reassess", "O-3")
        root = Path(again["passes"]["A-1"]["task"]["workspace"])
        self.assertNotIn("priority", self.journal(root, "show")["items"][0])
        self.submit(again, self.decisions(again, "rejected"))
        self.assertEqual(len(self.findings("--priority", "high")), 1)
        self.assertEqual(self.full_plan("--priority", "high", fix=True)["targets"], 0)
        self.assertEqual(self.call("status", job["id"], kind="triage")["priorities"]["high"], 1)
        self.assertEqual(self.call("status", run["id"])["priorities"]["high"], 0)

    def test_triage_groups_preserve_questions_and_pinned_revisions(self):
        harness = self.harness()
        a = self.call("run", *DEFER, "--project", "ori-harness",
                      "--prompt", "Verify setup.", *NATIVE)
        self.audit_reply(a, [issue("script")])
        self.git("commit", "--allow-empty", "-qm", "advance app")
        b = self.call("run", *DEFER, "--prompt", "Verify CLI.", *NATIVE)
        self.audit_reply(b, [issue(SOURCE)])
        job = self.triage("--all", "--prompt", "Check value.")
        for question, original in [("Verify CLI.", b), ("Verify setup.", a)]:
            group = job["groups"][job["active"]]
            self.assertEqual(group["origin"], original["id"])
            self.assertEqual(group["context"], original["context"])
            task = job["passes"]["A-1"]["task"]
            prompt = Path(task["prompt"]).read_text()
            self.assertIn(question, prompt)
            self.assertTrue(prompt.endswith("Check value."))
            checkout = Path(task["workspace"])
            self.assertEqual(git(checkout, "rev-parse", "HEAD").stdout.strip(), original["base"])
            job = self.submit(job, self.decisions(job, "confirmed"))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["selected"], 2)
        self.assertEqual(job["counts"], dict(duplicate=0, confirmed=2, rejected=0, pending=0))
        self.assertEqual(job["priorities"]["normal"], 2)
        self.assertEqual(len(self.findings("--run", a["id"], repo=harness)), 1)
        self.assertEqual(self.call("resume", job["id"], kind="triage"), job)

    def test_triage_keeps_questions_separate_on_the_same_revision(self):
        for question, path in [("Inspect setup", TEST), ("Assess performance", SECOND)]:
            job = self.call("run", *DEFER, "--prompt", question, *NATIVE)
            self.audit_reply(job, [issue(path)])
        plan = self.full_plan(kind="triage")
        self.assertEqual(
            [(part["question"], part["base"], list(part["versions"]))
             for part in plan["plans"].values()],
            [
                ("Inspect setup", self.base, ["O-1"]),
                ("Assess performance", self.base, ["O-2"]),
            ],
        )

    def test_compact_plans_and_paged_history_keep_details_on_request(self):
        run = self.seed(TEST)
        self.approve(run)
        self.assertEqual(self.call("plan", *TASK)["known_count"], 1)
        plan = self.call("plan", fix=True)
        self.assertEqual(plan["selected"], {"app": 1})
        self.assertNotIn("private evidence", json.dumps(plan))
        self.assertNotIn("known", self.call("plan", *TASK))
        latest = self.seed(SECOND)
        with patch.object(cli, "RUN_PAGE_SIZE", 1):
            page = self.call("status")
            self.assertEqual(page["next_page"], 2)
            self.assertEqual(page["runs"][0]["id"], latest["id"])
            self.assertNotIn("findings", page["runs"][0])
            last = self.call("status", "--page", "2")
            self.assertIsNone(last["next_page"])
            self.assertEqual(last["runs"][0]["id"], run["id"])
            self.assertEqual(run["counts"]["pending"], 1)
            self.assertEqual(self.call("status", run["id"])["counts"]["confirmed"], 1)
        with self.assertRaisesRegex(CheckError, "page numbers"):
            self.call("status", "--page", "0")

    def test_plan_pins_the_project_without_injecting_instructions(self):
        with patch.object(execution, "invoke", side_effect=AssertionError):
            a = self.call("plan", *TASK, "app/parser/")
            self.assertEqual(a["scope"], ["app/parser"])
            self.assertEqual(a["base"], self.base)
            self.assertEqual(list(a["assignments"]), ["A-1"])
            self.assertEqual(a["triage"]["executor"], "native")
            self.assertFalse({"profile", "requirements", "repair", "audit"} & a.keys())
            self.assertEqual(self.call("status")["runs"], [])
            self.assertEqual(self.fix()["targets"], 0)
            for args in (
                (*TASK, "../"),
                (*TASK, "--executor", "native,unknown"),
                (*TASK, *BOTH, "--effort", "ultra"),
                (*TASK, "--timeout", "0"),
                ("--prompt", "-"),
            ):
                with self.subTest(args=args), self.assertRaises(CheckError):
                    self.call("run", *args)
            self.assertEqual(self.call("plan", *TASK)["scope"], ["."])
            self.assertEqual(self.call("plan", *TASK, "--time", "30m")["time"], 1800)
            self.assertEqual(self.call("plan", *TASK, "--time", "2h")["time"], 7200)

    def test_incomplete_plan_cannot_resume_against_the_current_registry(self):
        run = self.call("run", *TASK, *NATIVE)
        path = Path(run["folder"]) / "run.json"
        plan = read(path)
        for key in ("projects", "request", "triage"):
            with self.subTest(key=key):
                save(path, {k: v for k, v in plan.items() if k != key})
                with self.assertRaisesRegex(CheckError, "invalid investigation plan"):
                    self.call("resume", run["id"])

    def test_observation_keeps_its_brief_through_repair_and_reopening(self):
        run = self.call("run", *DEFER, "--prompt", "Original objective", *NATIVE, TEST)
        self.audit_reply(run, [issue(TEST)])
        self.assertEqual(self.full_plan(*TASK)["known"][0]["id"], "O-1")
        triage = self.triage("--run", run["id"])
        prompt = Path(triage["passes"]["A-1"]["task"]["prompt"]).read_text()
        self.assertIn("Original objective", prompt)
        self.submit(triage, self.decisions(triage, "confirmed"))
        repeated = self.seed(TEST)
        self.assertEqual(self.audit_records(repeated), [])
        self.accepted(SECOND)
        job = self.fix(*NATIVE)
        self.assertEqual(job["selected"], ["F-1", "F-2"])
        self.close(job, "F-1")
        (closed,) = self.findings("--closed")
        self.assertEqual(closed["project"], "app")
        self.entry("reopen", "F-1")
        self.assertEqual(len(self.findings()), 2)

    def test_time_is_an_investigation_deadline_without_a_file_queue(self):
        prompt = "Trace pool restore"
        for opts in ([], ["--time", "1h"]):
            a = self.call("run", "--prompt", prompt, *opts, *NATIVE)
            self.assertNotIn("profile", a)
            self.assertNotIn("files", a)
            self.assertNotIn("targets", a)
            self.assertEqual(a["scope"], ["."])
            assignment = Path(a["passes"]["A-1"]["task"]["prompt"]).read_text()
            self.assertEqual("Soft deadline" in assignment, bool(opts))
            self.assertTrue(assignment.endswith(prompt))
            if opts:
                self.assertAlmostEqual(a["deadline"] - time.time(), 3600, delta=5)
            self.assertEqual("full remaining time" in assignment, bool(opts))
            with patch("time.time", return_value=a["deadline"] or time.time()):
                b = self.submit(a, "Limited investigation")
            self.assertEqual(b["status"], "completed")
            self.assertNotIn("inspections", b)
        self.assertIsNone(self.call("plan", *TASK)["assignments"]["A-1"]["timeout"])

    def test_timed_native_audit_repeats_until_writeup_with_one_frozen_plan(self):
        self.seed(SECOND)
        request = "  Look at timing.\r\n"
        job = self.call("run", TEST, *NATIVE, "--prompt", request, "--time", "1h")
        deadline = job["deadline"]
        self.git("commit", "--allow-empty", "-qm", "move develop")
        first = "Checked cleanup. Trace scheduling next.\n\nDetailed evidence"
        tokens = ("--tokens", '{"input":7}')
        with patch("time.time", return_value=deadline - 53 * 60):
            second = self.audit_reply(job, [issue(TEST)], *tokens, report=first)
            self.assertEqual(second["status"], "waiting")
            self.assertEqual(self.call("resume", job["id"]), second)
            self.assertEqual(self.submit(job, first, *tokens), second)
            with self.assertRaisesRegex(CheckError, "stale"):
                self.submit(job, "duplicate submission")
        row = second["passes"]["A-1"]
        self.assertEqual(row["round"], 2)
        task = row["task"]
        self.assertNotEqual(task["attempt"], job["passes"]["A-1"]["task"]["attempt"])
        self.assertEqual(second["deadline"], deadline)
        self.assertEqual(second["scope"], [TEST])
        self.assertEqual(
            git(Path(task["workspace"]), "rev-parse", "HEAD").stdout.strip(), self.base
        )
        assignment = Path(task["prompt"]).read_bytes().decode()
        self.assertTrue(assignment.endswith(request))
        self.assertIn("Round 2", assignment)
        self.assertIn("Trace scheduling next.", assignment)
        self.assertNotIn("Detailed evidence", assignment)
        self.assertNotIn("known.json", assignment)
        self.assertNotIn("previous.json", assignment)
        self.assertIn("ori journal search", assignment)
        index = self.journal(Path(task["workspace"]), "list")["items"]
        self.assertEqual([r["path"] for r in index], [SECOND, TEST])
        self.assertEqual([r["id"] for r in index], ["O-1", "O-2"])
        path = Path(second["folder"]) / "A-1-2/snapshot.json"
        rows = read(path)
        for i in (0, 1):
            broken = [dict(row) for row in rows]
            del broken[i]["id"]
            save(path, broken)
            error = self.journal(Path(task["workspace"]), "list", ok=False)
            self.assertIn("invalid audit snapshot", error)
            save(path, rows)
        self.assertEqual(self.journal(Path(task["workspace"]), "list")["items"], index)
        self.assertEqual(len(self.discoveries()), 2)
        with patch("time.time", return_value=deadline - 60):
            done = self.audit_reply(
                second, [issue(TEST), issue(TEST, "Race")], *tokens, report="Done"
            )
            self.assertEqual(done["status"], "waiting")
            self.assertEqual(self.call("resume", job["id"]), done)
        self.assertEqual([f["batch"] for f in self.audit_records(done)], [1, 2])
        self.assertEqual(len(self.discoveries("O-2")), 1)
        with patch("time.time", return_value=deadline + 5):
            row = self.call("status", job["id"], "--reports")["passes"]["A-1"]
        self.assertEqual(row["previous_reports"][0]["answer"], first)
        self.assertEqual(row["answer"], "Done")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["tokens"], {"input": 14})

    def test_timed_mixed_audit_keeps_discoveries_private_and_deadline_shared(self):
        invoke = execution.invoke
        tasks = []

        def adapter(root, prompt, folder, settings):
            if settings["executor"] == "native":
                return invoke(root, prompt, folder, settings)
            self.assertEqual(settings["deadline"], start + 7200)
            tasks.append(root)
            if len(tasks) == 1:
                running = self.call("status", root.parent.parent.name)
                clock.return_value += 420
                self.audit_reply(running, [issue(TEST, "Native only")])
                record_findings(root, issue(SECOND, "Kimi only"))
                return "Assessment", {}
            self.assertEqual(len(tasks), 2)
            (entry,) = self.journal(root, "search", "ONLY")["items"]
            self.assertEqual(entry["title"], "Kimi only")
            self.journal(root, "show", "O-2", ok=False)
            clock.return_value = settings["deadline"] - 30
            return "Completed Kimi", {}

        self.seed(OTHER)
        start = time.time()
        with (
            patch("time.time", return_value=start) as clock,
            patch.object(execution, "invoke", side_effect=adapter),
        ):
            job = self.call("run", *TASK, "--time", "2h", "--blind", *BOTH)
            self.assertEqual(job["status"], "waiting")
            self.assertEqual(job["passes"]["A-2"]["round"], 2)
            self.assertEqual(job["passes"]["A-1"]["round"], 2)
            self.assertFalse((Path(job["folder"]) / "known.json").exists())
            work = Path(job["passes"]["A-1"]["task"]["workspace"])
            (entry,) = self.journal(work, "list")["items"]
            self.assertEqual(entry["title"], "Native only")
            self.journal(work, "show", "O-3", ok=False)
            done = self.submit(job, "Completed Native")
            self.assertEqual(done["status"], "waiting")
            self.assertEqual(len(self.audit_records(done)), 2)
            self.assertNotIn("triage", job)
            self.assertEqual(done["triage"]["selected"], 2)
            self.assertEqual(done["triage"]["slot"], "A-3")
            stage = read(Path(done["folder"]) / "A-3/job.json")
            self.assertIsNone(stage["settings"]["deadline"])
            final = self.submit(done, self.decisions(done, "confirmed", "rejected"))
            self.assertEqual(final["status"], "completed")

    def test_timed_retry_keeps_clean_pass_and_checks_latest_journal_receipt(self):
        job = self.call("run", *TASK, "--time", "30m", *NATIVE)
        second = self.submit(job, "Clean first round")
        paused = self.submit(second, "Interrupted", "--paused")
        self.assertEqual(paused["status"], "paused")
        resumed = self.call("resume", job["id"])
        self.assertEqual(resumed["passes"]["A-1"]["round"], 2)
        with patch("time.time", return_value=job["deadline"] + 1):
            with patch.object(records, "record", side_effect=OSError), self.assertRaises(OSError):
                self.submit(resumed, "Clean second round")
            self.assertEqual(self.call("status", job["id"])["status"], "pending")
            with patch.object(execution, "invoke", side_effect=AssertionError):
                done = self.call("resume", job["id"])
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["passes"]["A-1"]["attempts"], 3)
            self.assertFalse(self.audit_records(done))

    def test_timed_audit_stops_if_checkout_consumes_remaining_budget(self):
        job = self.call("run", *TASK, "--time", "90s", *NATIVE)
        prepare = runner.tasks.prepare

        def slow_checkout(*args, **kwargs):
            result = prepare(*args, **kwargs)
            clock.return_value = job["deadline"] - 8
            return result

        with (
            patch("time.time", return_value=job["deadline"] - 15) as clock,
            patch.object(runner.tasks, "prepare", side_effect=slow_checkout) as checkout,
            patch.object(execution, "invoke", side_effect=AssertionError),
        ):
            done = self.submit(job, "Completed")
            checkout.assert_called_once()
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["passes"]["A-1"]["round"], 1)
            self.assertEqual(self.call("resume", job["id"]), done)

    def test_timed_kimi_timeout_pauses_without_retry_and_keeps_earlier_results(self):
        def adapter(root, prompt, folder, settings):
            self.assertEqual(settings["timeout"], 30)
            if "Round 2" in prompt:
                running = self.call("status", root.parent.parent.name)
                self.assertEqual(running["passes"]["A-1"]["controller"], "active")
                raise CheckError("timeout")
            record_findings(root, issue(TEST))
            return "Assessment", {}

        with patch.object(execution, "invoke", side_effect=adapter) as invoke:
            with self.assertRaisesRegex(CheckError, "timeout"):
                self.call("run", *TASK, "--executor", "kimi", "--time", "1h", "--timeout", "30")
            self.assertEqual(invoke.call_count, 2)
        (saved,) = self.call("status")["runs"]
        saved = self.call("status", saved["id"])
        self.assertEqual(saved["status"], "paused")
        self.assertEqual(self.audit_records(saved)[0]["batch"], 1)
        self.assertEqual(len(saved["passes"]["A-1"]["previous_reports"]), 1)

    def test_repair_timeout_is_opt_in(self):
        self.accepted(TEST)
        self.assertIsNone(self.call("plan", fix=True)["assignments"]["A-1"]["timeout"])
        plan = self.call("plan", "--timeout", "3600", fix=True)
        self.assertEqual(plan["assignments"]["A-1"]["timeout"], 3600)
        with self.assertRaisesRegex(CheckError, "positive timeout"):
            self.call("plan", "--timeout", "0", fix=True)

    def test_repair_can_reassess_any_anchor_and_keep_out_of_scope_issues_open(self):
        a = self.call("run", *TASK, TEST, *NATIVE)
        b = self.audit_reply(a, [issue(SOURCE), issue(TEST)])
        self.assertEqual(len(self.audit_records(b)), 2)
        self.approve(b)
        plan = self.full_plan(fix=True)
        self.assertEqual(plan["context_only"], [])
        self.assertEqual(set(plan["targets"]), {TEST, SOURCE})
        self.assertNotIn("repair", plan)
        self.assertNotIn("audit", plan)
        job = self.fix("F-1", *NATIVE)
        prompt = Path(job["passes"]["A-1"]["task"]["prompt"]).read_text()
        self.assertNotIn("F-2", prompt)
        done = self.submit(job, "Leave open")
        (kept,) = self.full_plan("F-1", fix=True)["known"]
        self.assertEqual(kept["observations"][0]["assessment"]["reason"], "confirmed")
        self.assertFalse({"model", "executor", "notes"} & kept.keys())
        self.assertNotIn("branch", done)
        self.assertEqual(len(self.full_plan(*TASK)["known"]), 2)

    def test_findings_in_a_submodule_stay_open_across_runs(self):
        self.harness()
        self.accepted(TEST)
        self.audit_file("app", SOURCE)
        self.git("rm", "-r", "app/parser")
        self.git("update-index", "--add", "--cacheinfo", "160000", self.base, "app/parser")
        self.git("commit", "-qm", "move component to submodule")
        job = self.fix("--all")
        self.assertEqual(job["targets"], 0)
        self.assertEqual(sorted(job["context_only"]), ["app:F-1", "app:F-2"])
        self.assertEqual(len(self.findings("--all")), 2)

    def harness(self, *, register=True):
        harness = self.home / "other"
        harness.mkdir()
        git(harness, "init", "-q", "-b", "main")
        git(harness, "config", "user.name", "Test")
        git(harness, "config", "user.email", "test@example.com")
        for p in (
            "script",
            "bin/ori",
            "AGENTS.md",
            "README.md",
            "doc/AGENT_HARNESS.md",
            "doc/HARNESS.md",
            "doc/AGENT_WORKFLOW.md",
            "doc/INSTALLATION.md",
        ):
            path = harness / p
            path.parent.mkdir(exist_ok=True)
            path.write_text("committed")
        git(harness, "add", ".")
        git(harness, "commit", "-qm", "h")
        (harness / "script").write_text("dirty")
        if register:
            projects.register("ori-harness", harness)
        return harness

    def audit_file(self, name, path):
        job = self.call("run", "--project", name, *TASK, path, *NATIVE)
        result = self.audit_reply(job, [issue(path)])
        self.approve(result)
        return self.findings("--run", result["id"])[0]["id"]

    def test_project_local_ids_from_either_checkout(self):
        harness = self.harness()
        # A custom question can produce identical observations in different projects.
        for project, caller in (("app", self.repo), ("ori-harness", harness)):
            job = self.call(
                "run", "--project", project, "--prompt", "Check flow", *NATIVE, repo=caller
            )
            self.assertEqual(job["repository"], project)
            self.assertEqual(job["ref"], "HEAD")
            self.assertFalse((Path(job["folder"]) / "known.json").exists())
            self.approve(self.audit_reply(job, [issue("README.md")]))
        plan = self.call("plan", *TASK, "--project", "app", repo=harness)
        self.assertEqual(plan["base"], self.base)
        first, second = self.findings("--all", repo=harness)
        self.assertEqual((first["id"], second["id"]), ("app:F-1", "ori-harness:F-1"))
        self.assertEqual(self.findings("--project", "app"), [dict(first, id="F-1")])
        self.assertEqual(self.findings(second["id"]), [second])
        self.assertEqual(self.findings("F-1", repo=harness), [dict(second, id="F-1")])
        with self.assertRaisesRegex(CheckError, "another project"):
            self.fix("--project", "app", second["id"], *NATIVE)
        plan = self.call("plan", "--project", "ori-harness", fix=True)
        self.assertEqual(plan["repository"], "ori-harness")
        job = self.fix(second["id"], *NATIVE)
        self.assertEqual(job["repository"], "ori-harness")
        self.close(job, "F-1")
        self.assertEqual(self.findings("--all"), [first])
        with self.assertRaisesRegex(CheckError, "another project"):
            self.entry("reopen", "--project", "app", second["id"])
        self.assertEqual(self.entry("reopen", second["id"])["id"], "F-1")
        self.assertEqual(len(self.findings("--all")), 2)

        job = self.fix("--all", *NATIVE)
        for key, finding in (("app", first), ("ori-harness", second)):
            self.assertEqual(job["active"], key)
            self.assertEqual(job["groups"][key]["selected"], [finding["id"].split(":")[1]])
            job = self.submit(job, "Leave open")
        self.assertEqual(job["status"], "completed")
        self.assertFalse(job["findings"])

    def test_relocation_preserves_history_and_never_redirects_a_pending_branch(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        copy = self.home / "fork"
        self.git("clone", "-q", str(self.repo), str(copy))
        self.assertEqual(projects.registry()["app"]["path"], str(self.repo))
        projects.register("app", copy)
        self.assertEqual(projects.registry()["app"]["path"], str(copy))
        self.assertEqual(self.findings()[0]["id"], "F-1")
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("prepared")
        done = self.commit(job, [TEST])
        self.assertEqual(self.git("rev-parse", done["branch"]), done["head"])
        self.assertFalse(git(copy, "branch", "--list", done["branch"]).stdout)

    def test_registration_change_prevents_closing_on_an_old_checkout(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        copy = self.home / "fork"
        self.git("clone", "-q", str(self.repo), str(copy))
        projects.register("app", copy)
        done = self.close(job)
        self.assertEqual(done["findings"][0]["action"], "base-changed")
        self.assertEqual(len(self.findings()[0]["history"]), 1)

    def test_worktree_and_named_audits_pin_different_heads_without_registration_changes(self):
        task = self.home / "task"
        self.git("worktree", "add", "-q", "--detach", str(task))
        self.git("commit", "--allow-empty", "-qm", "advance primary")
        head = self.git("rev-parse", "HEAD")
        initial = projects.registry()
        self.assertEqual(self.call("plan", *TASK, repo=task)["base"], self.base)
        self.assertEqual(self.call("plan", *TASK, "--repo", "task", repo=self.home)["base"],
                         self.base)
        self.assertEqual(self.call("plan", *TASK, "--project", "app", repo=task)["base"], head)
        self.assertEqual(self.call("plan", *TASK, "--ref", head, repo=task)["base"], head)
        self.assertEqual(projects.registry(), initial)

    def test_bundled_markers_do_not_register_a_checkout(self):
        self.empty_registry()
        harness = self.harness(register=False)
        self.assertEqual(projects.registry(), {})
        with self.assertRaisesRegex(CheckError, "--project"):
            self.call("plan", *TASK, repo=harness)
        self.assertEqual(projects.registry(), {})

    def test_configured_audit_claims_the_pinned_repository_only_on_run(self):
        from ori.project import registry

        self.empty_registry()
        self.git("remote", "add", "origin", "git@github.com:original/app")
        config = self.config.with_name("config.toml")
        config.write_text(f'[projects.app]\nrepository = "{self.repo}"\nref = "develop"\n')
        self.full_plan(*TASK, *NATIVE)
        self.assertFalse(registry.state_file().exists())
        self.seed(TEST)
        other = self.home / "other"
        self.git("clone", "-q", str(self.repo), str(other))
        git(other, "remote", "set-url", "origin", "git@github.com:other/app")
        config.write_text(f'[projects.app]\nrepository = "{other}"\nref = "develop"\n')
        with self.assertRaisesRegex(ValueError, "another repository"):
            self.full_plan("--project", "app", *TASK, *NATIVE)

    def test_registered_harness_does_not_register_a_sibling_app(self):
        self.empty_registry()
        harness = self.harness()
        self.assertEqual(
            projects.registry(),
            {"ori-harness": dict(path=str(harness), ref="main")},
        )
        self.assertEqual(self.findings("--all", repo=self.home), [])
        with self.assertRaisesRegex(CheckError, "unregistered project: app"):
            self.call("plan", *TASK, "--project", "app", repo=harness)
        with self.assertRaisesRegex(CheckBlocked, "rev-parse"):
            self.call("plan", *TASK, repo=self.home)
        custom = self.call("plan", "--project", "ori-harness", "--prompt", "Check", repo=harness)
        self.assertEqual(custom["context"], {})
        self.call("plan", "--project", "ori-harness", "--prompt", "Check")
        self.assertNotIn("app", projects.registry())
        explicit = self.call("plan", *TASK, "--project", "ori-harness")
        self.assertEqual(explicit["context"], {})
        self.assertEqual(self.call("plan", *TASK, repo=harness), explicit)
        self.assertNotIn("app", projects.registry())
        self.assertEqual(self.call("plan", "--prompt", "Check", repo=harness), custom)
        with self.assertRaisesRegex(CheckError, "unregistered project: app"):
            self.call("plan", *TASK)
        self.assertNotIn("app", projects.registry())

    def test_register_first_keeps_a_custom_branch_and_respects_explicit_bindings(self):
        self.empty_registry()
        self.git("branch", "release")
        self.git("config", "--unset", "harness.projectDir")
        self.git("config", "harness.project", "other")
        self.assertNotIn("app", projects.registry())
        projects.register("other", self.repo, "release")
        initial = projects.registry()
        self.assertNotIn("app", initial)
        self.git("config", "--unset", "harness.project")
        self.assertEqual(projects.registry(), initial)
        projects.register("other", self.repo)
        self.assertEqual(projects.registry(), initial)
        plan = self.call("plan", "--project", "other", "--prompt", "Check")
        self.assertEqual(plan["ref"], "HEAD")
        self.assertEqual(self.call("plan", "--prompt", "Check"), plan)

    def test_first_explicit_registration_uses_the_bound_branch(self):
        self.empty_registry()
        projects.register("app", self.repo)
        registered = projects.registry()
        self.assertEqual(registered["app"], dict(path=str(self.repo), ref="develop"))

    def test_registered_ref_is_a_branch_even_when_a_tag_has_the_same_name(self):
        self.git("tag", "stable")
        self.git("tag", "main")
        self.git("switch", "-qc", "stable")
        self.git("commit", "--allow-empty", "-qm", "advance stable")
        projects.register("app", self.repo, "stable")
        args = ("plan", "--project", "app", "--prompt", "Check flow")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.call(*args)["base"], head)
        self.assertEqual(self.call(*args, "--ref", "stable")["base"], head)
        self.assertEqual(self.call(*args, "--ref", "refs/tags/stable")["base"], self.base)
        self.assertEqual(self.call(*args, "--ref", "main")["base"], self.base)

    def test_library_defaults_keep_audit_triage_and_repair_separate_from_app(self):
        app = self.repo
        harness = self.harness()
        context = git(harness, "rev-parse", "main").stdout.strip()
        self.git("config", "harness.project", "app")
        self.accepted(TEST)
        pending = self.seed(SECOND)
        self.repo = self.home / "library"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        bind_fixture(self.repo, "lib")
        self.git("config", "harness.branchPrefix", "alice")
        script = "scripts/analyzers/project.json"
        for path in ("Kbuild", "codec/Kbuild", "storage/Kbuild", script):
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("original")
        self.git("add", ".")
        self.git("commit", "-qm", "library base")
        base = self.git("rev-parse", "main")
        projects.register("lib", self.repo)
        self.assertEqual(self.call("plan", "--prompt", "Check the codec")["base"], base)
        plan = self.call("plan", *TASK, "--project", "lib", repo=app)
        self.assertNotIn("profile", plan)
        self.assertEqual(plan["context"], {})
        self.assertEqual(self.call("plan", *TASK), plan)
        self.assertEqual(self.call("plan", "--prompt", "Check", repo=app)["base"], self.base)

        job = self.call("run", *DEFER, *TASK, *NATIVE)
        prompt = Path(job["passes"]["A-1"]["task"]["prompt"]).read_text()
        self.assertIn(f"Primary repository: lib at {base}", prompt)
        self.audit_reply(job, [issue(script)])
        triage = self.triage("scripts")
        self.assertEqual(triage["selected"], 1)
        self.submit(triage, self.decisions(triage, "confirmed"))
        self.assertEqual([row["path"] for row in self.findings()], [script])
        self.assertEqual([row["path"] for row in self.findings(repo=app)], [TEST])
        self.assertEqual(self.findings("app:F-1")[0]["path"], TEST)
        self.assertEqual(self.discoveries("--run", pending["id"])[0]["path"], SECOND)
        self.assertEqual(len(self.discoveries("--all")), 3)
        fix = self.fix(*NATIVE)
        work = Path(fix["passes"]["A-1"]["task"]["workspace"])
        (work / script).write_text("repaired")
        done = self.commit(fix, [script])
        self.assertEqual(done["branch"], "alice/fix-lib-" + fix["id"])
        self.assertEqual(self.git("show", done["branch"] + ":" + script), "repaired")
        self.assertEqual(git(harness, "rev-parse", "main").stdout.strip(), context)
        self.assertFalse(git(harness, "branch", "--list", done["branch"]).stdout)
        self.assertEqual(self.git("rev-parse", "main"), base)
        self.assertFalse(git(app, "branch", "--list", done["branch"]).stdout)
        self.git("rm", "-q", "storage/Kbuild")
        self.git("commit", "-qm", "remove marker")
        with self.assertRaisesRegex(CheckError, "lib: missing storage/Kbuild"):
            self.call("plan", *TASK)

    def bind_driver(self):
        self.repo = self.home / "driver"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        for marker in ("Makefile", "driver/include/driver.h", "policy.toml"):
            file = self.repo / marker
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("original")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        task = self.home / "linked"
        self.git("worktree", "add", "-q", "--detach", str(task))
        subprocess.run(
            [sys.executable, "-B", COMMAND, "project", "bind", FIXTURES / "driver",
             "--branch-prefix", "release/alice"],
            cwd=task, check=True, capture_output=True,
            env=dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config")),
        )
        self.assertEqual(projects.registry()["driver"],
                         dict(path=str(self.repo), ref="master"))
        return task

    def test_driver_audit_pins_linked_head_then_repairs_the_current_registered_branch(self):
        app = self.repo
        self.accepted(TEST)
        linked = self.bind_driver()
        path = "driver/include/driver.h"
        (linked / path).write_text("local edits")
        base = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "advance master")
        question = "Review the Driver target registration contract."
        job = self.call("run", *DEFER, "--prompt", question, path, *NATIVE, repo=linked)
        self.assertEqual((job["repository"], job["base"]), ("driver", base))
        task = job["passes"]["A-1"]["task"]
        self.assertTrue(Path(task["prompt"]).read_text().endswith(question))
        self.assertEqual((Path(task["workspace"]) / path).read_text(), "original")
        self.audit_reply(job, [issue(path)])

        self.git("commit", "--allow-empty", "-qm", "advance before assessment")
        current = self.git("rev-parse", "HEAD")
        triage = self.triage("--run", job["id"])
        self.assertEqual(triage["base"], base)
        self.submit(triage, self.decisions(triage, "confirmed"))
        finding, = self.findings(repo=linked)
        self.assertEqual((finding["project"], finding["path"]), ("driver", path))
        fix = self.fix("--run", job["id"], *NATIVE)
        self.assertEqual(fix["base"], current)
        workspace = Path(fix["passes"]["A-1"]["task"]["workspace"])
        (workspace / path).write_text("repaired")
        result = self.commit(fix, [path])
        branch = result["branch"]
        self.assertEqual(branch, "release/alice/fix-driver-" + fix["id"])
        self.assertEqual(self.git("show", branch + ":" + path), "repaired")
        self.assertEqual(self.git("rev-parse", "master"), current)
        self.assertEqual((linked / path).read_text(), "local edits")
        self.assertEqual(self.findings()[0]["status"], "open")
        self.git("merge", "--ff-only", branch)
        self.close(self.fix(finding["id"], *NATIVE), finding["id"])
        self.assertEqual(self.findings(), [])
        self.assertEqual([row["path"] for row in self.findings(repo=app)], [TEST])

    def test_export_requires_a_resolvable_binding_even_under_an_alias(self):
        self.git("config", "--unset", "harness.projectDir")
        with self.assertRaisesRegex(ValueError, "bind its project directory"):
            projects.require_export("alias", self.repo, self.git("rev-parse", "HEAD"))

    def test_driver_refuses_deleted_private_files_before_audit_export(self):
        self.bind_driver()
        path = "private/keys/empty.key"
        fixture = self.repo / path
        fixture.parent.mkdir(parents=True)
        fixture.touch()
        self.git("add", path)
        self.git("commit", "-qm", "empty fixture")
        self.git("rm", "-q", path)
        self.git("commit", "-qm", "remove empty fixture")
        with patch.object(runner.tasks, "prepare") as prepare:
            with self.assertRaisesRegex(ValueError, "history includes private files"):
                self.call("run", "--project", "driver", *TASK, *NATIVE)
            prepare.assert_not_called()
        with self.assertRaisesRegex(ValueError, "history includes private files"):
            projects.require_export("alias", self.repo, self.git("rev-parse", "HEAD"))

    def test_custom_audit_triage_and_repair_without_app(self):
        self.empty_registry()
        self.repo.rename(self.home / "unused")
        harness = self.harness()
        self.repo = self.home / "library"
        git(harness, "clone", "-q", str(harness), str(self.repo))
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        projects.register("library", self.repo)
        registered = projects.registry()
        self.assertEqual(set(registered), {"ori-harness", "library"})
        self.assertEqual(registered["library"]["ref"], "main")
        job = self.call("run", *DEFER, "--project", "library", "--prompt", "Check flow", *NATIVE)
        self.audit_reply(job, [issue("script")])
        triage = self.triage("--run", job["id"])
        self.submit(triage, self.decisions(triage, "confirmed"))
        fix = self.fix("F-1", *NATIVE)
        work = Path(fix["passes"]["A-1"]["task"]["workspace"])
        (work / "script").write_text("repaired")
        done = self.commit(fix, ["script"])
        self.assertEqual(done["branch"], "fix-library-" + fix["id"])
        self.assertEqual(self.git("show", done["branch"] + ":script"), "repaired")
        self.assertEqual(self.git("show", "main:script"), "committed")
        self.assertEqual(projects.registry(), registered)

    def test_registered_custom_target_and_branch(self):
        with self.assertRaisesRegex(CheckError, "unregistered"):
            self.call("plan", "--project", "other", "--prompt", "Check flow")
        clone = self.home / "other"
        self.git("clone", "-q", str(self.repo), str(clone))
        projects.register("other", clone, "develop")
        job = self.call("run", "--project", "other", "--prompt", "Check flow", *NATIVE)
        self.approve(self.audit_reply(job, [issue(TEST)]))
        plan = self.call("plan", "other:F-1", fix=True)
        self.assertEqual((plan["repository"], plan["ref"]), ("other", "develop"))
        self.assertEqual(self.findings("--project", "app"), [])

    def test_delayed_closure_respects_reopen_but_not_unrelated_local_work(self):
        self.accepted(TEST, SECOND)
        ids = ["F-1", "F-2"]
        delayed = self.fix(*ids, *NATIVE)
        self.close(self.fix(ids[0], *NATIVE))
        self.entry("reopen", ids[0])
        done = self.close(delayed, *ids)
        self.assertEqual([x["action"] for x in done["findings"]], ["finding-changed", "close"])
        self.assertEqual([x["id"] for x in self.findings()], ids[:1])
        delayed = self.fix(*NATIVE)
        self.submit(self.fix(*NATIVE), "Leave open")
        done = self.close(delayed)
        self.assertEqual(done["findings"][0]["action"], "close")
        self.assertFalse(self.findings())

    def test_concurrent_first_use_and_submissions_from_linked_worktrees(self):
        linked = self.home / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked), "develop")

        def command(repo, *args, text=""):
            return json.loads(
                subprocess.run(
                    [COMMAND, "audit", *args],
                    input=text,
                    capture_output=True,
                    text=True,
                    cwd=repo,
                    check=True,
                ).stdout
            )

        def finish(job, repo):
            task = job["passes"]["A-1"]["task"]
            record_findings(Path(task["workspace"]), issue(TEST), issue(SECOND, job["id"]))
            return command(repo, *task["submit"][2:], "--agent", job["id"], text="Assessment")

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(lambda p: command(p, "run", *TASK, *NATIVE), (linked, self.repo)))
            self.assertNotEqual(jobs[0]["folder"], jobs[1]["folder"])
            done = list(pool.map(finish, jobs, (self.repo, linked)))
        self.assertTrue(all(x["triage"]["status"] == "waiting" for x in done))
        self.assertEqual(projects.registry()["app"]["path"], str(self.repo))
        self.assertEqual(len(self.discoveries()), 4)
        self.assertEqual(len(self.discoveries(TEST)), 2)

    def test_listing_completed_audits_does_not_need_old_manifests(self):
        a = self.call("run", *TASK, *NATIVE)
        step = Path(a["folder"]) / "A-1"
        record_findings(step / "work", issue(TEST))
        done = self.submit(a, "Assessment")
        (step / "before.json").unlink()
        (saved,) = self.call("status")["runs"]
        saved = self.call("status", saved["id"])
        self.assertEqual(saved["status"], "waiting")
        self.assertEqual(saved["counts"], done["counts"])

    def test_audit_markers_are_checked_on_each_pinned_revision(self):
        self.harness()
        self.git("rm", "-q", BUILD)
        self.git("commit", "-qm", "drop marker")
        # A dirty working tree cannot add a missing marker to the pinned snapshot.
        (self.repo / BUILD).touch()
        with self.assertRaisesRegex(CheckError, BUILD):
            self.call("plan", *TASK)
        self.assertEqual(self.call("plan", *TASK, "--ref", self.base)["base"], self.base)
        self.assertEqual(self.call("plan", *TASK, "--project", "ori-harness")["context"], {})

    def test_infrastructure_can_repair_related_files_on_its_own_main(self):
        harness = self.harness()
        identity = self.audit_file("ori-harness", "script")
        a = self.fix("--project", "ori-harness", identity, *NATIVE)
        self.assertEqual(a["ref"], "main")
        work = Path(a["passes"]["A-1"]["task"]["workspace"])
        paths = ["script", "doc/INSTALLATION.md", "test_script.py"]
        for path in paths:
            (work / path).write_text("changed")
        done = self.commit(a, paths)
        self.assertEqual(done["passes"]["A-1"]["additional_files"], sorted(paths[1:]))
        self.assertEqual(git(harness, "show", done["head"] + ":script").stdout, "changed")
        self.assertEqual(git(harness, "rev-parse", done["branch"] + "^").stdout.strip(), a["base"])
        self.assertEqual((harness / "script").read_text(), "dirty")
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "develop")
        job = self.fix("--project", "ori-harness", *NATIVE)
        git(harness, "commit", "-qm", "moved main", "--allow-empty")
        done = self.close(job)
        self.assertEqual(done["findings"][0]["action"], "base-changed")
        self.assertEqual(len(self.findings("--project", "ori-harness")), 1)
        job = self.fix("--project", "ori-harness", *NATIVE)
        self.git("commit", "-qm", "unrelated app change", "--allow-empty")
        self.close(job)
        (closed,) = self.findings("--project", "ori-harness", "--closed")
        self.assertEqual(closed["reason"], "already fixed on base")

    def test_bad_closures_do_not_block_the_series(self):
        harness = self.harness()
        self.audit_file("app", "Makefile")
        job = self.fix("--project", "app", *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / "Makefile").write_text("primary")
        (work.parent / "observations/F-2.json").write_text("{}")
        done = self.commit(job, ["Makefile"])
        self.assertTrue(done["checkpoint_errors"])
        self.assertEqual((harness / "script").read_text(), "dirty")
        self.assertEqual(self.git("show", done["head"] + ":Makefile"), "primary")
        self.assertFalse(done["findings"])

    def test_grouped_close_is_scoped_and_inherits_the_verbatim_request(self):
        self.harness()
        self.accepted(TEST)
        self.audit_file("ori-harness", "script")
        request = "  Reassess, no new series.\r\n"
        plan = self.call("plan", "--all", "--prompt", "-", text=request, fix=True)
        self.assertNotIn("Reassess, no new series", json.dumps(plan))
        job = self.call("run", "--all", "--prompt", "-", *NATIVE, text=request, fix=True)
        for key in ("app", "ori-harness"):
            task = job["passes"]["A-1"]["task"]
            self.assertTrue(Path(task["prompt"]).read_bytes().endswith(request.encode()))
            (item,) = self.journal(Path(task["workspace"]), "list")["items"]
            self.assertEqual(item["project"], key)
            job = self.close(job, item["id"])
        self.assertFalse(self.findings("--all"))
        self.assertEqual(len(job["findings"]), 2)

    def test_all_groups_multiple_questions_into_one_series_per_project(self):
        harness = self.harness()
        git(harness, "config", "harness.branchPrefix", "bob")
        self.accepted(TEST, OTHER)
        self.audit_file("ori-harness", "script")
        self.audit_file("app", "Makefile")
        custom = self.call("run", "--prompt", "look", *NATIVE)
        self.approve(self.audit_reply(custom, [issue(".gitlab-ci.yml")]))
        job = self.fix("--all", *NATIVE)
        self.assertEqual(job["context_only"], [])
        self.assertEqual(self.call("resume", job["id"], fix=True), job)
        self.accepted(SECOND)  # Excluded from the frozen selection.
        first = job
        for project, paths, ids in (
            ("app", [TEST, OTHER, "Makefile", ".gitlab-ci.yml"],
             ["F-1", "F-2", "F-3", "F-4"]),
            ("ori-harness", ["script"], ["F-1"]),
        ):
            self.assertEqual(job["active"], project)
            root = Path(job["passes"]["A-1"]["task"]["workspace"])
            for path in paths:
                (root / path).write_text(project)
            self.assertCountEqual(job["groups"][project]["selected"], ids)
            job = self.commit(job, paths)
            if project == "app":
                with self.assertRaisesRegex(CheckError, "stale"):
                    self.submit(first, "old")
                job = self.call("resume", job["id"], fix=True)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["findings"], [])
        self.assertEqual(len(self.findings("--all")), 6)
        self.assertEqual(self.call("resume", job["id"], fix=True), job)
        with self.assertRaisesRegex(CheckError, "stale"):
            self.submit(first, "old")
        summary = self.call("status", job["id"], "--reports", fix=True)
        self.assertEqual(len(summary["groups"]), 2)
        for project, row in summary["groups"].items():
            self.assertEqual(row["passes"]["A-1"]["additional_files"], [])
            repo = harness if project == "ori-harness" else self.repo
            self.assertEqual(row["passes"]["A-1"]["answer"], "Prepared changes")
            self.assertEqual(git(repo, "rev-parse", row["branch"]).stdout.strip(), row["head"])
            self.assertFalse(git(repo, "for-each-ref", "refs/ori/").stdout)
            owner = "bob" if repo == harness else "alice"
            self.assertTrue(row["branch"].startswith(f"{owner}/fix-{project}-"))
            self.assertEqual(len(row["selected"]), 4 if project == "app" else 1)

    def test_all_empty_and_conflicting_selection(self):
        with patch.object(execution, "invoke", side_effect=AssertionError):
            self.assertEqual(self.fix("--all")["targets"], 0)
            with self.assertRaisesRegex(CheckError, "choose --all or --project"):
                self.fix("--all", "--project", "app")
            with self.assertRaisesRegex(CheckError, "branch"):
                self.fix("--all", "--branch", "mine")
            with self.assertRaises(CheckError):
                self.fix("--all", "--profile", "kunit")

    def test_all_kimi_resume_after_cross_repository_branch_collision(self):
        harness = self.harness()
        self.accepted(TEST)
        self.audit_file("ori-harness", "script")
        calls = []

        def editor(root, prompt, folder, settings):
            self.assertEqual(settings["executor"], "kimi")
            if (root / "script").is_file():
                git(harness, "branch", "fix-ori-harness-" + root.parents[2].name)
                calls.append("harness")
                (root / "script").write_text("patched")
                commit_series(root, ["script"])
                return "Prepared changes", {}
            calls.append("app")
            (root / TEST).write_text("patched")
            commit_series(root, [TEST])
            return "Prepared changes", {}

        with patch.object(execution, "invoke", side_effect=editor):
            with self.assertRaisesRegex(CheckError, "exists"):
                self.fix("--all")
            (job,) = self.call("status", fix=True)["runs"]
            self.assertEqual(job["status"], "undelivered")
            self.assertEqual(job["active"], "ori-harness")
            group = self.call("status", job["id"], fix=True)["groups"]["ori-harness"]
            root = self.home / "ori/projects/ori-harness/runs/fix" / job["id"]
            self.assertEqual(Path(group["folder"]), root / "ori-harness")
            self.assertTrue((Path(group["folder"]) / "A-1/work").exists())
            job = self.call("resume", job["id"], "--branch", "replacement", fix=True)
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job["groups"]["ori-harness"]["branch"], "replacement")
            self.assertFalse(git(harness, "for-each-ref", "refs/ori/").stdout)
        self.assertEqual(calls, ["app", "harness"])

    def test_pre_dispatch_interruption_does_not_block_resume(self):
        with patch("ori.agents.tasks.save", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.call("run", *TASK, *NATIVE)
        (job,) = self.call("status")["runs"]
        self.assertEqual(job["status"], "pending")
        resumed = self.call("resume", job["id"])
        self.assertEqual(self.submit(resumed, "Assessment")["status"], "completed")

    def test_direct_findings_feed_repairs_and_skip_audit_assessment(self):
        self.journal(self.repo, "add", TEST, "--title", "Manual", text="Already present")
        self.journal(self.repo, "add", SECOND, "--title", "Deferred", "--priority", "high",
                     "--mr", "https://git.example/app/-/merge_requests/9", "--thread", "d1",
                     "--head", self.base, "--base", self.base, "--reason", "Existing issue",
                     text="Independent of this series")
        self.assertEqual(self.call("plan", "--all", kind="triage")["targets"], 0)
        repair = self.full_plan(fix=True)
        self.assertEqual([row["id"] for row in repair["known"]], ["F-2", "F-1"])
        self.assertEqual(len(self.full_plan(*TASK)["known"]), 2)
        self.journal(self.repo, "assess", "O-1", "pending", "--reason", "Check evidence")
        source = self.seed(OTHER)
        triage = self.full_plan(kind="triage")
        self.assertEqual(triage["origin"], source["id"])
        self.assertEqual(list(triage["versions"]), ["O-3"])
        self.assertEqual(self.findings("--run", source["id"]), [])
        self.assertEqual(self.full_plan(fix=True)["targets"], [SECOND])

    def test_empty_run_never_expands_to_unrelated_items(self):
        self.accepted(TEST)
        self.seed(SECOND)
        for kind in ("fix", "triage"):
            with self.assertRaisesRegex(CheckError, "empty audit run"):
                self.call("plan", "--run", "", kind=kind)

    def test_linked_priority_follows_save_order(self):
        self.seed(TEST, SECOND)
        self.entry("assess", "O-1", "confirmed", "--priority", "normal", "--reason", "Valid")
        self.entry("assess", "O-2", "confirmed", "--priority", "normal",
                   "--finding", "F-1", "--reason", "Linked")
        job = self.triage("--reassess", "O-1", "O-2")
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "assess", "O-2", "confirmed", "--priority", "low", "--reason", "Rare")
        self.journal(work, "assess", "O-1", "confirmed", "--priority", "high", "--reason", "Often")
        self.submit(job, "Done")
        self.assertEqual(self.findings("F-1")[0]["priority"], "high")

    def test_linked_manual_priority_wins_over_staged_reassessment(self):
        run = self.seed(TEST, SECOND)
        self.approve(run)
        selected = self.entry("list", "--all", "--run", run["id"])["items"]
        self.assertEqual([r["id"] for r in selected], ["app:F-1", "app:F-2"])
        self.audit_reply(self.call("run", *TASK, *NATIVE, *DEFER), [issue(TEST, "Another trace")])
        self.entry("assess", "O-3", "confirmed", "--priority", "normal",
                   "--finding", "F-1", "--reason", "Linked")
        job = self.triage("--reassess", "O-1")
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "assess", "O-1", "confirmed", "--priority", "low", "--reason", "Rare")
        self.entry("assess", "O-3", "confirmed", "--priority", "high", "--reason", "Frequent")
        self.assertEqual(self.submit(job, "Done")["skipped"], 1)
        self.assertEqual(self.findings("F-1")[0]["priority"], "high")

    def test_assigned_search_uses_the_issuing_store_and_path(self):
        self.seed(TEST, SECOND)
        job = self.call("run", *TASK, *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.empty_registry()
        row, = self.journal(work, "search", "private", TEST)["items"]
        self.assertEqual(row["path"], TEST)
        self.assertEqual(self.journal(work, "show", "O-1")["items"][0]["description"],
                         issue(TEST)["description"])
        self.journal(work, "search", "private", "--source", "mr", ok=False)

    def test_manual_decision_wins_over_stale_repair_and_assessment(self):
        self.seed(TEST)
        job = self.triage()
        answer = self.decisions(job, "rejected")
        self.journal(self.repo, "assess", "O-1", "confirmed", "--priority", "high",
                     "--reason", "Confirmed independently")
        self.assertEqual(self.submit(job, answer)["skipped"], 1)
        repair = self.fix(*NATIVE)
        work = Path(repair["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "reopen", "F-1", ok=False)
        self.journal(self.repo, "assess", "O-1", "pending", "--reason", "Need more data")
        self.assertEqual(self.close(repair)["findings"][0]["action"], "finding-changed")
        self.assertEqual(self.discoveries()[0]["assessment"], "pending")

    def test_journal_add_and_plain_audit_report(self):
        job = self.call("run", *TASK, *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "add", TEST, "--title", "Test", "--priority", "high",
                     text="why", ok=False)
        self.journal(work, "add", "../file", "--title", "Test", text="why", ok=False)
        self.journal(work, "show", ok=False)
        title = "A full title " * 10
        self.journal(work / "app", "add", TEST, "--title", title, text="**why**")
        done = self.submit(job, "# Findings\nOne issue.")
        self.assertEqual(
            Path(done["passes"]["A-1"]["report"]).read_text(), "# Findings\nOne issue."
        )
        (brief,) = self.journal(self.repo, "list", "--assessment", "pending")["items"]
        self.assertEqual(brief["title"], title)
        self.assertEqual(brief["project"], "app")
        self.assertNotIn("profile", brief)
        self.assertNotIn("description", brief)
        (full,) = self.journal(self.repo, "show", "--assessment", "pending", brief["id"])["items"]
        self.assertEqual(full["description"], "**why**")
        self.assertEqual(full["base"], self.base)

    def test_interruption_preserves_findings_and_skips_malformed_checkpoints(self):
        a = self.call("run", *TASK, "app/parser", *NATIVE)
        saved = Path(a["folder"]) / "A-1/observations"
        record_findings(saved.parent / "work", issue(TEST))
        (saved / "broken.json").write_text("{")
        attempt = read(saved.parent / "job.json")["history"][-1]["id"]
        save(saved / "bad.json", dict(issue("../outside"), attempt=attempt))
        save(saved / "evidence.json", dict(issue(SECOND), evidence=[], attempt=attempt))
        pause = self.submit(a, "partial", "--paused")
        errors = pause["passes"]["A-1"]["checkpoint_errors"]
        self.assertEqual(len(errors), 3)
        self.assertIn("expected a tracked finding path", str(errors))
        self.assertIn("expected text for evidence", str(errors))
        self.assertFalse(self.discoveries()[0]["complete"])
        resume = self.call("resume", a["id"])
        with self.assertRaisesRegex(CheckError, "invalid checkpoints"):
            self.submit(resume, "Done")
        (saved / "broken.json").unlink()
        (saved / "evidence.json").unlink()
        attempt = read(saved.parent / "job.json")["history"][-1]["id"]
        save(saved / "bad.json", dict(issue(SECOND), attempt=attempt))
        self.submit(self.call("resume", a["id"]), "Done")
        items = self.discoveries()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["id"], "O-1")
        self.assertTrue(items[0]["complete"])

    def test_native_pause_preserves_observations(self):
        a = self.call("run", *TASK, *NATIVE)
        partial = self.audit_reply(a, [issue(TEST)], "--paused")
        saved = self.audit_records(partial)
        self.assertEqual(len(saved), 1)
        self.assertFalse(self.discoveries()[0]["complete"])
        completed = self.submit(self.call("resume", a["id"]), "Assessment")
        self.assertEqual(self.audit_records(completed), saved)

    def test_checkpoint_survives_a_killed_process(self):
        a = self.call("run", *DEFER, *TASK, *NATIVE)
        target = Path(a["folder"]) / "A-1"
        record_findings(target / "work", issue(TEST))
        job = read(target / "job.json")
        job["status"] = "running"
        save(target / "job.json", job)
        attempt = target / job["history"][-1]["id"]
        response = attempt / "response.txt"
        response.write_text("First attempt")
        usage = dict(execution_seconds=3, tokens=dict(input=4))
        save(attempt / "executor/usage.json", usage)
        state = self.call("status", a["id"])
        self.assertEqual(state["passes"]["A-1"]["controller"], "missing")
        resumed = self.call("resume", a["id"])
        self.assertFalse(self.discoveries()[0]["complete"])
        started = read(target / "job.json")["history"][-1]["started"]
        with patch("ori.agents.tasks.time.time", return_value=started + 5):
            self.submit(resumed, "Finished", "--execution-seconds", "4")
        row = self.call("status", a["id"])["passes"]["A-1"]
        self.assertEqual(row["execution_seconds"], 7)
        self.assertIsNone(row["elapsed_seconds"])
        self.assertIsNone(row["coordination_seconds"])
        self.assertEqual(len(self.discoveries()), 1)
        with database.connect("app") as db:
            states = [s for s, in db.execute("SELECT status FROM attempts ORDER BY number")]
            self.assertEqual(states, ["interrupted", "completed"])
            first, second = db.execute("SELECT response,usage FROM attempts ORDER BY number")
            self.assertEqual(first["response"], str(response))
            self.assertEqual(json.loads(first["usage"]), usage)
            self.assertNotEqual(second["response"], str(response))
            self.assertNotIn("tokens", json.loads(second["usage"]))

    def test_overdue_resume_retains_original_deadline_and_pinned_model(self):
        a = self.call("run", *TASK, "--time", "1s", *NATIVE)
        self.submit(a, "draft", "--paused")
        with patch("time.time", return_value=a["deadline"] + 30):
            resumed = self.call("resume", a["id"])
        self.assertEqual(a["deadline"], resumed["deadline"])
        self.assertEqual(resumed["passes"]["A-1"]["model"], "live-native")
        self.assertIn(
            "Soft deadline", Path(resumed["passes"]["A-1"]["task"]["prompt"]).read_text()
        )

    def test_unavailable_scope_stops_before_model_dispatch(self):
        with patch.object(execution, "invoke", side_effect=AssertionError):
            with self.assertRaisesRegex(CheckError, "no tracked files"):
                self.call("run", *TASK, "app/no-such-component", *NATIVE)

    def test_kimi_failure_preserves_a_checkpoint_without_a_final_answer(self):
        def fail(root, prompt, folder, settings):
            self.assertTrue(settings["observations"])
            record_findings(root, issue(SOURCE))
            raise CheckError("timeout")

        with patch.object(execution, "invoke", side_effect=fail):
            with self.assertRaisesRegex(CheckError, "timeout"):
                self.call("run", "--prompt", "trace", "--executor", "kimi")
        self.assertEqual(len(self.full_plan("--prompt", "trace")["known"]), 1)
        self.assertEqual(self.call("status")["runs"][0]["status"], "paused")

    def test_only_new_findings_with_project_index_and_retry(self):
        self.seed(TEST, SECOND)
        job = self.call("run", *TASK, TEST, *NATIVE)
        prompt = Path(job["passes"]["A-1"]["task"]["prompt"]).read_text()
        self.assertNotIn("known.json", prompt)
        self.assertIn("ori journal list", prompt)
        self.assertIn("Report only new findings", prompt)
        self.assertNotIn("update", prompt.lower())
        self.assertNotIn("profile", prompt)
        self.assertNotIn("O-1", prompt)
        self.assertNotIn(issue(TEST)["title"], prompt)
        self.assertNotIn("O-2", prompt)
        self.assertNotIn("private evidence", prompt)
        self.assertNotIn('"trigger"', prompt)
        folder = Path(job["folder"])
        self.assertFalse((folder / "known").exists())
        self.assertEqual(
            read(folder / "known.json"),
            [
                dict(id=f"O-{i}", path=p, title=issue(p)["title"])
                for i, p in enumerate((TEST, SECOND), 1)
            ],
        )
        rejected = "My first report"
        record_findings(folder / "A-1/work", issue("missing"))
        with self.assertRaisesRegex(CheckError, "tracked finding"):
            self.submit(job, rejected)
        job = self.call("resume", job["id"])
        done = self.audit_reply(job, [issue(TEST), issue(TEST, "New issue")])
        self.assertEqual([item["id"] for item in self.audit_records(done)], ["O-3"])
        self.assertEqual(self.discoveries("O-1")[0]["assessments"], [])
        history = json.loads((Path(job["folder"]) / "A-1/job.json").read_bytes())["history"]
        self.assertEqual(Path(history[0]["response"]).read_text(), rejected)

    def test_known_finding_closed_during_audit_is_not_recreated(self):
        self.accepted(TEST)
        job = self.call("run", *TASK, SECOND, *NATIVE)
        self.close(self.fix("F-1", *NATIVE))
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (saved,) = self.journal(work, "show", "O-1")["items"]
        self.assertEqual(saved, dict(issue(TEST), id="O-1"))
        done = self.audit_reply(job, [issue(TEST)])
        self.assertEqual(self.audit_records(done), [])
        self.assertEqual(self.findings(), [])
        self.assertEqual(len(self.findings("--closed")), 1)
        # A later investigation can still discover a regression.
        self.assertEqual(self.audit_records(self.seed(TEST))[0]["id"], "O-2")

    def test_only_checkpoints_create_findings_and_never_change_existing_ones(self):
        self.seed(TEST)
        job = self.call("run", *TASK, TEST, *NATIVE)
        update = dict(id="O-1", evidence="another path")
        path = Path(job["folder"]) / "A-1/observations/old.json"
        attempt = read(path.parent.parent / "job.json")["history"][-1]["id"]
        save(path, dict(update, attempt=attempt))
        with self.assertRaisesRegex(CheckError, "only new observations"):
            self.submit(job, "Assessment")
        path.unlink()
        job = self.call("resume", job["id"])
        answer = json.dumps(dict(updates=[update], findings=[issue(SECOND)]))
        done = self.submit(job, answer)
        self.assertEqual(self.audit_records(done), [])
        self.assertEqual(Path(done["passes"]["A-1"]["report"]).read_text(), answer)
        self.assertEqual(self.discoveries("O-1")[0]["assessments"], [])

    def test_auditor_queries_only_the_launch_snapshot(self):
        long_title = "Repeated word " * 12 + "lastword"
        original = dict(issue(TEST, long_title), description="Граница [100%]")
        run = self.call("run", *DEFER, *TASK, *NATIVE)
        source = self.audit_reply(run, [original, issue(OTHER)])
        assessment = self.triage("--run", source["id"])
        self.submit(assessment, self.decisions(assessment, "rejected", "confirmed"))
        job = self.call("run", *DEFER, *TASK, SECOND, *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.seed(SECOND)
        self.assertEqual(self.journal(work, "list", SECOND)["items"], [])
        self.assertEqual(self.journal(work, "search", "latency")["items"], [])
        self.journal(work, "show", "O-3", ok=False)
        self.journal(work, "show", TEST, ok=False)
        self.journal(work, "close", "O-1", "--reason", "invalid", ok=False)
        self.journal(work, "list", "--assessment", "all", ok=False)
        (brief,) = self.journal(work / "app", "list", "app/parser/")["items"]
        self.assertEqual(brief["id"], "O-1")
        self.assertNotIn("description", brief)
        for text in ("counter.c", "LASTWORD", "граница [100%]"):
            self.assertEqual(self.journal(work, "search", text)["items"], [brief])
        reassess = self.triage("--reassess", "O-1")
        self.submit(reassess, self.decisions(reassess, "confirmed"))
        (detail,) = self.journal(work, "show", "O-1")["items"]
        self.assertEqual(detail, dict(original, id="O-1", rejected="evidence for O-1"))

    def test_assignment_pages_preserve_the_selection_and_complete_descriptions(self):
        findings = [issue(TEST, f"Topic {n}") for n in range(21)]
        original = self.audit_reply(self.call("run", *DEFER, *TASK, *NATIVE), findings)
        query = ("show", "--run", original["id"], "--assessment", "all")
        all_rows = self.journal(self.repo, *query)["items"]
        self.assertEqual(len(all_rows), 21)
        self.assertEqual(self.journal(self.repo, *query, "--page", "2")["items"], all_rows[5:10])
        audit = self.call("run", *DEFER, *TASK, *NATIVE)
        work = Path(audit["passes"]["A-1"]["task"]["workspace"])
        first = self.journal(work, "search", "topic")
        self.assertEqual((len(first["items"]), first["total"], first["next_page"]), (20, 21, 2))
        last = self.journal(work, "search", "topic", "--page", "2")
        self.assertEqual([x["id"] for x in last["items"]], ["O-21"])
        self.assertIsNone(last["next_page"])
        self.journal(work, "list", "--page", "0", ok=False)
        ids = [f"O-{n}" for n in range(6, 0, -1)]
        more = self.journal(work, "show", *ids, "--page", "2")
        self.assertEqual(more["items"], [dict(findings[0], id="O-1")])
        triage = self.triage("--run", original["id"])
        for kind in ("triage", "fix"):
            job = triage if kind == "triage" else self.fix(*NATIVE)
            task = job["passes"]["A-1"]["task"]
            self.assertIn("--page", Path(task["prompt"]).read_text())
            root = Path(task["workspace"])
            self.journal(root, "search", "topic", ok=False)
            self.assertEqual(self.journal(root, "list")["next_page"], 2)
            page = self.journal(root, "show")
            self.assertEqual((len(page["items"]), page["total"], page["next_page"]), (5, 21, 2))
            second = self.journal(root, "show", "--page", "2")
            expected = "O-6" if kind == "triage" else "F-6"
            self.assertEqual(second["items"][0]["id"], expected)
            if kind == "triage":
                self.submit(job, self.decisions(job, *(["confirmed"] * 21)))

    def test_blind_audit_omits_index_and_keeps_independent_evidence(self):
        self.seed(TEST)
        blind = self.full_plan(*TASK, TEST, "--blind")
        self.assertEqual(blind["known"], [])
        blind = self.call("run", *TASK, TEST, "--blind", *NATIVE)
        self.assertFalse((Path(blind["folder"]) / "known.json").exists())
        blind_prompt = Path(blind["passes"]["A-1"]["task"]["prompt"]).read_text()
        self.assertNotIn("../../known", blind_prompt)
        work = Path(blind["passes"]["A-1"]["task"]["workspace"])
        self.assertEqual(self.journal(work, "list")["items"], [])
        self.assertEqual(self.journal(work, "search", "setup")["items"], [])
        self.journal(work, "show", "O-1", ok=False)
        self.assertNotIn("update", blind_prompt.lower())
        self.audit_reply(blind, [issue(TEST)])
        self.assertEqual(len(self.discoveries(TEST)), 2)

    def test_verbatim_question_without_injected_guides(self):
        request = "  Study the boundary.\r\n  $HOME 'quotes' 🙂\r\n"
        for opts in ([], [TEST], [SOURCE]):
            job = self.call("run", *opts, *NATIVE, "--prompt", "-", text=request)
            task = job["passes"]["A-1"]["task"]
            prompt = Path(task["prompt"]).read_bytes()
            self.assertTrue(prompt.endswith(request.encode()))
            self.assertIn(self.base.encode(), prompt)
            self.assertNotIn(GUI.encode(), prompt)
            self.assertEqual(task["dispatch"]["reasoning_effort"], "xhigh")
            self.assertEqual(self.call("resume", job["id"]), job)
            done = self.submit(job, "Assessment")
            self.assertEqual(done["status"], "completed")
            self.assertNotIn("branch", done)

    def test_full_checkout_and_reports_are_fresh(self):
        self.git("commit", "-qm", "next revision", "--allow-empty")
        (self.repo / SOURCE).write_text("private work")
        (self.repo / "untracked").touch()
        first = self.call("run", *TASK, TEST, *NATIVE)
        task = first["passes"]["A-1"]["task"]
        root = Path(task["workspace"])
        self.assertEqual(git(root, "rev-parse", "HEAD^").stdout.strip(), self.base)
        self.assertTrue((root / "test/unlisted/example_test.go").exists())
        self.assertFalse((root / "untracked").exists())
        self.assertEqual((root / SOURCE).read_text(), SOURCE + "\n")
        answer = "Review\r\n" + "ä" * 4096
        done = self.submit(first, answer, "--tokens", '{"output":10}')
        self.assertEqual(done["passes"]["A-1"]["tokens"], {"output": 10})
        status = self.call("status", done["id"], "--reports")
        self.assertEqual(status["passes"]["A-1"]["answer"], answer)
        second = self.call("run", *TASK, TEST, *NATIVE)
        self.assertNotEqual(first["id"], second["id"])
        root = Path(second["passes"]["A-1"]["task"]["workspace"])
        for p in (TEST, SOURCE, GUI, "app/parser/AGENTS.md"):
            self.assertTrue((root / p).is_file())
        for p in (SECOND, OTHER, "test"):
            self.assertTrue((root / p).exists())
        self.assertEqual(len(self.call("status")["runs"]), 2)

    def test_absent_guides_and_empty_instructions_do_not_block_either_skill(self):
        self.git("rm", GUI, "README.md")
        (self.repo / "AGENTS.md").write_text("")
        self.git("add", "AGENTS.md")
        self.git("commit", "-qm", "remove guide")
        (self.repo / GUI).write_text("private")
        a = self.call("run", *TASK, *NATIVE)
        task = a["passes"]["A-1"]["task"]
        self.assertFalse((Path(task["workspace"]) / GUI).exists())
        self.assertNotIn(GUI, Path(task["prompt"]).read_text())
        self.approve(self.audit_reply(a, [issue(TEST)]))
        job = self.fix(*NATIVE)
        self.assertNotIn(GUI, Path(job["passes"]["A-1"]["task"]["prompt"]).read_text())
        self.submit(job, "Leave open")
        self.assertEqual(self.call("plan", *TASK, "--ref", self.base)["base"], self.base)

    def test_native_timing_is_measured_per_attempt(self):
        first = self.call("run", *TASK, TEST, *NATIVE)
        key = "--execution-seconds"
        for value in ("-1", "nan", "inf", "999999"):
            with self.subTest(value=value), self.assertRaisesRegex(CheckError, "seconds"):
                self.submit(first, "bad timing", key, value)
        self.assertEqual(self.call("status", first["id"]), first)
        folder = Path(first["folder"]) / "A-1"
        started = json.loads((folder / "job.json").read_text())["history"][-1]["started"]
        with patch("ori.agents.tasks.time.time", return_value=started + 6):
            self.submit(first, "partial", "--paused", key, "4.5")
        resumed = self.call("resume", first["id"])
        started = json.loads((folder / "job.json").read_text())["history"][-1]["started"]
        with patch("ori.agents.tasks.time.time", return_value=started + 4):
            self.submit(resumed, "Assessment", key, "2")
        row = self.call("status", first["id"])["passes"]["A-1"]
        self.assertEqual(row["elapsed_seconds"], 10)
        self.assertEqual(row["execution_seconds"], 6.5)
        self.assertEqual(row["coordination_seconds"], 3.5)

    def test_pause_resume_and_stale_assignment(self):
        first = self.call("run", *TASK, *NATIVE, "--effort", "ultra")
        task = first["passes"]["A-1"]["task"]
        self.assertEqual(task["dispatch"]["reasoning_effort"], "ultra")
        with self.assertRaisesRegex(CheckError, "model or effort"):
            self.submit(first, "wrong", "--model", "another")
        paused = self.submit(first, "Partial result", "--paused")
        self.assertEqual(paused["status"], "paused")
        self.git("commit", "--allow-empty", "-qm", "update")
        resumed = self.call("resume", first["id"])
        self.assertEqual(resumed["base"], self.base)
        new_task = resumed["passes"]["A-1"]["task"]
        self.assertNotEqual(task["attempt"], new_task["attempt"])
        self.assertIn("Partial result", Path(new_task["prompt"]).read_text())
        with self.assertRaisesRegex(CheckError, "stale"):
            self.submit(first, "late")
        done = self.submit(resumed, "Assessment", "--execution-seconds", "0")
        self.assertEqual(done["passes"]["A-1"]["attempts"], 2)
        self.assertIsNone(done["passes"]["A-1"]["execution_seconds"])
        self.assertIsNone(done["passes"]["A-1"]["coordination_seconds"])
        self.assertEqual(self.call("resume", first["id"]), done)

    def test_read_only_enforced(self):
        a = self.call("run", *TASK, *NATIVE)
        (Path(a["passes"]["A-1"]["task"]["workspace"]) / TEST).unlink()
        with self.assertRaisesRegex(CheckError, "read-only"):
            self.submit(a, "done")
        self.assertEqual(self.call("status", a["id"])["status"], "paused")

    def test_series_uses_pinned_develop_with_dirty_index_and_worktree(self):
        self.git("switch", "-qc", "feature")
        self.git("commit", "--allow-empty", "-qm", "feature")
        (self.repo / SOURCE).write_text("staged")
        self.git("add", SOURCE)
        (self.repo / TEST).write_text("unstaged")
        (self.repo / "untracked").touch()
        before = self.git("status", "--porcelain")
        index = self.git("write-tree")
        self.accepted(TEST, SECOND)
        job = self.fix("app/parser", *NATIVE)
        root = Path(job["passes"]["A-1"]["task"]["workspace"])
        (root / TEST).write_text("first\n")
        (root / SECOND).write_text("second\n")
        self.git("branch", "-f", "develop", "HEAD")
        done = self.commit(job, [TEST], [SECOND])
        branch = done["branch"]
        self.assertTrue(branch.startswith("alice/fix-app-"))
        self.assertEqual(self.git("rev-parse", branch + "~2"), self.base)
        self.assertEqual(self.git("show", branch + "~:" + SECOND), SECOND)
        self.assertEqual(self.git("show", branch + ":" + SECOND), "second")
        self.assertEqual(self.git("show", branch + ":" + TEST), "first")
        self.assertEqual(self.git("show", branch + ":" + SOURCE), SOURCE)
        self.assertEqual(self.git("rev-parse", branch), done["head"])
        self.assertEqual(self.git("branch", "--show-current"), "feature")
        self.assertEqual(self.git("write-tree"), index)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.call("resume", job["id"], fix=True), done)

    def test_editor_can_build_the_series_in_a_linked_private_worktree(self):
        harness = self.harness()
        self.audit_file("ori-harness", "script")
        job = self.fix("--project", "ori-harness", *NATIVE, "--branch", "topic")
        root = Path(job["passes"]["A-1"]["task"]["workspace"])
        primary = root
        linked = root / "editor"
        git(primary, "worktree", "add", "-b", "topic", str(linked), job["base"])
        (linked / "script").write_text("prepared")
        git(linked, "commit", "-qam", "workflow: handle an empty input")
        expected = git(linked, "rev-parse", "HEAD").stdout.strip()
        git(primary, "worktree", "remove", str(linked))
        done = self.submit(job, "Committed in a linked worktree.")
        self.assertEqual(done["head"], expected)
        self.assertEqual(git(harness, "rev-parse", "topic").stdout.strip(), expected)
        self.assertEqual((harness / "script").read_text(), "dirty")

    def test_fix_uses_registered_branch_even_when_audit_overrides_ref(self):
        self.git("switch", "-qc", "experiment")
        self.git("commit", "--allow-empty", "-qm", "experimental change")
        job = self.call("run", *TASK, "--ref", "experiment", *NATIVE)
        self.assertEqual(job["base"], self.git("rev-parse", "HEAD"))
        self.approve(self.audit_reply(job, [issue(TEST)]))
        self.assertEqual(self.call("plan", fix=True)["base"], self.base)

    def test_repeat_before_merge_does_not_consume_or_change_findings(self):
        self.accepted(TEST)
        before = self.findings()
        for value in ("one", "two"):
            job = self.fix(*NATIVE, "--branch", value)
            work = Path(job["passes"]["A-1"]["task"]["workspace"])
            self.assertEqual((work / TEST).read_text(), TEST + "\n")
            (work / TEST).write_text(value)
            self.commit(job, [TEST])
            self.assertEqual(self.git("show", value + ":" + TEST), value)
            self.assertEqual(self.findings(), before)

    def test_resume_after_native_pause_keeps_commits_and_requires_a_fresh_close(self):
        self.accepted(TEST, SECOND)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "close", "F-1", "--reason", "obsolete")
        self.journal(work, "close", "F-2", "--reason", "already fixed")
        (work / SECOND).write_text("fixed")
        head = commit_series(work, [SECOND])
        paused = self.submit(job, "Work in progress", "--paused")
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(len(self.findings()), 2)
        resumed = self.call("resume", job["id"], fix=True)
        task = resumed["passes"]["A-1"]["task"]
        prompt = Path(task["prompt"]).read_text()
        self.assertIn("F-1", prompt)
        self.assertIn("obsolete", prompt)
        self.assertIn("F-2", prompt)
        self.assertIn("already fixed", prompt)
        clean = work / "verify"
        git(work, "worktree", "add", "--detach", str(clean), resumed["base"])
        self.journal(clean, "close", "F-1", "--reason", "confirmed on base")
        git(work, "worktree", "remove", str(clean))
        done = self.submit(resumed, "Done")
        self.assertEqual(done["head"], head)
        self.assertEqual([x["id"] for x in self.findings()], ["F-2"])
        self.assertEqual(self.findings("--closed")[0]["reason"], "confirmed on base")

    def test_repair_timeout_does_not_close_a_finding_fixed_on_retry(self):
        def fail(root, prompt, folder, settings):
            self.journal(root, "close", "F-1", "--reason", "assumed fixed")
            raise CheckError("timeout")

        def recover(root, prompt, folder, settings):
            self.assertIn("assumed fixed", prompt)
            (root / TEST).write_text("fixed during retry")
            commit_series(root, [TEST])
            return "Prepared a fix", {}

        self.accepted(TEST)
        with patch.object(execution, "invoke", side_effect=fail):
            with self.assertRaisesRegex(CheckError, "timeout"):
                self.fix(TEST, "--timeout", "60")
        (job,) = self.call("status", fix=True)["runs"]
        with patch.object(execution, "invoke", side_effect=recover):
            done = self.call("resume", job["id"], fix=True)
        self.assertFalse(done["findings"])
        self.assertEqual(self.git("show", done["head"] + ":" + TEST), "fixed during retry")
        self.assertEqual([x["id"] for x in self.findings()], ["F-1"])

    def test_fix_marks_closed_only_on_develop_then_allows_reopening(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("fixed")
        done = self.commit(job, [TEST])
        self.assertEqual(self.findings()[0]["status"], "open")
        self.assertEqual(self.full_plan(fix=True)["targets"], [TEST])
        self.git("merge", "--ff-only", done["branch"])
        new = self.fix("F-1", *NATIVE)
        done = self.close(new)
        self.assertNotIn("branch", done)
        self.assertEqual(self.findings(), [])
        self.assertEqual(self.findings("--closed")[0]["base"], self.base)
        self.assertEqual(self.full_plan(*TASK, TEST)["known"], [])
        self.entry("reopen", "F-1")
        self.assertEqual(len(self.findings()), 1)

    def test_no_closure_on_invalid_result_or_stale_base(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "close", "F-2", "--reason", "invalid", ok=False)
        self.journal(work, "add", TEST, "--title", "new", text="why", ok=False)
        self.assertTrue(self.findings())
        self.git("commit", "--allow-empty", "-qm", "move develop")
        done = self.close(job)
        self.assertEqual(done["findings"][0]["action"], "base-changed")
        self.assertTrue(self.findings())

    def test_editor_owns_series_including_repeated_paths_and_plain_report(self):
        self.accepted(TEST, SECOND)
        request = "  Keep the public contract.\r\nUse the project conventions.\r\n"
        job = self.call("run", TEST, *NATIVE, "--prompt", "-", text=request, fix=True)
        task = job["passes"]["A-1"]["task"]
        self.assertTrue(Path(task["prompt"]).read_bytes().endswith(request.encode()))
        work = Path(task["workspace"])
        (brief,) = self.journal(work, "list")["items"]
        self.assertEqual(brief["id"], "F-1")
        self.journal(work, "show", "F-2", ok=False)
        finding, = self.journal(work, "show")["items"]
        self.assertEqual(finding["observations"][0]["base"], self.base)
        (work / TEST).write_text("first")
        first = commit_series(work, [TEST])
        self.assertEqual(git(work, "show", "-s", "--format=%an", first).stdout.strip(), "Test")
        (work / TEST).write_text("second")
        (work / "helper").write_bytes(b"\x00\xff")
        git(work, "add", ".")
        git(work, "commit", "-qm", "test(parser): finish", "-m", "Body by the editor.")
        tip = git(work, "rev-parse", "HEAD").stdout.strip()
        answer = "# Result\r\n" + "é" * 8192
        done = self.submit(job, answer)
        self.assertEqual(done["head"], tip)
        self.assertEqual(self.git("rev-parse", done["branch"] + "^"), first)
        self.assertEqual(done["passes"]["A-1"]["additional_files"], ["helper"])
        report = self.call("status", done["id"], "--reports", fix=True)
        self.assertEqual(report["passes"]["A-1"]["answer"], answer)
        self.assertEqual(self.findings()[0]["history"][0]["action"], "create")
        self.assertFalse(work.exists())

    def test_uncommitted_work_is_preserved_and_reported_without_synthetic_commit(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("unfinished")
        done = self.submit(job, "Incomplete")
        self.assertNotIn("branch", done)
        self.assertTrue(done["warnings"])
        self.assertEqual((Path(done["workspace"]) / TEST).read_text(), "unfinished")
        self.assertEqual(self.findings()[0]["status"], "open")

    def test_repair_keeps_private_stashes_with_or_without_a_series(self):
        self.accepted(TEST, SECOND)
        for committed in (False, True):
            with self.subTest(committed=committed):
                job = self.fix(*NATIVE)
                work = Path(job["passes"]["A-1"]["task"]["workspace"])
                if committed:
                    (work / TEST).write_text("fixed")
                    commit_series(work, [TEST])
                (work / SECOND).write_text("unfinished")
                git(work, "stash", "push", "-q")
                done = self.submit(job, "Deferred the second fix")
                self.assertEqual("branch" in done, committed)
                self.assertEqual(Path(done["workspace"]), work)
                self.assertIn("Stashed", " ".join(done["warnings"]))
                self.assertEqual(git(work, "show", "stash:" + SECOND).stdout, "unfinished")

    def test_delivery_conflict_never_overwrites_or_reruns(self):
        self.accepted(TEST)
        a = self.fix(*NATIVE, "--branch", "mine")
        root = Path(a["passes"]["A-1"]["task"]["workspace"])
        (root / TEST).write_text("fix")
        self.git("branch", "mine")
        with self.assertRaisesRegex(CheckError, "exists"):
            self.commit(a, [TEST])
        self.assertEqual(self.git("rev-parse", "mine"), self.base)
        self.assertEqual(self.call("status", a["id"], fix=True)["status"], "undelivered")

        def interrupt(path, data):
            if path.name == "delivery.json":
                raise OSError("interrupted")
            save(path, data)

        with (
            patch.object(repair, "save", interrupt),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            self.call("resume", a["id"], "--branch", "replacement", fix=True)
        self.assertEqual(self.call("status", a["id"], fix=True)["requested_branch"], "replacement")
        done = self.call("resume", a["id"], fix=True)
        self.assertEqual(self.git("rev-parse", "replacement"), done["head"])
        self.assertEqual(done["passes"]["A-1"]["attempts"], 1)

    def test_delivery_checks_the_destination_branch_even_when_the_old_base_exists(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE, "--branch", "mine")
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).write_text("fix")
        self.git("branch", "mine")
        with self.assertRaisesRegex(CheckError, "exists"):
            self.commit(job, [TEST])
        self.git("switch", "--orphan", "other")
        self.git("commit", "--allow-empty", "-qm", "different root")
        self.git("branch", "-M", "develop")
        self.git("switch", "mine")
        self.assertEqual(self.git("rev-parse", "mine"), self.base)
        with self.assertRaisesRegex(ValueError, "another repository"):
            self.call("resume", job["id"], "--branch", "replacement", fix=True)
        self.assertFalse(self.git("branch", "--list", "replacement"))
        self.assertEqual((work / TEST).read_text(), "fix")

    def test_delivery_refuses_an_unborn_branch_even_after_preparation(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE, "--branch", "unborn")
        (Path(job["passes"]["A-1"]["task"]["workspace"]) / TEST).write_text("fix")
        other = self.home / "other"
        self.git("worktree", "add", "--detach", str(other))
        git(other, "switch", "--orphan", "unborn")
        with self.assertRaisesRegex(CheckError, "checked out"):
            self.commit(job, [TEST])
        self.assertFalse(self.git("branch", "--list", "unborn"))
        self.assertEqual(self.call("status", job["id"], fix=True)["status"], "undelivered")

    def interrupted_repair(self):
        self.accepted(TEST, SECOND)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "close", "F-1", "--reason", "obsolete")
        (work / SECOND).write_text("fixed")
        head = commit_series(work, [SECOND])
        with patch.object(records, "record", side_effect=OSError), self.assertRaises(OSError):
            self.submit(job, "One change")
        result = self.call("status", job["id"], fix=True)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.git("rev-parse", result["branch"]), head)
        return result, work

    def test_interruption_after_delivery_before_journaling_reuses_commits(self):
        job, work = self.interrupted_repair()
        with patch.object(execution, "invoke", side_effect=AssertionError):
            done = self.call("resume", job["id"], fix=True)
        self.assertEqual(done["status"], "completed")
        self.assertFalse(work.exists())
        self.assertEqual([f["id"] for f in self.findings()], ["F-2"])

    def test_journal_retry_verifies_owner_before_applying_closures(self):
        job, work = self.interrupted_repair()
        self.git("remote", "add", "origin", "https://git.example/another/repo")
        with self.assertRaisesRegex(ValueError, "another repository"):
            self.call("resume", job["id"], fix=True)
        self.assertTrue(work.exists())
        self.assertEqual(self.git("rev-parse", job["branch"]), job["head"])
        self.assertEqual(len(self.findings("--project", "app")), 2)
        self.git("remote", "remove", "origin")
        done = self.call("resume", job["id"], fix=True)
        self.assertEqual(done["status"], "completed")
        self.assertEqual([f["id"] for f in self.findings()], ["F-2"])

    def test_journal_retry_retains_private_series_if_branch_disappeared(self):
        job, work = self.interrupted_repair()
        self.git("branch", "-D", job["branch"])
        done = self.call("resume", job["id"], fix=True)
        self.assertNotIn("branch", done)
        self.assertEqual(done["delivered_branch"], job["branch"])
        self.assertTrue(done["warnings"])
        self.assertEqual(Path(done["workspace"]), work)
        self.assertEqual(git(work, "rev-parse", "HEAD").stdout.strip(), done["head"])
        self.assertFalse(self.git("branch", "--list", job["branch"]))
        self.assertEqual(done["findings"][0]["action"], "close")

    def test_journal_retry_does_not_restore_reset_branch(self):
        job, work = self.interrupted_repair()
        self.git("branch", "-f", job["branch"], self.base)
        done = self.call("resume", job["id"], fix=True)
        self.assertEqual(self.git("rev-parse", job["branch"]), self.base)
        self.assertEqual(Path(done["workspace"]), work)
        self.assertTrue(work.exists())
        self.assertNotIn("branch", done)

    def test_journal_retry_accepts_descendant_and_reports_new_tip(self):
        job, work = self.interrupted_repair()
        head = job["head"]
        new = self.git("commit-tree", head + "^{tree}", "-p", head, "-m", "Follow-up")
        self.git("branch", "-f", job["branch"], new)
        done = self.call("resume", job["id"], fix=True)
        self.assertEqual(self.git("rev-parse", done["branch"]), new)
        self.assertIn(new, " ".join(done["warnings"]))
        self.assertFalse(work.exists())

    def test_journal_retry_preserves_new_private_edits(self):
        job, work = self.interrupted_repair()
        (work / "notes").write_text("unfinished")
        done = self.call("resume", job["id"], fix=True)
        self.assertEqual(done["branch"], job["branch"])
        self.assertEqual(Path(done["workspace"]), work)
        self.assertEqual((work / "notes").read_text(), "unfinished")

    def test_both_receive_same_pinned_index_and_only_credit_once_each(self):
        self.accepted(TEST)
        invoke = execution.invoke

        def adapter(root, prompt, folder, settings):
            if settings["executor"] == "native":
                return invoke(root, prompt, folder, settings)
            self.assertTrue(settings["read_only"])
            record_findings(root, issue(TEST, "new"))
            return "Assessment", dict(tokens={"input": 7})

        with patch.object(execution, "invoke", side_effect=adapter):
            job = self.call("run", *TASK, TEST, *BOTH)
        task = job["passes"]["A-1"]["task"]
        self.assertEqual(
            Path(task["prompt"]).read_bytes().split(b"\n\n", 1)[1],
            (Path(job["folder"]) / "A-2/prompt.txt").read_bytes(),
        )
        self.assertEqual(len(self.discoveries()), 2)
        done = self.audit_reply(job, [issue(TEST, "new")])
        self.assertEqual(done["status"], "waiting")
        self.assertEqual(self.call("resume", job["id"]), done)
        self.assertEqual(len(self.discoveries()), 3)
        new = self.discoveries("--run", done["id"])
        self.assertEqual({row["executor"] for row in new}, {"kimi", "native"})

    def test_parallel_cli_accepts_native_report_while_kimi_is_running(self):
        # The local stand-in waits for submission before it can return a result.
        model = "kimi-code/k3.1-pro"
        wire = self.home / "sessions/test/session_123/agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        wire.write_text(
            json.dumps(dict(type="profile.bind", modelAlias=model, thinkingEffort="high"))
            + "\n"
            + json.dumps(dict(type="usage.record", model=model, usage={"input": 10}))
            + "\n"
        )
        wrapper = self.home / "bwrap"
        wrapper.write_text("""#!/usr/bin/env python3
from pathlib import Path
import os,time,json
root=Path(os.environ["KIMI_CODE_HOME"])
(root/"active").touch()
for _ in range(500):
    if (root/"release").exists(): break
    time.sleep(.02)
else: raise SystemExit(1)
print(json.dumps(dict(role="assistant", content="Kimi report")))
print(json.dumps(dict(type="session.resume_hint",session_id="session_123")))
""")
        wrapper.chmod(0o700)
        env = dict(os.environ, PATH=str(self.home) + os.pathsep + os.environ["PATH"])
        with subprocess.Popen(
            [COMMAND, "audit", "run", *TASK, TEST, "--executor", "kimi,native"],
            cwd=self.repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                for _ in range(250):
                    if (self.home / "active").exists() or proc.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue((self.home / "active").exists())
                (job,) = self.call("status")["runs"]
                job = self.call("status", job["id"])
                self.assertEqual(job["passes"]["A-1"]["status"], "running")
                self.assertEqual(job["passes"]["A-2"]["status"], "waiting")
                self.assertEqual(self.submit(job, "Assessment", name="A-2")["status"], "running")
                self.assertIsNone(proc.poll())
            finally:
                (self.home / "release").touch()
                stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, stderr)
        done = json.loads(stdout)
        self.assertEqual(done["status"], "completed")
        handoffs = [json.loads(line) for line in stderr.splitlines() if line.startswith("{")]
        self.assertEqual(handoffs, [dict(id=job["id"], task=job["passes"]["A-2"]["task"])])
        self.assertEqual(done["passes"]["A-1"]["tokens"], {"input": 10})
        self.assertEqual(done["passes"]["A-1"]["effort"], "high")
        self.assertEqual(done["passes"]["A-1"]["model"], model)

    def test_kimi_failure_keeps_work_and_settings_for_another_worktree(self):
        def fail(root, prompt, folder, settings):
            self.assertEqual(settings["timeout"], 3600)
            (root / TEST).write_text("unfinished\n")
            raise CheckError("quota reached")

        def recover(root, prompt, folder, settings):
            self.assertIn("quota reached", prompt)
            self.assertEqual(settings["timeout"], 3600)
            self.assertEqual(settings["model"], "kimi-code/k3.1-pro")
            self.assertEqual((root / TEST).read_text(), "unfinished\n")
            commit_series(root, [TEST])
            return "Prepared changes", dict(tokens={"input": 15})

        self.accepted(TEST)
        with patch.object(execution, "invoke", side_effect=fail):
            with self.assertRaisesRegex(CheckError, "quota"):
                self.fix(TEST, "--timeout", "3600")
        (job,) = self.call("status", fix=True)["runs"]
        self.assertEqual(job["status"], "paused")
        clone = self.home / "linked"
        self.git("worktree", "add", "--detach", str(clone), "develop")
        (self.home / "config.toml").write_text("")
        with patch.object(execution, "invoke", side_effect=recover) as adapter:
            done = self.call("resume", job["id"], repo=clone, fix=True)
            self.assertEqual(self.call("resume", job["id"], fix=True), done)
            adapter.assert_called_once()
        self.assertEqual(self.git("show", done["branch"] + ":" + TEST), "unfinished")
        self.assertTrue(done["passes"]["A-1"]["usage_incomplete"])

    def test_existing_can_remove_a_test_and_its_registration(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        (work / TEST).unlink()
        (work / BUILD).write_text("production := keep\n")
        done = self.commit(job, [TEST, BUILD])
        self.assertEqual(self.git("ls-tree", done["head"], "--", TEST), "")
        self.assertEqual(self.git("show", done["head"] + ":" + BUILD), "production := keep")

    def test_custom_repair_can_link_a_supporting_file_to_the_finding(self):
        job = self.call("run", "--prompt", "trace the contract", *NATIVE)
        self.approve(self.audit_reply(job, [issue(SOURCE)]))
        job = self.fix(*NATIVE)
        root = Path(job["passes"]["A-1"]["task"]["workspace"])
        (root / HEADER).write_text("updated contract")
        done = self.commit(job, [HEADER])
        self.assertEqual(self.git("show", done["head"] + ":" + HEADER), "updated contract")
        self.assertEqual(done["passes"]["A-1"]["additional_files"], [HEADER])
        self.assertEqual(self.call("status", done["id"], fix=True), done)

    def test_scoped_repair_is_noop_after_resolution_and_never_charges_a_model(self):
        self.accepted(TEST)
        a = self.fix(*NATIVE)
        self.close(a)
        with patch.object(execution, "invoke", side_effect=AssertionError):
            for value in (TEST, "app/parser", "F-1"):
                self.assertEqual(self.fix(value)["targets"], 0)
            with self.assertRaisesRegex(CheckError, "no matching findings"):
                self.fix("F-9999")

    def test_known_findings_are_shared_across_questions(self):
        job = self.call("run", "--prompt", "Explain this setup.", *NATIVE)
        self.audit_reply(job, [issue(TEST)])
        (item,) = self.discoveries()
        self.assertNotIn("profile", item)
        self.assertEqual(self.full_plan(*TASK)["known"][0]["id"], item["id"])
        self.assertEqual(self.findings(), [])

    def test_closed_anchor_can_also_be_edited_for_another_finding(self):
        self.accepted(TEST, SECOND)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        self.journal(work, "close", "F-1", "--reason", "already obsolete")
        for path in (TEST, SECOND):
            (work / path).write_text("changed")
        done = self.commit(job, [TEST, SECOND])
        self.assertEqual(done["findings"][0]["action"], "close")
        self.assertEqual([x["id"] for x in self.findings()], ["F-2"])

    def test_plan_rejects_retired_modes_and_invalid_time(self):
        with self.assertRaises(CheckError):
            ori_cli.parse_args(["audit", "run", "kunit"])
        for args in [
            ["--profile", "kunit"],
            ["--context-ref", "main"],
            ["--limit", "3"],
            ["--all"],
            ["--context", SOURCE],
            ["kunit", "--mode", "fix"],
            ["--time", "0m"],
            ["--time", "1d"],
            ["--time", "-7"],
            ["--editor", "kimi"],
        ]:
            with (
                self.subTest(args=args),
                self.assertRaises(CheckError),
            ):
                ori_cli.parse_args(["audit", "run", *TASK, *args])

    def test_interruption_before_database_commit_is_pending_even_for_clean_report(self):
        job = self.call("run", *TASK, *NATIVE)
        with patch.object(records, "record", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.submit(job, "Assessment")
        saved = self.call("status", job["id"], "--reports")
        self.assertEqual(saved["status"], "pending")
        self.assertEqual(saved["passes"]["A-1"]["answer"], "Assessment")
        with patch.object(execution, "invoke", side_effect=AssertionError):
            resumed = self.call("resume", job["id"])
        self.assertEqual(resumed["status"], "completed")
        self.assertFalse(self.audit_records(resumed))

    def test_record_replayed_if_interrupted_after_database_commit(self):
        job = self.call("run", *TASK, TEST, *NATIVE)
        record = records.record

        def interrupted(*args, **kwargs):
            record(*args, **kwargs)
            raise OSError("interrupted")

        with patch.object(records, "record", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.audit_reply(job, [issue(TEST)])
        with patch.object(execution, "invoke", side_effect=AssertionError):
            recovered = self.call("resume", job["id"])
        self.assertEqual(recovered["status"], "waiting")
        self.assertEqual(len(self.discoveries()), 1)

    def test_deletion_since_discovery_can_be_reassessed(self):
        self.accepted(TEST)
        self.git("rm", TEST)
        self.git("commit", "-qm", "remove obsolete suite")
        a = self.fix("F-1", *NATIVE)
        self.assertFalse((Path(a["passes"]["A-1"]["task"]["workspace"]) / TEST).exists())
        self.close(a)
        self.assertFalse(self.findings())

    def test_local_repair_leaves_the_original_observation_untouched(self):
        self.accepted(TEST)
        a = self.fix(*NATIVE)
        (Path(a["passes"]["A-1"]["task"]["workspace"]) / TEST).write_text("repair")
        self.commit(a, [TEST])
        (item,) = self.full_plan(fix=True)["known"]
        self.assertNotIn("notes", item)
        self.assertNotIn("model", item)
        observation, = item["observations"]
        self.assertEqual(observation["base"], self.base)
        self.assertTrue(observation["assessment"]["reason"])
        self.assertEqual(observation["description"], issue(TEST)["description"])
        self.assertEqual([x["action"] for x in self.findings()[0]["history"]], ["create"])

    def test_confirmation_and_adoption_are_separate_and_repairs_use_current_evidence(self):
        self.audit_reply(self.call("run", *TASK, *NATIVE), [dict(issue(TEST), evidence="first")])
        self.entry("assess", "O-1", "confirmed", "--reason", "Present in the change")
        self.assertEqual(self.findings(), [])
        self.assertEqual(self.discoveries()[0]["assessment"], "confirmed")
        self.entry("assess", "O-1", "confirmed", "--priority", "normal", "--reason", "On main")
        corrected = dict(issue(SECOND, "Corrected title"), description="Corrected steps",
                         evidence="second")
        self.audit_reply(self.call("run", *TASK, *NATIVE, *DEFER), [corrected])
        self.entry("assess", "O-2", "confirmed", "--priority", "normal", "--reason", "Reproduced",
                   "--finding", "F-1", "--evidence", "Run the reproducer")
        job = self.fix(SECOND, *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        for selectors in ((SECOND,), ("F-1", SECOND)):
            summary, = self.journal(work, "list", *selectors)["items"]
            self.assertEqual((summary["id"], summary["path"], summary["title"]),
                             ("F-1", SECOND, "Corrected title"))
        for paths in ((SECOND,), (TEST, SECOND), ("F-1", SECOND)):
            selected, = self.journal(work, "show", *paths)["items"]
            self.assertEqual(selected["id"], "F-1")
        self.entry("assess", "O-1", "rejected", "--reason", "First trace was unrelated")
        self.assertEqual(self.full_plan(TEST, fix=True)["targets"], 0)
        self.assertEqual(self.full_plan(SECOND, fix=True)["targets"], [SECOND])
        self.git("rm", TEST)
        self.git("update-index", "--add", "--cacheinfo", "160000", self.base, TEST)
        self.git("commit", "-qm", "replace old trace with a submodule")
        self.assertEqual(self.full_plan(TEST, fix=True)["targets"], 0)
        self.assertEqual(self.full_plan(SECOND, fix=True)["targets"], [SECOND])
        selected, = self.full_plan(fix=True)["known"]
        self.assertEqual(selected["id"], "F-1")
        observation, = selected["observations"]
        self.assertEqual(observation["path"], SECOND)
        self.assertEqual(observation["description"], "Corrected steps")
        self.assertEqual(observation["evidence"], "second")
        self.assertEqual(observation["assessment"]["reason"], "Reproduced")
        self.assertEqual(observation["assessment"]["evidence"], "Run the reproducer")
        self.entry("assess", "O-2", "pending", "--reason", "Need a new trace")
        self.assertEqual(self.full_plan(fix=True)["targets"], 0)
        self.assertEqual(len(self.findings()[0]["observations"]), 2)

    def test_assessor_can_reference_only_another_assigned_observation(self):
        self.seed(OTHER)
        source = self.seed(TEST, SECOND)
        job = self.triage("--run", source["id"])
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        args = ("assess", "O-3", "duplicate", "--reason", "Same path", "--duplicate-of")
        self.journal(work, *args, "O-1", ok=False)
        self.journal(work, *args, "O-3", ok=False)
        self.journal(work, *args, "O-2", "--evidence", "Trace", "--attribution", "introduced")
        result = self.submit(job, self.decisions(job, "confirmed"))
        self.assertEqual(result["counts"]["duplicate"], 1)
        self.assertEqual(self.discoveries("O-3")[0]["assessments"][0]["duplicate_of"], "O-2")
        self.entry("assess", "O-3", "pending", "--reason", "Recheck")
        report = self.call("status", job["id"], "--reports", kind="triage")
        saved = report["decisions"]["O-3"]
        self.assertEqual((saved["duplicate_of"], saved["evidence"], saved["attribution"]),
                         ("O-2", "Trace", "introduced"))
        self.assertEqual(len(self.findings()), 1)

    def test_two_auditors_keep_separate_attempts_on_the_same_snapshot(self):
        pair = ("--executor", "native,native")
        for value in ("ambiguous", "native=first", "A-3=unknown"):
            with self.assertRaisesRegex(CheckError, "A-N"):
                self.call("plan", *TASK, *pair, "--model", value)
        job = self.call("run", *DEFER, *TASK, *pair, "--model", "A-1=first",
                        "--model", "A-2=second", "--effort", "A-2=high")
        a, b = job["passes"].values()
        self.assertEqual((a["role"], b["role"]), ("auditor", "auditor"))
        self.assertNotEqual(a["assignment"], b["assignment"])
        self.assertNotEqual(a["task"]["attempt"], b["task"]["attempt"])
        self.assertNotEqual(a["task"]["workspace"], b["task"]["workspace"])
        with self.assertRaisesRegex(CheckError, "stale"):
            self.submit(job, "misrouted", "--assignment", b["assignment"])
        self.submit(job, "draft", "--paused")
        record_findings(Path(b["task"]["workspace"]), issue(TEST))
        measurements = ("--tokens", '{"output":3}', "--execution-seconds", "0")
        partial = self.submit(job, "second answer", *measurements, name="A-2")
        self.assertEqual(self.submit(job, "second answer", *measurements, name="A-2"), partial)
        for body, extra in (("different", measurements), ("second answer", ())):
            with self.assertRaisesRegex(CheckError, "conflicting"):
                self.submit(job, body, *extra, name="A-2")

        self.git("commit", "--allow-empty", "-qm", "new tip")
        self.config.write_text('[audit]\nmodel = "replacement"\n')
        resumed = self.call("resume", job["id"])
        current, completed = resumed["passes"].values()
        self.assertEqual(completed, partial["passes"]["A-2"])
        self.assertEqual(current["assignment"], a["assignment"])
        self.assertEqual(current["task"]["dispatch"]["model"], "first")
        self.assertNotEqual(current["task"]["attempt"], a["task"]["attempt"])
        with self.assertRaisesRegex(CheckError, "stale"):
            self.submit(job, "draft", "--paused")
        done = self.audit_reply(resumed, [issue(TEST)], report="first answer")
        self.assertEqual(self.submit(resumed, "first answer"), done)
        self.assertEqual(self.call("resume", job["id"]), done)
        self.assertEqual(
            {(o["assignment"], o["attempt"]) for o in self.discoveries()},
            {(row["assignment"], row["task"]["attempt"]) for row in (current, b)},
        )
        with database.connect("app") as db:
            self.assertEqual(db.execute("SELECT request FROM runs").fetchone()[0], TASK[1])
            rows = db.execute(
                """SELECT a.slot,a.base,a.model,t.number,t.status,t.usage,
                          t.elapsed_seconds,t.execution_seconds
                   FROM attempts t JOIN assignments a ON a.id=t.assignment
                   ORDER BY a.slot,t.number"""
            ).fetchall()
            self.assertEqual([row[:5] for row in rows], [
                ("A-1", self.base, "first", 1, "paused"),
                ("A-1", self.base, "first", 2, "completed"),
                ("A-2", self.base, "second", 1, "completed"),
            ])
            self.assertEqual(json.loads(rows[2]["usage"])["tokens"], {"output": 3})
            self.assertTrue(all(row["elapsed_seconds"] >= 0 for row in rows))
            self.assertEqual([row["execution_seconds"] for row in rows], [None, None, 0])

    def test_recover_saved_answer_without_reissuing_a_task(self):
        job = self.call("run", *DEFER, *TASK, *NATIVE)
        original = Assignment.sync

        def interrupt(task, saved):
            if saved["status"] == "completed":
                raise OSError("journal unavailable")
            original(task, saved)

        with patch.object(Assignment, "sync", interrupt):
            with self.assertRaisesRegex(OSError, "journal unavailable"):
                self.audit_reply(job, [issue(TEST)])
        self.assertEqual(self.call("status", job["id"])["status"], "pending")
        with patch.object(execution, "native_task", side_effect=AssertionError):
            done = self.call("resume", job["id"])
            self.assertEqual(done["status"], "completed")
            self.assertEqual(self.submit(job, "Assessment"), done)
            self.assertEqual(self.call("resume", job["id"]), done)
        self.assertEqual(done["passes"]["A-1"]["attempts"], 1)
        self.assertEqual(len(self.discoveries()), 1)

    def test_managed_repair_requires_explicit_assignment(self):
        self.accepted(TEST)
        job = self.fix(*NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        other = self.home / "delegate"
        (other / "work").mkdir(parents=True)
        (other / "job.json").write_text("{}")
        for cwd in (work / "app", other / "work", work):
            if cwd == work:
                (work.parent / "observations").rename(work.parent / "saved")
            result = subprocess.run([COMMAND, "journal", "close", "app:F-1", "--reason", "Done",
                                     "--json"], cwd=cwd, text=True, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--assignment", result.stdout)
            self.assertEqual(self.findings()[0]["status"], "open")

    def test_status_rejects_another_slots_workspace_and_stale_attempt(self):
        job = self.call("run", *TASK, "--executor", "native,native")
        folder = Path(job["folder"])
        first = folder / "A-1"
        record_findings(first / "work", issue(TEST))
        path = first / "job.json"
        own = read(path)
        save(path, read(folder / "A-2/job.json"))
        with self.assertRaisesRegex(CheckError, "pinned assignment"):
            self.call("status", job["id"])
        self.assertFalse(self.discoveries())
        for key in ("stale", None, ""):
            own["history"][-1]["id"] = key
            save(path, own)
            with self.assertRaisesRegex(CheckError, "stale assignment"):
                self.call("status", job["id"])
            self.assertFalse(self.discoveries())

    def test_observations_cannot_move_between_slots(self):
        job = self.call("run", *TASK, "--executor", "native,native")
        folder = Path(job["folder"])
        record_findings(folder / "A-2/work", issue(TEST))
        name = "observations/0000.json"
        (folder / "A-1" / name).write_bytes((folder / "A-2" / name).read_bytes())
        state = self.call("status", job["id"])
        self.assertIn("checkpoint_errors", state["passes"]["A-1"])
        self.assertEqual(len(self.discoveries()), 1)

    def test_status_import_after_resume_uses_the_current_attempt_history(self):
        job = self.call("run", *TASK, *NATIVE)
        self.audit_reply(job, [issue(TEST)], "--paused")
        record = records.record

        def resume_before_import(*args, **kwargs):
            with patch.object(records, "record", record):
                self.call("resume", job["id"])
            return record(*args, **kwargs)

        with patch.object(records, "record", side_effect=resume_before_import) as write:
            self.call("status", job["id"])
        write.assert_called_once()
        self.assertEqual(len(self.discoveries()), 1)

    def test_status_accepts_a_checkpoint_written_during_the_scan(self):
        job = self.call("run", *TASK, *NATIVE)
        self.audit_reply(job, [], "--paused")
        scan = runner.private.checkpoints

        def resume_before_scan(folder, validate):
            with patch.object(runner.private, "checkpoints", scan):
                self.call("resume", job["id"])
                record_findings(folder / "work", issue(TEST))
            return scan(folder, validate)

        with patch.object(runner.private, "checkpoints", side_effect=resume_before_scan):
            state = self.call("status", job["id"])
        self.assertNotIn("checkpoint_errors", state["passes"]["A-1"])
        self.assertEqual(len(self.discoveries()), 1)

    def test_status_before_retry_sync_accepts_only_the_saved_prefix(self):
        job = self.call("run", *TASK, *NATIVE)
        self.audit_reply(job, [issue(TEST)], "--paused")
        path = Path(job["folder"]) / "A-1/job.json"
        saved = read(path)
        saved["history"].append(dict(id="new", started=time.time()))
        saved["status"] = "running"
        save(path, saved)
        state = self.call("status", job["id"])
        self.assertEqual(state["passes"]["A-1"]["controller"], "missing")
        self.assertEqual(len(self.discoveries()), 1)
        saved["history"][0]["id"] = "changed"
        save(path, saved)
        with self.assertRaisesRegex(CheckError, "stale assignment"):
            self.call("status", job["id"])

    def test_stale_workspace_cannot_replace_a_completed_assignment(self):
        job = self.call("run", *TASK, *NATIVE)
        path = Path(job["folder"]) / "A-1/job.json"
        waiting = read(path)
        self.submit(job, "completed")
        save(path, waiting)
        with self.assertRaisesRegex(CheckError, "finished attempt"):
            self.call("resume", job["id"])
        waiting["settings"]["model"] = "another"
        save(path, waiting)
        with self.assertRaisesRegex(CheckError, "pinned assignment"):
            self.call("resume", job["id"])

    def test_resume_rejects_restored_auditor_while_assessor_waits(self):
        job = self.call("run", *TASK, *NATIVE)
        path = Path(job["folder"]) / "A-1/job.json"
        waiting = read(path)
        active = self.audit_reply(job, [issue(TEST)])
        self.assertEqual(active["triage"]["status"], "waiting")
        save(path, waiting)
        with self.assertRaisesRegex(CheckError, "finished attempt"):
            self.call("resume", job["id"])

    def test_cannot_mix_efforts_for_one_kimi_alias(self):
        with patch.object(execution, "invoke", side_effect=AssertionError):
            with self.assertRaisesRegex(CheckError, "same effort"):
                self.call("run", *TASK, "--executor", "kimi,kimi",
                          "--effort", "A-1=high", "--effort", "A-2=medium")

    def test_cannot_issue_unlocatable_runs(self):
        runs = database.path("app").parent / "runs"
        runs.parent.mkdir(parents=True, exist_ok=True)
        for folder in (runs, runs / "audit"):
            folder.parent.mkdir(exist_ok=True)
            folder.symlink_to(self.home)
            with self.assertRaisesRegex(CheckError, "linked run"):
                self.call("run", *TASK, *NATIVE)
            folder.unlink()

    def test_paused_native_slot_resumes_when_another_checkout_changed(self):
        job = self.call("run", *TASK, "--executor", "native,native")
        a, b = job["passes"].values()
        (Path(a["task"]["workspace"]) / TEST).write_text("modified")
        with self.assertRaisesRegex(CheckError, "changed files"):
            self.submit(job, "Invalid")
        self.submit(job, "Partial", "--paused", name="A-2")
        with self.assertRaisesRegex(CheckError, "A-1: read-only checkout changed"):
            self.call("resume", job["id"])
        new = self.call("status", job["id"])["passes"]["A-2"]
        self.assertEqual(new["status"], "waiting")
        self.assertNotEqual(new["task"]["attempt"], b["task"]["attempt"])

    def test_assessments_remember_the_attempt_that_staged_them(self):
        self.seed(TEST, SECOND)
        first = self.triage()
        with patch.object(records, "record", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.submit(first, self.decisions(first, "confirmed"), "--paused")
        second = self.call("resume", first["id"], kind="triage")
        self.submit(second, self.decisions(second, "confirmed"))
        attempts = [o["assessments"][-1]["assessor"]["attempt"] for o in self.discoveries()]
        self.assertEqual(attempts, [j["passes"]["A-1"]["task"]["attempt"] for j in (first, second)])

    def test_cli_failure_does_not_block_another_slot_or_repeat_its_work(self):
        started = Barrier(2, timeout=10)
        calls = []

        def execute(root, prompt, folder, settings):
            slot = root.parent.name
            calls.append(slot)
            if calls.count(slot) == 1:
                started.wait()
                if slot == "A-1":
                    raise CheckError("connection lost")
            return "Done", {}

        with patch.object(execution, "invoke", side_effect=execute):
            with self.assertRaisesRegex(CheckError, "connection lost"):
                self.call("run", *TASK, "--executor", "kimi,kimi")
            run, = self.call("status")["runs"]
            saved = self.call("status", run["id"])["passes"]
            self.assertEqual(saved["A-1"]["status"], "paused")
            self.assertEqual(saved["A-2"]["status"], "completed")
            done = self.call("resume", run["id"])
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["passes"]["A-2"], saved["A-2"])
        self.assertCountEqual(calls, ["A-1", "A-1", "A-2"])

    def test_failed_workspace_write_keeps_the_waiting_attempt_submittable(self):
        job = self.call("run", *TASK, *NATIVE)
        original = runner.tasks.save
        failed = False

        def once(folder, saved):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("cannot save receipt")
            original(folder, saved)

        with patch("ori.agents.tasks.save", side_effect=once):
            with self.assertRaisesRegex(OSError, "cannot save receipt"):
                self.audit_reply(job, [issue(TEST)])
        self.assertFalse(self.discoveries())
        with database.connect("app") as db:
            self.assertEqual(db.execute("SELECT status FROM attempts").fetchone()[0], "waiting")
        resumed = self.call("resume", job["id"])
        task = resumed["passes"]["A-1"]["task"]
        self.assertEqual(task, job["passes"]["A-1"]["task"])
        self.assertEqual(self.journal(Path(task["workspace"]), "list")["total"], 0)
        done = self.submit(job, "Assessment")
        self.assertEqual(done["status"], "waiting")
        self.assertEqual(done["passes"]["A-1"]["attempts"], 1)
        self.assertEqual(len(self.discoveries()), 1)

    def test_assignment_reads_a_frozen_view_without_project_state(self):
        self.seed(TEST)
        job = self.call("run", *TASK, *NATIVE)
        task = job["passes"]["A-1"]["task"]
        work = Path(task["workspace"])
        grant, = work.parent.glob("*.grant")
        self.assertIn(str(grant), Path(task["prompt"]).read_text())
        empty = self.home / "isolated"
        with patch.dict(os.environ, XDG_STATE_HOME=str(empty)):
            original, = self.journal(work, "show", "O-1")["items"]
            self.assertEqual(original["description"], issue(TEST)["description"])
            self.assertEqual(self.journal(work, "search", "private")["total"], 1)
            self.journal(work, "add", SECOND, "--title", "New", text="New evidence")
            self.journal(work, "search", "private", "--all", ok=False)
            self.journal(work, "assess", "O-1", "rejected", "--reason", "mine", ok=False)
            self.assertFalse(empty.exists())
        self.assertEqual(len(self.discoveries()), 1)
        for _ in range(2):
            pending = self.call("status", job["id"], "--reports")
            self.assertEqual(pending["status"], "waiting")
            self.assertEqual(len(pending["observations"]), 1)
        self.assertFalse(self.discoveries("O-2")[0]["complete"])
        self.assertEqual(self.journal(work, "list")["total"], 1)
        self.submit(job, "Done")
        self.assertTrue(self.discoveries("O-2")[0]["complete"])
        self.assertFalse(grant.exists())
        self.journal(self.repo, "--assignment", grant, "list", ok=False)

    def test_paused_assignment_cannot_write_into_its_retry(self):
        job = self.call("run", *TASK, *NATIVE)
        work = Path(job["passes"]["A-1"]["task"]["workspace"])
        first, = work.parent.glob("*.grant")
        self.submit(job, "Partial", "--paused")
        self.assertFalse(first.exists())
        resumed = self.call("resume", job["id"])
        second, = work.parent.glob("*.grant")
        self.assertNotEqual(first, second)
        self.journal(self.repo, "--assignment", first, "add", TEST,
                     "--title", "Late", text="stale", ok=False)
        self.submit(resumed, "Done")
        self.assertFalse(second.exists())
        self.assertEqual(self.discoveries(), [])

    def test_triage_requires_the_journal_command_and_a_coordinator(self):
        for command in ("triage", "projects", "register"):
            with self.assertRaises(CheckError):
                ori_cli.parse_args(["audit", command, "status"])
        args = ori_cli.parse_args(["journal", "--assignment", "grant", "triage", "run", "--all"])
        with self.assertRaisesRegex(CheckError, "private journal"):
            cli.dispatch(self.repo, args, io.StringIO())
        self.accepted(TEST)
        repair = self.fix(*NATIVE)
        work = Path(repair["passes"]["A-1"]["task"]["workspace"])
        with self.assertRaisesRegex(ValueError, "managed workspace"):
            self.call("run", "--all", kind="triage", repo=work / "app")

    def test_standalone_triage_runs_only_from_the_journal(self):
        job = self.seed(TEST)
        with self.assertRaisesRegex(CheckError, "original"):
            self.call("status", job["id"], kind="triage")
        standalone = self.triage("--run", job["id"])
        task = standalone["passes"]["A-1"]["task"]
        self.assertEqual(task["submit"][:4], ["ori", "journal", "triage", "submit"])
        self.submit(standalone, self.decisions(standalone, "pending"))
        self.assertEqual(self.triage("--all")["targets"], 0)
        again = self.triage("--reassess", "app:O-1")
        item, = self.journal(self.assessor_workspace(again), "show")["items"]
        self.assertEqual(item, dict(issue(TEST), id="O-1", project="app"))

    def test_audit_selects_only_undecided_evidence_from_this_run(self):
        self.seed(OTHER)
        question = "  Inspect this parser.\r\nKeep the scope.\n"
        job = self.call("run", "--prompt", question, TEST, *NATIVE)
        auditor = job["passes"]["A-1"]["task"]
        record_findings(Path(auditor["workspace"]), issue(TEST), issue(SECOND))
        self.assertNotIn("triage", self.call("status", job["id"]))
        self.entry("assess", "O-2", "pending", "--reason", "request details first")
        self.git("commit", "-qm", "advance", "--allow-empty")
        active = self.submit(job, "Private recommendation")
        self.assertEqual(active["triage"]["selected"], 1)
        assessor = active["passes"]["A-2"]["task"]
        self.assertEqual(assessor["submit"][:4], ["ori", "audit", "submit", job["id"]])
        self.assertNotEqual(assessor["workspace"], auditor["workspace"])
        prompt = Path(assessor["prompt"]).read_bytes().decode()
        self.assertTrue(prompt.endswith(question))
        self.assertEqual(prompt.count(question), 1)
        self.assertIn(self.base, prompt)
        for hidden in ("live-native", "Private recommendation", "request details first"):
            self.assertNotIn(hidden, prompt)
        work = Path(assessor["workspace"])
        self.assertEqual(git(work, "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertEqual(self.journal(work, "show")["items"],
                         [dict(issue(SECOND), id="O-3", project="app")])
        self.entry("assess", "O-3", "rejected", "--reason", "independent decision")
        done = self.submit(active, self.decisions(active, "confirmed"))
        self.assertEqual(done["triage"]["skipped"], 1)
        self.assertEqual(done["counts"]["rejected"], 1)
        self.assertEqual(self.findings(), [])

    def test_empty_audit_skips_the_assessor_even_with_an_unrelated_backlog(self):
        self.seed(TEST)
        with patch.object(execution, "invoke", return_value=("Clean", {})) as invoke:
            job = self.call("run", *TASK, "--executor", "kimi", "--triage", "kimi")
            self.assertEqual(job["status"], "completed")
            self.assertNotIn("triage", job)
            self.assertEqual(self.call("resume", job["id"]), job)
            invoke.assert_called_once()

    def test_submit_can_take_the_writer_lock_while_a_child_keeps_the_reader_fd(self):
        job = self.call("run", *TASK, *NATIVE, *DEFER)
        flock = fcntl.flock

        def inherit(stream, mode):
            flock(stream, mode)
            if mode & fcntl.LOCK_SH:
                # Model a concurrent fork between the receipt check and the write.
                self.addCleanup(os.close, os.dup(stream.fileno()))

        with patch.object(fcntl, "flock", side_effect=inherit):
            self.assertEqual(self.submit(job, "Done")["status"], "completed")

    def test_concurrent_finishes_issue_one_assessor_and_accept_identical_replays(self):
        job = self.call("run", *TASK, "--executor", "native,native")
        for slot, path in zip(job["passes"], (TEST, SECOND), strict=True):
            record_findings(Path(job["passes"][slot]["task"]["workspace"]), issue(path))
        barrier = Barrier(2, timeout=10)
        advance = runner.advance_one

        def together(*args):
            result = advance(*args)
            barrier.wait()
            return result

        with (
            patch.object(runner, "advance_one", side_effect=together),
            patch.object(execution, "native_task", wraps=execution.native_task) as launch,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = [pool.submit(self.submit, job, name, name=name) for name in job["passes"]]
            for result in results:
                result.result()
            launch.assert_called_once()
        active = self.call("status", job["id"])
        self.assertEqual(active["triage"]["selected"], 2)
        self.assertEqual(self.submit(job, "A-1"), active)
        done = self.submit(active, self.decisions(active, "confirmed", "rejected"))
        self.assertEqual(self.submit(active, "Assessment complete."), done)
        self.assertEqual(self.call("resume", job["id"]), done)
        self.assertEqual(done["passes"]["A-3"]["attempts"], 1)

    def test_assessment_rechecks_the_latest_auditor_round_before_freezing(self):
        job = self.call("run", *TASK, *NATIVE, "--time", "1h")
        waiting = self.audit_reply(job, [issue(TEST)])
        self.assertEqual(waiting["passes"]["A-1"]["round"], 2)
        stale = {"status": "pending", "triage": {"status": "pending"}, "passes": {}}
        with patch.object(runner, "advance_one", return_value=stale):
            result = self.call("resume", job["id"])
        self.assertNotIn("triage", result)
        self.assertFalse((Path(job["folder"]) / "A-2").exists())

    def test_status_stays_pending_during_selection_publication(self):
        job = self.call("run", *TASK, *NATIVE)
        create = runner.selection.create

        def paused(*args):
            self.entry("assess", "O-1", "rejected", "--reason", "manual")
            self.assertEqual(self.call("status", job["id"])["status"], "pending")
            return create(*args)

        with patch.object(runner.selection, "create", side_effect=paused):
            result = self.audit_reply(job, [issue(TEST)])
        self.assertEqual(result["status"], "waiting")

    def test_clean_audit_status_distinguishes_readers_from_a_busy_slot(self):
        job = self.call("run", *TASK, *NATIVE, "--time", "1h")
        root = Path(job["folder"])
        with patch.object(runner.investigation, "time_left", return_value=False):
            self.assertEqual(self.submit(job, "Done")["status"], "completed")
            with runner.lock(root, shared=True), runner.lock(root / "A-1", shared=True):
                self.assertEqual(self.call("status", job["id"])["status"], "completed")
                self.assertEqual(self.submit(job, "Done")["status"], "completed")
                self.assertEqual(self.call("resume", job["id"])["status"], "completed")
                with self.assertRaisesRegex(CheckError, "conflicting submission"):
                    self.submit(job, "Changed")
            with runner.lock(root / "A-1"):
                self.assertEqual(self.call("status", job["id"])["status"], "pending")
                self.assertEqual(self.call("status")["runs"][0]["status"], "pending")

    def test_clean_audit_status_rechecks_round_after_reader_lock(self):
        job = self.call("run", *TASK, *NATIVE, "--time", "1h")
        root = Path(job["folder"])
        lock = runner.lock
        with patch.object(runner.investigation, "time_left", return_value=False):
            self.submit(job, "Done")

            def advance_before_lock(folder, *, wait=False, shared=False):
                if folder == root and shared:
                    with (patch.object(runner, "lock", lock),
                          patch.object(runner.investigation, "time_left", return_value=True)):
                        self.call("resume", job["id"])
                return lock(folder, wait=wait, shared=shared)

            with patch.object(runner, "lock", side_effect=advance_before_lock):
                self.assertEqual(self.call("status", job["id"])["status"], "pending")
            self.assertTrue((root / "A-1-2/job.json").exists())

    def test_freeze_waits_for_a_timed_slot_to_publish_its_next_round(self):
        job = self.call("run", *TASK, "--executor", "native,native", "--time", "1h")
        root = Path(job["folder"])
        record_findings(root / "A-2/work", issue(SECOND))
        installing, waiting, release = Event(), Event(), Event()
        save, lock = runner.tasks.save, runner.lock

        def pause(folder, data):
            if folder == root / "A-1-2" and not installing.is_set():
                installing.set()
                self.assertTrue(release.wait(15))
            return save(folder, data)

        def time_left(_plan):
            return not installing.is_set()

        def watch(folder, *, wait=False, shared=False):
            if wait and folder == root / "A-1":
                waiting.set()
            return lock(folder, wait=wait, shared=shared)

        with (
            patch.object(runner.tasks, "save", side_effect=pause),
            patch.object(runner, "lock", side_effect=watch),
            patch.object(runner.investigation, "time_left", side_effect=time_left),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(self.submit, job, "Round one", name="A-1")
            try:
                self.assertTrue(installing.wait(10))
                second = pool.submit(self.submit, job, "Finished", name="A-2")
                self.assertTrue(waiting.wait(10))
                self.assertFalse((root / "A-3").exists())
            finally:
                release.set()
            first.result()
            self.assertNotIn("triage", second.result())
            latest = self.call("status", job["id"])
            record_findings(root / "A-1-2/work", issue(TEST))
            active = self.submit(latest, "Round two", name="A-1")
        self.assertEqual(active["triage"]["selected"], 2)

    def test_audit_recovers_selection_partial_decisions_and_a_lost_receipt(self):
        job = self.call("run", *TASK, *NATIVE)
        with patch.object(runner.selection, "create", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.audit_reply(job, [issue(TEST), issue(SECOND)])
        with patch.object(execution, "native_task", side_effect=AssertionError):
            self.assertEqual(self.call("status", job["id"])["status"], "pending")
            self.assertEqual(self.call("status")["runs"][0]["status"], "pending")
        active = self.call("resume", job["id"])
        self.assertEqual(active["passes"]["A-1"]["attempts"], 1)
        work = self.assessor_workspace(active)
        self.journal(work, "assess", "O-1", "pending", "--reason", "missing trace")
        paused = self.submit(active, "Partial", "--paused")
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["triage"]["remaining"], 1)
        self.assertEqual(self.submit(job, "Assessment"), paused)
        resumed = self.call("resume", job["id"])
        self.assertEqual(self.journal(work, "list", "--remaining")["items"][0]["id"], "O-2")
        answer = self.decisions(resumed, "confirmed")
        with patch.object(records, "record", side_effect=OSError("lost receipt")):
            with self.assertRaisesRegex(OSError, "lost receipt"):
                self.submit(resumed, answer)
        self.assertEqual(self.call("status", job["id"])["status"], "pending")
        summary = runner.triage.summary

        def import_before_read(*args):
            with patch.object(runner.triage, "summary", summary):
                self.call("resume", job["id"])
            return summary(*args)

        with patch.object(runner.triage, "summary", side_effect=import_before_read):
            first = self.call("status", job["id"], "--reports")
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["counts"], first["triage"]["counts"])
        with patch.object(execution, "native_task", side_effect=AssertionError):
            done = self.call("resume", job["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["triage"]["remaining"], 0)
        self.assertEqual(done["triage"]["counts"], done["counts"])
        self.assertEqual(done["passes"]["A-2"]["attempts"], 2)
        self.assertEqual(self.triage("--run", job["id"])["targets"], 0)
        report = self.call("status", job["id"], "--reports")
        self.assertEqual(report["triage"]["decisions"]["O-1"]["reason"], "missing trace")
        self.assertEqual(len(self.discoveries("O-1")[0]["assessments"]), 1)
