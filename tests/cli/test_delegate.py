"""Offline standalone delegation and native handoff checks."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, closing
from pathlib import Path
from unittest.mock import patch

from ori.cli import parse_args
from ori.common.git import CheckError, git
from ori.delegate import jobs as delegate
from ori.project import sources


class Delegate(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=tmp, XDG_CONFIG_HOME=tmp,
                                     KIMI_CODE_HOME=tmp))
        os.environ.pop("CODEX_THREAD_ID", None)
        os.environ.pop("ORI_CALLER_MODEL", None)
        os.environ.pop("ORI_CALLER_EFFORT", None)
        self.root = Path(tmp)
        self.config = self.root / "ori-harness/execution.toml"
        self.config.parent.mkdir()
        self.config.write_text('delegate = "kimi"\n')
        self.catalog("k3.1-pro")

    def catalog(self, *models):
        (self.root / "config.toml").write_text(
            "".join(
                f'[models."kimi-code/{model}"]\nprovider="managed:kimi-code"\n'
                f'model="{model}"\ndefault_effort="high"\nsupport_efforts=["low","high","max"]\n'
                for model in models
            )
        )

    def call(self, *args, text="the task"):
        return delegate.dispatch(parse_args(["delegate", *args]), io.StringIO(text))

    def cli(self, *args, text=""):
        command = Path(__file__).resolve().parents[2] / "bin/ori"
        result = subprocess.run(
            [command, "delegate", *args], input=text.encode(), capture_output=True,
            cwd=self.root, check=True
        )
        return result.stdout

    def assert_dispatch(self, task, model, effort):
        self.assertEqual(
            task["dispatch"],
            dict(task_name="delegate_" + task["attempt"], fork_turns="none",
                 model=model, reasoning_effort=effort),
        )

    def test_chat_transfers_original_task_to_configured_kimi_once(self):
        body = "  \r\n  Сравни 'x' и \"$HOME\".  \r\n\r\n    $(exit 1) \\n \t\n🙂\n"
        self.catalog("k3.9", "k3.10-pro", "k4-highspeed")
        for marker in ("$ori-delegate ", "[$ori-delegate](/some/path) kimi\r\n"):
            parts = [dict(type="text", text=marker + body)]
            if marker.startswith("["):
                parts.append(dict(type="skill", name="ori-delegate", path="/some/path"))
            message = json.dumps(parts)
            with patch.object(delegate.execution, "invoke", return_value=("Ответ", {})) as adapter:
                job = self.call("run", "--chat", "--no-repo", text=message)
                self.assertEqual(adapter.call_count, 1)
                root, prompt, _, settings = adapter.call_args.args
                self.assertEqual(settings["executor"], "kimi")
                self.assertEqual(settings["model"], "kimi-code/k3.10-pro")
                self.assertEqual(settings["effort"], "high")
                self.assertTrue(settings["read_only"])
                self.assertEqual((root.parent / "request.txt").read_bytes(), body.encode())
                self.assertEqual(prompt.partition("User request:\n")[2], body)
                self.assertEqual(self.call("resume", job["id"]), job)
                self.assertEqual(self.call("status", job["id"]), job)
                adapter.assert_called_once()

    def test_chat_rejects_ambiguous_input_and_executor_mismatch(self):
        wrong_messages = [
            [],
            dict(type="userMessage", content=[]),
            [dict(type="image", text="$ori-delegate request")],
            [dict(type="text", text="$ori-delegate excerpt", truncated=True)],
            [dict(type="text", text="$ori-delegate task"), dict(type="text", text="other")],
        ]
        for text in (
            "previous $ori-delegate task",
            "$ori-delegate",
            "$ori-delegate kimi",
            "$ori-delegate status --all",
            "$ori-delegate resume 123",
            "$ori-delegate native task",
            "$ori-delegate task\x00",
        ):
            wrong_messages.append([dict(type="text", text=text)])
        with patch.object(delegate.execution, "invoke") as adapter:
            for parts in wrong_messages:
                with self.subTest(parts=parts), self.assertRaises(CheckError):
                    self.call("run", "--chat", "--no-repo", text=json.dumps(parts))
            adapter.assert_not_called()
        self.assertFalse((self.root / "ori-delegate").exists())

    def test_chat_compact_native_handoff_and_non_ascii_receipt(self):
        body = "Воспроизведи ровно этот текст.\r\n  a\tb\n"
        content = json.dumps([dict(type="text", text="$ori-delegate native " + body)])
        waiting = json.loads(
            self.cli(
                "run", "--chat", "--executor", "native", "--model", "live", "--no-repo",
                text=content,
            )
        )
        task = waiting["task"]
        self.assertEqual(waiting["status"], "waiting")
        self.assert_dispatch(task, "live", "xhigh")
        self.assertEqual(task["submit"][:5],
                         ["ori", "delegate", "submit", waiting["id"], "--compact"])
        self.assertEqual(json.loads(self.cli("status", waiting["id"]))["task"], task)
        self.assertTrue(Path(task["prompt"]).read_bytes().endswith(body.encode()))
        answer = "    Готово ✓  \r\n\r\n"
        receipt = self.cli(
            *task["submit"][2:], "--agent", "a", "--tokens", '{"output":3}', text=answer
        )
        self.assertIn("Готово ✓".encode(), receipt)
        self.assertEqual(
            json.loads(receipt),
            dict(id=waiting["id"], status="completed", model="live", effort="xhigh", answer=answer),
        )
        self.assertEqual(self.cli("resume", waiting["id"], "--compact"), receipt)
        self.assertEqual(self.cli("status", waiting["id"], "--compact"), receipt)
        detail = json.loads(self.cli("status", waiting["id"]))
        self.assertFalse(detail["truncated"])
        self.assertEqual(detail["tokens"], {"output": 3})

    def test_native_chat_does_not_load_the_external_executor(self):
        self.config.unlink()
        with patch.dict(sys.modules, {"ori.agents.kimi.cli": None}):
            for prefix in ("", "native "):
                body = "kimi-code is part of the task.  \n"
                job = self.call(
                    "run", "--chat", "--no-repo", "--model", "caller",
                    text="$ori-delegate " + prefix + body,
                )
                task = job["task"]
                self.assert_dispatch(task, "caller", "xhigh")
                prompt = Path(task["prompt"]).read_bytes()
                self.assertEqual(prompt.partition(b"User request:\n")[2], body.encode())

    def test_chat_relays_only_the_complete_kimi_final_answer(self):
        model = "kimi-code/k3.1-pro"
        wire = self.root / "sessions/example/session_test/agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        wire.write_text(
            json.dumps(dict(type="profile.bind", modelAlias=model, thinkingEffort="high"))
            + "\n"
            + json.dumps(dict(type="usage.record", model=model, usage=dict(output=7)))
            + "\n"
        )
        lead = "    Пример  \r\n\r\n"
        body = "~~~python\n    print('✓')\n~~~\n\n" * 800 + "Последняя строка.  \n"
        parts = [
            dict(type="text", text=lead),
            dict(type="think", text="private reasoning"),
            dict(type="text", text=body),
        ]
        events = [
            dict(role="assistant", content="intermediate progress"),
            dict(role="tool", content="private tool log"),
            dict(role="assistant", content=parts),
            dict(type="session.resume_hint", session_id="session_test"),
        ]
        (self.root / "stream").write_text("".join(json.dumps(e) + "\n" for e in events))
        wrapper = self.root / "bwrap"
        wrapper.write_text('#!/bin/sh\ncat "$KIMI_CODE_HOME/stream"\n')
        wrapper.chmod(0o700)
        content = json.dumps([dict(type="text", text="$ori-delegate Explain the example")])
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            receipt = json.loads(self.cli("run", "--chat", "--no-repo", text=content))
        self.assertEqual(receipt["model"], model)
        self.assertEqual(receipt["effort"], "high")
        self.assertEqual(receipt["answer"], lead + body)
        self.assertEqual(Path(receipt["result"]).read_bytes(), (lead + body).encode())
        self.assertNotIn("private", json.dumps(receipt))
        for action in ("resume", "status"):
            self.assertEqual(json.loads(self.cli(action, receipt["id"], "--compact")), receipt)
        detail = json.loads(self.cli("status", receipt["id"]))
        self.assertEqual(detail["answer"], lead + body)
        self.assertEqual(detail["attempts"], 1)

    def test_compact_cli_preserves_raw_stdin_and_entire_answer(self):
        adapter = self.root / "stand-in"
        answer = "  Краткий итог.\r\n\r\n" + "подробности " * 300 + "конец  \n"
        adapter.write_text(
            "#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\n"
            "Path('prompt-copy').write_bytes(sys.stdin.buffer.read())\n"
            f"print(json.dumps(dict(model='m',effort='low',answer={answer!r})))\n"
        )
        adapter.chmod(0o700)
        raw = "  test\r\nunmodified stdin\n\n"
        receipt = json.loads(
            self.cli(
                "run",
                "--compact",
                "--mode",
                "edit",
                "--executor",
                str(adapter),
                "--model",
                "m",
                "--effort",
                "low",
                "--no-repo",
                text=raw,
            )
        )
        self.assertNotIn("truncated", receipt)
        self.assertEqual(receipt["answer"], answer)
        self.assertTrue(Path(receipt["patch"]).is_file())
        self.assertEqual(Path(receipt["result"]).read_bytes(), answer.encode())
        info = self.call("status", receipt["id"])
        self.assertTrue(
            (Path(info["workspace"]) / "prompt-copy").read_bytes().endswith(raw.encode())
        )
        self.assertFalse(info["truncated"])
        self.assertEqual(info["answer"], answer)

    def test_previews_restore_the_entire_answer_at_the_size_boundary(self):
        for size in (1999, 2000, 2001):
            job = self.call("run", "--executor", "native", "--model", "live", "--no-repo")
            done = self.submit(job, text="я" * size)
            self.assertFalse(done["truncated"])
            self.assertEqual(done["answer"], "я" * size)
            saved = Path(job["workspace"]).parent / "job.json"
            old = json.loads(saved.read_text())
            self.assertEqual(len(old["answer"]), min(size, 2000))
            self.assertEqual(old["truncated"], size > 2000)
            compact = json.loads(self.cli("status", job["id"], "--compact"))
            self.assertEqual(compact["answer"], "я" * size)
            self.assertEqual(self.call("resume", job["id"])["answer"], compact["answer"])

    def test_missing_full_result_never_returns_a_prefix_as_complete(self):
        job = self.call("run", "--executor", "native", "--model", "live", "--no-repo")
        result = self.submit(job, text="x" * 2500)
        path = Path(result["result"])
        for damaged in ("x" * 2000, "x" * 2499, "x" * 2499 + "y", "x" * 2501):
            path.write_text(damaged)
            with self.assertRaisesRegex(CheckError, "incomplete"):
                self.call("status", job["id"])
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.call("resume", job["id"])
        overview = self.call("status", "--all")
        self.assertEqual(overview[0]["status"], "completed")
        self.assertNotIn("answer", overview[0])

    def test_standalone_install_and_native_round_trip(self):
        harness = Path(__file__).resolve().parents[2]
        home, codex = self.root, self.root / "codex"
        env = dict(os.environ, HOME=str(home), CODEX_HOME=str(codex))
        setup = [sys.executable, "-B", harness / "install.py", "setup-delegate"]
        cli = home / ".local/bin/ori"
        skill = home / ".agents/skills/ori-delegate"
        skill.mkdir(parents=True)
        failed = subprocess.run(setup, cwd=home, env=env, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("existing personal configuration", failed.stderr)
        self.assertFalse(cli.exists())
        skill.rmdir()
        for _ in range(2):
            subprocess.run(setup, cwd=home, env=env, capture_output=True, check=True)
        self.assertFalse((codex / "skills").exists())
        self.assertEqual(list(skill.parent.iterdir()), [skill])
        self.assertEqual(list(cli.parent.iterdir()), [cli])
        self.assertFalse((codex / "agents").exists())
        self.assertEqual(skill.resolve(), harness / "skills/ori-delegate")

        def execute(*args, text="", cwd=home):
            result = subprocess.run(
                [cli, "delegate", *args],
                cwd=cwd,
                env=env,
                input=text,
                capture_output=True,
                check=True,
                text=True,
            )
            return json.loads(result.stdout)

        job = execute("run", "--executor", "native", "--model", "live", "--no-repo", text="example")
        task = job["task"]
        self.assertEqual(execute("status")[0]["id"], job["id"])
        done = execute(*task["submit"][2:], "--agent", "fixture", text="example result")
        self.assertEqual(done["answer"], "example result")
        self.assertEqual(execute("status"), [])

        repo = home / "library"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "stable")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.com")
        (repo / "file").write_text("committed")
        git(repo, "add", "file")
        git(repo, "commit", "-qm", "base")
        (repo / "file").write_text("in progress")
        job = execute("run", "--executor", "native", "--model", "live", text="read", cwd=repo)
        self.assertEqual(job["base"], git(repo, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual((Path(job["task"]["workspace"]) / "file").read_text(), "committed")
        sources.register("library", repo, "stable")
        for selector in (("--repo", "library"), ("--project", "library")):
            selected = execute("run", "--executor", "native", "--model", "live", *selector,
                               text="read")
            self.assertEqual(selected["base"], job["base"])
        self.assertFalse((home / "ori-harness/audit").exists())
        binding = git(repo, "config", "--local", "--get", "harness.project", check=False)
        self.assertEqual(binding.returncode, 1)

    def test_native_requires_live_selection_and_uses_xhigh(self):
        args = ("run", "--executor", "native", "--no-repo")
        with self.assertRaisesRegex(CheckError, "ORI_CALLER_MODEL"):
            self.call(*args)
        self.assertFalse((self.root / "ori-delegate").exists())
        job = self.call(*args, "--model", "selected-native")
        self.assertEqual(job["settings"]["profile"], "native")
        self.assertEqual(job["settings"]["executor"], "native")
        self.assert_dispatch(job["task"], "selected-native", "xhigh")

    def codex_state(self):
        path = self.root / "state_5.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, model, reasoning_effort)")
            db.execute("INSERT INTO threads VALUES ('active','chat-cli','medium')")
            db.execute("INSERT INTO threads VALUES ('other','wrong','low')")
        path.chmod(0o400)
        return path

    def test_cli_invocation_reads_only_current_thread_metadata_and_pins_it(self):
        self.config.unlink()
        database = self.codex_state()
        body = "  Read '$HOME' exactly.\r\n\tSecond line.  \n"
        with patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_THREAD_ID="active"):
            os.environ.pop("CODEX_SQLITE_HOME", None)
            receipt = json.loads(self.cli("run", "--chat", "--no-repo",
                                          text="$ori-delegate native\r\n" + body))
            task = receipt["task"]
            self.assert_dispatch(task, "chat-cli", "medium")
            self.assertTrue(Path(task["prompt"]).read_bytes().endswith(body.encode()))
            job = self.call("status", receipt["id"])
            self.submit(job, "--paused")
            database.unlink()
            resumed = self.call("resume", job["id"])
            self.assertEqual(resumed["settings"], job["settings"])
            self.assertEqual(self.submit(resumed)["status"], "completed")

    def test_thread_lookup_preserves_plain_input_and_explicit_effort(self):
        self.config.unlink()
        self.codex_state()
        body = "$ori-delegate kimi\r\n  This is source text.\n"
        with patch.dict(os.environ, CODEX_THREAD_ID="active", CODEX_HOME=str(self.root / "other"),
                        CODEX_SQLITE_HOME=str(self.root)):
            job = self.call("run", "--no-repo", "--effort", "high", text=body)
        task = job["task"]
        self.assert_dispatch(task, "chat-cli", "high")
        prompt = Path(task["prompt"]).read_bytes()
        self.assertEqual(prompt.partition(b"User request:\n")[2], body.encode())

    def test_wrong_thread_and_ambiguous_cli_invocation_cannot_start_a_job(self):
        self.config.unlink()
        self.codex_state()
        with patch.dict(os.environ, CODEX_SQLITE_HOME=str(self.root), CODEX_THREAD_ID="missing"):
            with self.assertRaisesRegex(CheckError, "ORI_CALLER_MODEL"):
                self.call("run", "--chat", "--no-repo", text="$ori-delegate Exact task")
            for text in ("$ori-delegate resume id", "$ori-delegate kimi Exact task"):
                with self.assertRaisesRegex(CheckError, "resume|executor"):
                    self.call("run", "--chat", "--no-repo", text=text)
            self.assertFalse((self.root / "ori-delegate").exists())
            explicit = self.call("run", "--no-repo", "--model", "chosen")
            self.assertEqual(explicit["task"]["dispatch"]["model"], "chosen")

    def test_cli_fails_closed_on_missing_state_and_incompatible_schema(self):
        self.config.unlink()
        with patch.dict(os.environ, CODEX_SQLITE_HOME=str(self.root), CODEX_THREAD_ID="active"):
            with self.assertRaisesRegex(CheckError, "ORI_CALLER_MODEL"):
                self.call("run", "--no-repo")
            self.assertEqual(list(self.root.glob("state_*.sqlite")), [])
            self.codex_state()
            incompatible = self.root / "state_10.sqlite"
            with closing(sqlite3.connect(incompatible)) as db:
                db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY)")
            with self.assertRaisesRegex(CheckError, "ORI_CALLER_MODEL"):
                self.call("run", "--no-repo")
            self.assertFalse((self.root / "ori-delegate").exists())

    def test_clean_install_pins_the_caller_across_configuration_changes(self):
        self.config.unlink()
        (self.root / "config.toml").unlink()
        with patch.dict(os.environ, ORI_CALLER_MODEL="chat-a", ORI_CALLER_EFFORT="medium"):
            message = json.dumps([dict(type="text", text="$ori-delegate Read the guide")])
            job = self.call("run", "--chat", "--no-repo", text=message)
        task = job["task"]
        self.assertEqual(job["settings"]["executor"], "native")
        self.assert_dispatch(task, "chat-a", "medium")
        self.config.write_text('delegate = "kimi"\n')
        self.submit(job, "--paused")
        with patch.dict(os.environ, ORI_CALLER_MODEL="chat-b", ORI_CALLER_EFFORT="low"):
            resumed = self.call("resume", job["id"])
        self.assertEqual(resumed["settings"], job["settings"])
        self.assertEqual(self.submit(resumed)["status"], "completed")

    def test_explicit_settings_override_user_preferences_and_caller(self):
        self.config.write_text(
            'delegate = "kimi"\n[native]\nmodel = "preferred"\neffort = "high"\n'
        )
        with patch.dict(os.environ, ORI_CALLER_MODEL="caller", ORI_CALLER_EFFORT="low"):
            args = ("run", "--executor", "native", "--no-repo")
            task = self.call(*args)["task"]
            self.assert_dispatch(task, "preferred", "high")
            task = self.call(*args, "--model", "explicit", "--effort", "medium")["task"]
            self.assert_dispatch(task, "explicit", "medium")

    def test_bad_preferences_block_new_work_only(self):
        job = self.call("run", "--executor", "native", "--model", "chat", "--no-repo")
        for value in ('delegation = "kimi"', 'delegate = "other"', '[kimi]\nmodel = 1',
                      '[native]\neffort = ""', '[native]\nextra = true'):
            self.config.write_text(value)
            with self.subTest(value=value), self.assertRaisesRegex(CheckError, "execution.toml"):
                self.call("run", "--no-repo")
        self.assertEqual(self.call("status", job["id"]), job)
        self.assertEqual(self.submit(job)["status"], "completed")

    def test_kimi_resolves_numeric_releases_once_without_special_variants(self):
        self.catalog("k3.9-pro", "k3.10", "k3.10-pro", "k4-pro-highspeed", "k5-256k")
        with patch.object(delegate.execution, "invoke", side_effect=CheckError("quota")):
            with self.assertRaisesRegex(CheckError, "quota"):
                self.call("run", "--no-repo")
        (job,) = self.call("status")
        self.assertEqual((job["model"], job["effort"]), ("kimi-code/k3.10-pro", "high"))
        self.catalog("k4", "k3.10-pro")
        with patch.object(delegate.execution, "invoke", return_value=("ok", {})):
            old = self.call("resume", job["id"])
            self.assertEqual(old["settings"]["model"], job["model"])
            new = self.call("run", "--no-repo")
            self.assertEqual(new["settings"]["model"], "kimi-code/k4")
        self.catalog("kimi-for-coding", "k4-highspeed")
        with self.assertRaisesRegex(CheckError, "specify --model"):
            self.call("run", "--no-repo")
        explicit = parse_args(["delegate", "run", "--model", "kimi-code/k4-highspeed"])
        delegate.execution.configure(explicit, "delegate")
        self.assertEqual(delegate.execution.settings(explicit)["model"], explicit.model)

    def test_latest_kimi_cannot_silently_change_effort_or_fall_back(self):
        self.catalog("k3", "k4")
        config = self.root / "config.toml"
        config.write_text(config.read_text() + '[thinking]\neffort="max"\n')
        args = parse_args(["delegate", "run"])
        delegate.execution.configure(args, "delegate")
        settings = delegate.execution.settings(args)
        self.assertEqual(settings["model"], "kimi-code/k4")
        with patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(CheckError, "effort high"):
                delegate.execution.invoke(
                    self.root / "work", "task", self.root / "executor", settings
                )
            run.assert_not_called()

    def test_kimi_requires_usage_from_the_selected_model_in_the_reported_session(self):
        args = parse_args(["delegate", "run"])
        delegate.execution.configure(args, "delegate")
        settings = delegate.execution.settings(args)
        model = settings["model"]
        wire = self.root / "sessions/example/session_test/agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        binding = dict(type="profile.bind", modelAlias=model, thinkingEffort="high")
        usage = dict(type="usage.record", model="other", usage=dict(output=7))
        wire.write_text(json.dumps(binding) + "\n" + json.dumps(usage) + "\n")

        def run(command, *, input, stdout, **kwargs):
            self.assertEqual(input, "")
            skills = Path(command[command.index("--skills-dir") + 1])
            self.assertEqual(list(skills.iterdir()), [])
            print(json.dumps(dict(role="assistant", content="answer")), file=stdout)
            print(json.dumps(dict(type="session.resume_hint", session_id="session_test")),
                  file=stdout)
            return subprocess.CompletedProcess(command, 0)

        with patch.object(subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(CheckError, "unexpected billed model"):
                delegate.execution.invoke(self.root, "task", self.root / "attempt", settings)

    def test_relative_cli_with_large_input_and_private_output(self):
        adapter = self.root / "adapter"
        adapter.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "assert sys.argv[1:] == ['--model', 'test', '--effort', 'low']\n"
            "assert sys.stdin.read().endswith('x' * 70000)\n"
            "print(json.dumps(dict(model='test', effort='low', answer='ok', "
            "tokens={'output': 2}, transcript='private details')))\n"
        )
        adapter.chmod(0o700)
        with chdir(self.root):
            job = self.call(
                "run",
                "--executor",
                "./adapter",
                "--model",
                "test",
                "--effort",
                "low",
                "--no-repo",
                text="x" * 70000,
            )
        self.assertEqual(job["settings"]["executor"], str(adapter))
        self.assertEqual(job["answer"], "ok")
        self.assertEqual(job["usage"]["tokens"], {"output": 2})
        self.assertGreater(job["execution_seconds"], 0)
        self.assertAlmostEqual(
            job["execution_seconds"] + job["coordination_seconds"],
            job["elapsed_seconds"],
            delta=0.002,
        )
        self.assertNotIn("private details", json.dumps(job))

    def test_kimi_editable_primary_protects_git_submodules_and_context(self):
        work = self.root / "work"

        def capture(command, **kwargs):
            for path in ("ori-harness/.git", "ori-harness/vendor", "app"):
                self.assertEqual(command[command.index(str(work / path)) - 1], "--ro-bind")
            self.assertNotIn(str(work / "ori-harness"), command)
            self.assertEqual(command[command.index(str(work)) - 1], "--bind")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with (
            patch.object(subprocess, "run", side_effect=capture),
            self.assertRaisesRegex(CheckError, "timed out"),
        ):
            delegate.execution.invoke(
                work,
                "repair",
                self.root / "executor",
                dict(
                    executor="kimi",
                    model="kimi-code/k3.1-pro",
                    effort="high",
                    timeout=1,
                    read_only=False,
                    edit_root="ori-harness",
                    repositories={"ori-harness": "a", "ori-harness/vendor": "b", "app": "c"},
                ),
            )

    def test_series_editor_can_commit_and_use_skills_without_writing_context(self):
        work = self.root / "work"
        with (
            patch.object(
                subprocess, "run", side_effect=subprocess.TimeoutExpired("kimi", 1)
            ) as run,
            self.assertRaisesRegex(CheckError, "timed out"),
        ):
            delegate.execution.invoke(
                work,
                "repair",
                self.root / "executor",
                dict(
                    executor="kimi",
                    model="kimi-code/k3.1-pro",
                    effort="high",
                    timeout=1,
                    read_only=False,
                    git_series=True,
                    observations=True,
                    edit_root="ori-harness",
                    repositories={"ori-harness": "a", "ori-harness/vendor": "b", "app": "c"},
                ),
            )
        command = run.call_args.args[0]
        self.assertNotIn(str(work / "ori-harness/.git"), command)
        for directory in (work, work.parent / "observations"):
            self.assertEqual(command[command.index(str(directory)) - 1], "--bind")
        for path in ("ori-harness/vendor", "app"):
            self.assertEqual(command[command.index(str(work / path)) - 1], "--ro-bind")
        skills = Path(command[command.index("--skills-dir") + 1])
        self.assertTrue((skills / "ori-series/SKILL.md").is_file())

    def test_kimi_timeout_keeps_prompt_private(self):
        def timeout(command, **kwargs):
            self.assertIn("private task", command)
            self.assertEqual(command[command.index(str(self.root / "work")) - 1], "--ro-bind")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with (
            patch.object(subprocess, "run", side_effect=timeout),
            self.assertRaisesRegex(CheckError, "timed out") as error,
        ):
            delegate.execution.invoke(
                self.root / "work",
                "private task",
                self.root / "executor",
                dict(executor="kimi", model="kimi-code/k3.1-pro", effort="high",
                     timeout=1, read_only=True),
            )
        self.assertNotIn("private task", str(error.exception))

    def test_kimi_deadline_and_checkpoint_mount_in_a_multi_repository_workspace(self):
        root = self.root / "work"
        settings = dict(
            executor="kimi",
            model="kimi-code/k3.1-pro",
            effort="high",
            timeout=None,
            deadline=1234,
            read_only=True,
            observations=True,
        )
        with (
            patch("time.time", return_value=1200),
            patch.object(
                subprocess, "run", side_effect=subprocess.TimeoutExpired("kimi", 94)
            ) as invoke,
            self.assertRaisesRegex(CheckError, "timed out"),
        ):
            delegate.execution.invoke(root, "x" * 65000, self.root / "executor", settings)
        self.assertEqual(invoke.call_args.kwargs["timeout"], 94)
        command = invoke.call_args.args[0]
        self.assertNotIn(str(root / ".git"), command)
        self.assertIn("/tmp/ori-task.txt", command)
        path = str(root.parent / "observations")
        self.assertEqual(command[command.index(path) - 1], "--bind")

    def test_native(self):
        job = self.call(
            "run", "--executor", "native", "--model", "live", "--no-repo", "--effort", "high"
        )
        task = job["task"]
        self.assertIn("the task", Path(task["prompt"]).read_text())
        self.assertEqual(self.call("resume", job["id"]), job)
        with self.assertRaisesRegex(CheckError, "model or effort"):
            self.submit(job, "--effort", "low")
        done = self.submit(job)
        self.assertTrue(done["usage_incomplete"])
        self.assertEqual(self.call("status", job["id"])["answer"], "response")
        with self.assertRaisesRegex(CheckError, "stale"):
            self.submit(job)

    def submit(self, job, *args, text="response"):
        return self.call(*job["task"]["submit"][2:], "--agent", "agent", *args, text=text)

    def test_native_submit_requires_the_current_recorded_attempt(self):
        job = self.call("run", "--executor", "native", "--model", "chosen", "--no-repo")
        receipt = Path(job["workspace"]).parent / "job.json"
        saved = json.loads(receipt.read_bytes())
        for history in ([], [dict(id="another")]):
            with self.subTest(history=history):
                receipt.write_text(json.dumps(dict(saved, history=history)))
                before = receipt.read_bytes()
                with self.assertRaisesRegex(CheckError, "stale"):
                    self.submit(job)
                self.assertEqual(receipt.read_bytes(), before)

    def test_native_resume_pins_settings_and_totals_multiple_attempts(self):
        self.assertEqual(self.call("status"), [])
        job = self.call(
            "run",
            "--executor",
            "native",
            "--model",
            "chosen",
            "--mode",
            "edit",
            "--no-repo",
            text="private question",
        )
        path = Path(job["workspace"]) / "work.txt"
        path.write_text("first edit")
        for invalid in ("[]", "{}", '{"input":false}', '{"input":-1}', '{"input":"3"}'):
            with self.assertRaisesRegex(CheckError, "counter"):
                self.submit(job, "--tokens", invalid)
        self.assertEqual(self.call("status", job["id"]), job)
        partial = self.submit(
            job,
            "--paused",
            "--tokens",
            '{"input":7,"output":2}',
            text="private partial",
        )
        self.assertEqual(partial["status"], "paused")
        self.assertNotIn("patch", partial)
        self.assertEqual(partial["changes"], ["work.txt"])
        self.assertNotIn("task", partial)
        overview = self.call("status")
        self.assertEqual([item["id"] for item in overview], [job["id"]])
        self.assertNotIn("private", json.dumps(overview))
        resumed = self.call("resume", job["id"])
        self.assertEqual(resumed["settings"], job["settings"])
        self.assertEqual(resumed["workspace"], job["workspace"])
        self.assertEqual(path.read_text(), "first edit")
        self.assertIn("private partial", Path(resumed["task"]["prompt"]).read_text())
        self.assertNotEqual(job["task"]["attempt"], resumed["task"]["attempt"])
        self.assert_dispatch(resumed["task"], "chosen", "xhigh")
        self.assertNotEqual(job["task"]["submit"], resumed["task"]["submit"])
        with self.assertRaisesRegex(CheckError, "stale"):
            self.submit(job)
        path.write_text("both edits")
        done = self.submit(resumed, "--tokens", '{"output":3}', text="x" * 2500)
        self.assertEqual(done["attempts"], 2)
        self.assertEqual(done["tokens"], {"input": 7, "output": 5})
        self.assertFalse(done["usage_incomplete"])
        self.assertGreaterEqual(done["elapsed_seconds"], 0)
        self.assertEqual(done["answer"], "x" * 2500)
        self.assertEqual(Path(done["result"]).read_text(), "x" * 2500)
        self.assertEqual(Path(partial["result"]).read_text(), "private partial")
        self.assertEqual(self.call("status"), [])
        self.assertEqual(self.call("status", "--all")[0]["tokens"], done["tokens"])
        self.assertEqual(self.call("resume", done["id"]), done)
        git(self.root, "apply", done["patch"])
        self.assertEqual((self.root / "work.txt").read_text(), "both edits")

    def test_native_edit_in_read_only_job_cannot_be_submitted_or_retried(self):
        job = self.call("run", "--executor", "native", "--model", "live", "--no-repo")
        (Path(job["workspace"]) / "unexpected").touch()
        with self.assertRaisesRegex(CheckError, "read-only task"):
            self.submit(job, "--tokens", '{"output":2}')
        paused = self.call("status", job["id"])
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["tokens"], {"output": 2})
        self.assertNotIn("patch", paused)
        history = json.loads((Path(job["workspace"]).parent / "job.json").read_bytes())["history"]
        self.assertEqual(Path(history[0]["response"]).read_text(), "response")
        with self.assertRaisesRegex(CheckError, "read-only checkout"):
            self.call("resume", job["id"])

    def test_cli_retry_is_serialized(self):
        def reenter(*args):
            (job,) = self.call("status")
            self.assertEqual(job["status"], "running")
            self.assertEqual(job["controller"], "active")
            with self.assertRaisesRegex(CheckError, "already running"):
                self.call("resume", job["id"])
            return "OK", {}

        with patch.object(delegate.execution, "invoke", side_effect=reenter):
            job = self.call("run", "--no-repo")
        receipt = Path(job["workspace"]).parent / "job.json"
        data = json.loads(receipt.read_text())
        data["status"] = "running"
        receipt.write_text(json.dumps(data))
        self.assertEqual(self.call("status", job["id"])["controller"], "missing")
        self.assertEqual(self.call("status")[0]["controller"], "missing")

    def test_retry_does_not_advertise_a_discarded_patch(self):
        def edit(root, prompt, folder, settings):
            (root / "new").write_text("discarded")
            return "first", {}

        real_finish = delegate.finish

        def interrupt(folder, job, status, usage, **kwargs):
            result = real_finish(folder, job, status, usage, **kwargs)
            if status == "completed":
                raise CheckError("interrupted after collection")
            return result

        with (
            patch.object(delegate.execution, "invoke", side_effect=edit),
            patch.object(delegate, "finish", side_effect=interrupt),
            self.assertRaisesRegex(CheckError, "after collection"),
        ):
            self.call("run", "--mode", "edit", "--no-repo")
        paused = self.call("status")[0]
        folder = Path(self.root / "ori-delegate" / paused["id"])
        self.assertNotIn("patch", self.call("status", paused["id"]))
        self.assertIn("patch", json.loads((folder / "job.json").read_text()))

        def revert(root, prompt, folder, settings):
            (root / "new").unlink()
            return "done", {}

        with patch.object(delegate.execution, "invoke", side_effect=revert):
            done = self.call("resume", paused["id"])
        self.assertEqual(done["changes"], [])
        self.assertNotIn("patch", done)
        self.assertNotIn("patch", delegate.compact(done))

    def test_cli_retry_and_patch(self):
        def edit(root, prompt, folder, settings):
            (root / "new").write_text("contents")
            raise CheckError("out of quota")

        with patch.object(delegate.execution, "invoke", side_effect=edit):
            with self.assertRaisesRegex(CheckError, "quota"):
                self.call("run", "--mode", "edit", "--no-repo")
        job = next((self.root / "ori-delegate").iterdir()).name
        self.assertEqual(self.call("status", job)["status"], "paused")
        with patch.object(
            delegate.execution, "invoke", return_value=("done", {"tokens": {"output": 9}})
        ):
            done = self.call("resume", job)
        self.assertEqual(done["changes"], ["new"])
        self.assertEqual(done["tokens"], {"output": 9})
        self.assertEqual(done["attempts"], 2)
        self.assertTrue(done["usage_incomplete"])
        git(self.root, "apply", done["patch"])
        self.assertEqual((self.root / "new").read_text(), "contents")

    def test_subdirectory_exports_pinned_root_and_patches_only_final_edits(self):
        repo = self.root / "source"
        nested = repo / "test" / "component"
        nested.mkdir(parents=True)
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@localhost")
        (repo / "AGENTS.md").write_text("rules")
        (nested / "old").write_text("original")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        base = git(repo, "rev-parse", "HEAD").stdout.strip()
        (nested / "old").write_text("later")
        git(repo, "commit", "-am", "second")
        (nested / "old").write_text("WIP")
        git(repo, "add", ".")
        (repo / "untracked").touch()
        before = git(repo, "status", "--porcelain").stdout

        def edit(root, *args):
            self.assertEqual((root / "AGENTS.md").read_text(), "rules")
            self.assertFalse((root / "untracked").exists())
            self.assertEqual((root / "test/component/old").read_text(), "original")
            (root / "AGENTS.md").write_text("staged only")
            git(root, "add", "AGENTS.md")
            (root / "AGENTS.md").write_text("rules")
            (root / "test/component/old").unlink()
            (root / "test/component/new binary").write_bytes(b"\0binary")
            return "finished", {}

        with chdir(nested), patch.object(delegate.execution, "invoke", side_effect=edit):
            done = self.call("run", "--mode", "edit", "--ref", "HEAD~")
        self.assertEqual(done["base"], base)
        self.assertEqual(done["repository"], str(repo))
        self.assertEqual(done["changes"], ["test/component/new binary", "test/component/old"])
        self.assertEqual(git(repo, "status", "--porcelain").stdout, before)
        self.assertEqual((nested / "old").read_text(), "WIP")
        target = self.root / "target"
        git(repo, "worktree", "add", "-q", "--detach", str(target), base)
        git(target, "apply", "--index", done["patch"])
        self.assertEqual((target / "test/component/new binary").read_bytes(), b"\0binary")
        self.assertFalse((target / "test/component/old").exists())
        self.assertEqual((target / "AGENTS.md").read_text(), "rules")

    def test_export_does_not_fetch_missing_objects_from_a_partial_clone(self):
        source, clone = self.root / "source", self.root / "clone"
        git(self.root, "init", "-q", str(source))
        git(source, "config", "uploadpack.allowFilter", "true")
        (source / "file").write_text("missing")
        git(source, "add", ".")
        git(
            source,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "base",
        )
        git(self.root, "clone", "--no-checkout", "--filter=blob:none", source.as_uri(), str(clone))
        with chdir(clone), self.assertRaises(subprocess.CalledProcessError):
            self.call("run", "--executor", "native", "--model", "live")
        self.assertNotEqual(
            git(clone, "--no-lazy-fetch", "cat-file", "-e", "HEAD:file", check=False).returncode, 0
        )

    def test_full_history_tag_and_pinned_submodule_survive_move(self):
        repo = self.root / "source"
        sub = self.root / "lib"
        for path in (repo, sub):
            path.mkdir()
            git(path, "init", "-q")
            git(path, "config", "user.name", "Test")
            git(path, "config", "user.email", "test@localhost")
            (path / "file").write_text("a")
            git(path, "add", ".")
            git(path, "commit", "-qm", "base")
            git(path, "tag", "initial")
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "lib")
        git(repo, "commit", "-qm", "module")
        sha = git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "lib/file").write_text("uncommitted")
        with chdir(repo):
            job = self.call("run", "--executor", "native", "--model", "native")
        work = Path(job["task"]["workspace"])
        self.assertEqual(git(work, "rev-parse", "HEAD").stdout.strip(), sha)
        self.assertEqual(git(work, "rev-list", "--count", "HEAD").stdout.strip(), "2")
        self.assertEqual(git(work, "show", "initial:file").stdout, "a")
        self.assertEqual(git(work / "lib", "show", "HEAD:file").stdout, "a")
        self.assertFalse((work / ".git/objects/info/alternates").exists())
        self.assertEqual(git(work, "status", "--porcelain").stdout, "")
        (work / "lib/file").write_text("edit")
        with self.assertRaisesRegex(CheckError, "read-only"):
            self.submit(job)
        self.assertEqual((repo / "lib/file").read_text(), "uncommitted")

    def test_reject_read_only_changes(self):
        def edit(root, *args):
            (root / "new").touch()
            return "OK", {}

        with patch.object(delegate.execution, "invoke", side_effect=edit):
            with self.assertRaisesRegex(CheckError, "read-only task"):
                self.call("run", "--no-repo")
