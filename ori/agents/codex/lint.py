"""Validate Codex skill metadata and read-only reviewer configuration."""

import re
import tomllib
from pathlib import Path

from ori.common.git import CheckError, read_text
from ori.entry_points import HARNESS_ENTRY_POINTS

from . import REVIEWER


def metadata_field(metadata: str, section: str, field: str) -> str:
    """Read a single direct scalar in the harness's two-space metadata format."""
    lines = metadata.splitlines()
    header = section + ":"
    if lines.count(header) != 1:
        return ""

    values: list[str] = []
    for nested in lines[lines.index(header) + 1 :]:
        if nested and not nested[0].isspace():
            break
        if nested.startswith(f"  {field}:"):
            values.append(nested.partition(":")[2].strip())
    return values[0] if len(values) == 1 else ""


def top_level_section_count(metadata: str, section: str) -> int:
    return metadata.splitlines().count(f"{section}:")


def skill_errors(
    repository: Path, tracked: set[str], skill_directory: str, name: str
) -> list[str]:
    metadata_path = f"{skill_directory}/agents/openai.yaml"
    metadata = repository / metadata_path
    if metadata_path not in tracked:
        return [f"{metadata}: missing skill metadata"]

    errors = []
    metadata_text = read_text(metadata)
    interface_count = top_level_section_count(metadata_text, "interface")
    prompt = metadata_field(metadata_text, "interface", "default_prompt")
    entry_point = name in HARNESS_ENTRY_POINTS
    if entry_point:
        if interface_count != 1:
            errors.append(f"{metadata}: user-facing skill must define one interface")
        elif set(re.findall(r"\$([\w-]+)", prompt.split(" #", 1)[0])) != {name}:
            errors.append(f"{metadata}: default prompt must invoke ${name}")
    elif interface_count:
        errors.append(f"{metadata}: internal skill metadata must not define interface")
    implicit = HARNESS_ENTRY_POINTS.get(name, False)
    policy = metadata_field(metadata_text, "policy", "allow_implicit_invocation")
    if policy != str(implicit).lower():
        errors.append(
            f"{metadata}: implicit invocation must be {'enabled' if implicit else 'disabled'}"
        )
    return errors


def role_errors(repository: Path, tracked: set[str]) -> list[str]:
    errors = []
    roles_dir = "agents"
    role_paths = sorted(
        path for path in tracked if re.fullmatch(rf"{re.escape(roles_dir)}/[^/]+\.toml", path)
    )
    if not role_paths:
        errors.append(f"{repository / roles_dir}: no tracked agent roles")

    for role_relative in role_paths:
        role_path = repository / role_relative
        expected_name = role_path.stem
        try:
            role = tomllib.loads(read_text(role_path))
        except (CheckError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"{role_path}: invalid TOML: {exc}")
            continue
        if role.get("name") != expected_name:
            errors.append(f"{role_path}: role name does not match {expected_name}")
        description = role.get("description")
        if not isinstance(description, str) or not description.strip():
            errors.append(f"{role_path}: description is empty")
        instructions = role.get("developer_instructions")
        if not isinstance(instructions, str) or not instructions.strip():
            errors.append(f"{role_path}: developer_instructions is empty")
        if role_relative == REVIEWER:
            for setting in ("sandbox_mode", "approval_policy", "mcp_servers"):
                if setting in role:
                    errors.append(f"{role_path}: {setting} is inherited from the parent session")
            features = role.get("features", {})
            for feature in ("apps", "plugins"):
                if not isinstance(features, dict) or features.get(feature) is not False:
                    errors.append(f"{role_path}: disable features.{feature} for reviewers")

    return errors
