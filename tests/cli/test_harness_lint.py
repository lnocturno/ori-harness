"""Checks for the standalone harness linter and its resource rules."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ori import harness_lint
from ori.common.git import git


class InstructionCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = Path(__file__).resolve().parents[2]

    def cli(self, cwd, *args, status):
        result = subprocess.run(
            [self.repository / "bin/harness_lint", *args], cwd=cwd,
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_standalone_command_resolves_the_checkout_from_a_subdirectory(self):
        report = self.cli(self.repository / "skills", status=0)
        self.assertEqual(report, {"errors": [], "status": "PASS"})

    def test_standalone_command_distinguishes_invalid_and_unavailable_checkouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init", "-q")
            report = self.cli(self.repository, "--repository", root, status=1)
            self.assertEqual(report["status"], "FAIL")
            self.assertIn("missing required skill: skills/ori-dev/SKILL.md", report["errors"])
            report = self.cli(self.repository, "--repository", root / "gone", status=2)
            self.assertEqual(report["status"], "BLOCKED")
            self.assertTrue(report["errors"])

    def test_missing_required_skill_and_its_incoming_link_are_reported(self):
        paths = {
            p
            for p in harness_lint.tracked_paths(self.repository)
            if not p.startswith("skills/ori-series-finish/")
        }
        with mock.patch.object(harness_lint, "tracked_paths", return_value=paths):
            errors = harness_lint.instruction_errors(self.repository)
        self.assertIn("missing required skill: skills/ori-series-finish/SKILL.md", errors)
        self.assertIn(
            "skills/ori-mr-publish/SKILL.md: missing linked file: ../ori-series-finish/SKILL.md",
            errors,
        )

    def test_local_links_in_docs_and_skills_must_resolve_to_tracked_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_role_config(root)
            (root / "README.md").write_text(
                "[docs](doc/) [guide](doc/HARNESS.md#topic) [here](#topic)\n"
                "[online](https://example.org) `[example](example.md)`\n"
                "```md\n[example](missing.md)\n```\n[local](local.md)\n"
            )
            (root / "skills/ori-audit/guide.md").write_text("[protocol](handoff.md)")
            git(root, "add", ".")
            (root / "local.md").touch()
            with mock.patch.dict(harness_lint.HARNESS_ENTRY_POINTS, {}, clear=True):
                errors = harness_lint.instruction_errors(root)
            self.assertEqual(errors, [
                "README.md: missing linked file: local.md",
                "skills/ori-audit/guide.md: missing linked file: handoff.md",
            ])

    def test_missing_fixed_reviewer_is_reported(self):
        path = "agents/ori_personal_reviewer.toml"
        tracked = harness_lint.tracked_paths(self.repository) - {path}
        with mock.patch.object(harness_lint, "tracked_paths", return_value=tracked):
            errors = harness_lint.instruction_errors(self.repository)
        self.assertIn(f"missing required resource: {path}", errors)

    def test_missing_harness_roles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary)
            git(app, "init", "-q")
            errors = harness_lint.instruction_errors(app)
            self.assertTrue(any("no tracked agent roles" in error for error in errors))

    def test_unavailable_instruction_file_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            skill_file = skill / "SKILL.md"
            skill_file.write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            skill_file.unlink()
            result = harness_lint.run(root)
        self.assertEqual(result["status"], "BLOCKED")

    def test_invalid_instruction_encoding_is_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            skill_file = skill / "SKILL.md"
            skill_file.write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            skill_file.write_bytes(b"\xff")
            result = harness_lint.run(root)
        self.assertEqual(result["status"], "FAIL")

    def test_unnamespaced_repository_skill_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(
            any(
                "skill name must use the ori- namespace: example" in error
                for error in errors
            )
        )

    def test_namespaced_repository_skill_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            with mock.patch.dict(harness_lint.HARNESS_ENTRY_POINTS, {}, clear=True):
                errors = harness_lint.instruction_errors(root)
        self.assertEqual(errors, [])

    def test_missing_reference_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n\n"
                "Read `references/missing.md`.\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("missing reference" in error for error in errors))

    def test_unreferenced_resource_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            references = skill / "references"
            references.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            (references / "unused.md").write_text("# Unused\n", encoding="utf-8")
            self._write_role_config(root)
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("unreferenced resource" in error for error in errors))

    def test_role_name_mismatch_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_role_config(root, role_name="wrong")
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("role name does not match" in error for error in errors))

    def test_missing_skill_metadata_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root, write_skill_metadata=False)
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("missing skill metadata" in error for error in errors))

    def test_user_facing_skill_requires_interface(self) -> None:
        for name in ("ori-mr-publish", "ori-series-finish", "ori-series-osak"):
            with self.subTest(skill=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                skill = root / "skills" / name
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text(
                    f"---\nname: {name}\ndescription: Prepare an ORI task.\n---\n",
                    encoding="utf-8",
                )
                self._write_role_config(root)
                errors = harness_lint.instruction_errors(root)
                self.assertTrue(
                    any("user-facing skill must define one interface" in error for error in errors)
                )
                (skill / "agents" / "openai.yaml").write_text(
                    f'interface:\n  default_prompt: "Use ${name}."\n\n'
                    "policy:\n  allow_implicit_invocation: false\n",
                    encoding="utf-8",
                )
                with mock.patch.dict(harness_lint.HARNESS_ENTRY_POINTS, {name: False}, clear=True):
                    self.assertEqual(harness_lint.instruction_errors(root), [])
                    (skill / "agents" / "openai.yaml").write_text(
                        f'interface:\n  display_name: "${name}"\n'
                        f'  default_prompt: "Use ${name}-open."\n'
                        "policy:\n  allow_implicit_invocation: false\n"
                    )
                    errors = harness_lint.instruction_errors(root)
                    self.assertTrue(any("default prompt" in error for error in errors))

    def test_internal_skill_interface_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            metadata = skill / "agents" / "openai.yaml"
            metadata.write_text(
                'interface:\n  default_prompt: "Use $ori-example."\n\n'
                "policy:\n  allow_implicit_invocation: false\n",
                encoding="utf-8",
            )
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(
            any(
                "internal skill metadata must not define interface" in error
                for error in errors
            )
        )

    def test_missing_role_description_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_role_config(root, role_description="")
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("description is empty" in error for error in errors))

    def test_reviewer_uses_supported_capability_limits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_role_config(root, settings='sandbox_mode = "read-only"')
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("sandbox_mode is inherited" in error for error in errors))
        for feature in ("apps", "plugins"):
            self.assertTrue(any(f"disable features.{feature}" in error for error in errors))

    def test_implicit_skill_invocation_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            metadata = skill / "agents" / "openai.yaml"
            metadata.write_text(
                "policy:\n  allow_implicit_invocation: true\n",
                encoding="utf-8",
            )
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("implicit invocation must be disabled" in error for error in errors))

    def test_nested_implicit_invocation_policy_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            metadata = skill / "agents" / "openai.yaml"
            metadata.write_text(
                "policy:\n  nested:\n    allow_implicit_invocation: false\n",
                encoding="utf-8",
            )
            errors = harness_lint.instruction_errors(root)
        self.assertTrue(any("implicit invocation must be disabled" in error for error in errors))

    def test_untracked_instruction_files_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "ori-example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: ori-example\ndescription: Example skill.\n---\n",
                encoding="utf-8",
            )
            self._write_role_config(root)
            references = skill / "references"
            references.mkdir()
            (references / "unused.md").write_text("# Untracked\n", encoding="utf-8")
            untracked = root / "skills" / "untracked"
            untracked.mkdir()
            (untracked / "SKILL.md").write_text("invalid\n", encoding="utf-8")
            with mock.patch.dict(harness_lint.HARNESS_ENTRY_POINTS, {}, clear=True):
                errors = harness_lint.instruction_errors(root)
        self.assertEqual(errors, [])

    @staticmethod
    def _write_role_config(
        root: Path,
        role_name: str = "ori_personal_reviewer",
        *,
        role_description: str = "Review one range.",
        settings: str = "[features]\napps = false\nplugins = false",
        write_skill_metadata: bool = True,
    ) -> None:
        (root / "skills/ori-audit").mkdir(parents=True, exist_ok=True)
        (root / "doc").mkdir(exist_ok=True)
        (root / "doc/HARNESS.md").touch()
        if write_skill_metadata:
            for skill in (root / "skills").glob("*/SKILL.md"):
                metadata = skill.parent / "agents" / "openai.yaml"
                metadata.parent.mkdir()
                metadata.write_text(
                    "policy:\n  allow_implicit_invocation: false\n",
                    encoding="utf-8",
                )
        agents = root / "agents"
        agents.mkdir(parents=True)
        (agents / "ori_personal_reviewer.toml").write_text(
            f'name = "{role_name}"\n'
            f'description = "{role_description}"\n'
            'developer_instructions = "Review."\n'
            f"{settings}\n",
            encoding="utf-8",
        )
        git(root, "init", "-q")
        git(root, "add", ".")


if __name__ == "__main__":
    unittest.main()
