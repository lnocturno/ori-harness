"""Validate harness instructions, roles and local Markdown links."""

import argparse
import json
import re
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from entry_points import HARNESS_ENTRY_POINTS, HARNESS_ROLES
from git_ops import CheckBlocked, CheckError, git, read_text


def parse_skill_frontmatter(path: Path) -> tuple[dict[str, str], str]:
    text = read_text(path)
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise CheckError(f"{path}: missing YAML frontmatter")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise CheckError(f"{path}: unterminated YAML frontmatter") from exc

    fields: dict[str, str] = {}
    for line in lines[1:end]:
        match = re.fullmatch(r"([a-z_]+):\s*(.+)", line)
        if match is None or match.group(1) in fields:
            raise CheckError(f"{path}: invalid YAML frontmatter line: {line}")
        fields[match.group(1)] = match.group(2).strip().strip('"')
    if set(fields) != {"name", "description"}:
        raise CheckError(f"{path}: frontmatter requires only name and description")
    return fields, "\n".join(lines[end + 1 :])


def tracked_paths(repository: Path) -> set[str]:
    result = git(repository, "ls-files", "-z")
    return {path for path in result.stdout.split("\0") if path}


def markdown_link_errors(repository: Path, tracked: set[str]) -> list[str]:
    """Check relative inline links to tracked files and directories, including submodules."""
    targets = {Path(path) for path in tracked}
    targets |= {parent for path in targets for parent in path.parents}
    errors = []
    for path in sorted(p for p in tracked if p.endswith(".md")):
        source = repository / path
        # Ignore fenced examples and inline code in the repository's Markdown.
        text = re.sub(r"(?ms)^ *(```|~~~).*?^ *\1 *$", "", read_text(source))
        text = re.sub(r"`[^`\n]*`", "", text)
        for link in re.findall(r"\]\(([^)\s]+)\)", text):
            name = re.split(r"[?#]", link, maxsplit=1)[0]
            if not name or re.match(r"[a-zA-Z][\w+.-]*:|//", name):
                continue
            target = (source.parent / unquote(name)).resolve()
            if (
                not target.is_relative_to(repository)
                or target.relative_to(repository) not in targets
                or not target.exists()
            ):
                errors.append(f"{path}: missing linked file: {link}")
    return errors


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


def instruction_errors(repository: Path) -> list[str]:
    errors: list[str] = []
    tracked = tracked_paths(repository)
    skills_dir = "skills"
    roles_dir = "agents"
    skill_paths = sorted(
        path for path in tracked if re.fullmatch(rf"{re.escape(skills_dir)}/[^/]+/SKILL\.md", path)
    )
    expected = {f"{skills_dir}/{name}/SKILL.md" for name in HARNESS_ENTRY_POINTS}
    errors.extend(f"missing required skill: {path}" for path in sorted(expected - tracked))
    required = {f"{roles_dir}/{name}.toml" for name in HARNESS_ROLES}
    errors.extend(f"missing required resource: {path}" for path in sorted(required - tracked))
    errors.extend(markdown_link_errors(repository, tracked))
    for skill_path in skill_paths:
        skill_file = repository / skill_path
        try:
            fields, body = parse_skill_frontmatter(skill_file)
        except CheckError as exc:
            errors.append(str(exc))
            continue

        name = fields["name"]
        if name != skill_file.parent.name or re.fullmatch(r"[a-z0-9-]{1,64}", name) is None:
            errors.append(f"{skill_file}: invalid skill name: {name}")
        if not name.startswith("ori-"):
            errors.append(f"{skill_file}: skill name must use the ori- namespace: {name}")
        if not fields["description"].strip():
            errors.append(f"{skill_file}: empty description")

        skill_directory = skill_file.parent.relative_to(repository).as_posix()
        reference_prefix = f"{skill_directory}/references/"
        reference_paths = sorted(
            path
            for path in tracked
            if path.startswith(reference_prefix)
            and path.endswith(".md")
            and "/" not in path[len(reference_prefix) :]
        )
        for reference_path in reference_paths:
            relative = f"references/{Path(reference_path).name}"
            if relative not in body:
                errors.append(f"{skill_file}: unreferenced resource: {relative}")

        for relative in sorted(set(re.findall(r"references/[A-Za-z0-9._/-]+\.md", body))):
            target = (skill_file.parent / relative).resolve()
            try:
                target_path = target.relative_to(repository).as_posix()
            except ValueError:
                target_path = ""
            if (
                skill_file.parent.resolve() not in target.parents
                or target_path not in tracked
                or not target.is_file()
            ):
                errors.append(f"{skill_file}: missing reference: {relative}")

        metadata_path = f"{skill_directory}/agents/openai.yaml"
        metadata = repository / metadata_path
        if metadata_path not in tracked:
            errors.append(f"{metadata}: missing skill metadata")
            continue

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
        if expected_name == "ori_personal_reviewer":
            if role.get("sandbox_mode") != "read-only":
                errors.append(f"{role_path}: sandbox_mode must be read-only")

    return errors


def run(repository: Path) -> dict[str, Any]:
    try:
        root = Path(git(repository, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
        errors = instruction_errors(root)
    except CheckBlocked as exc:
        return {"errors": [str(exc)], "status": "BLOCKED"}
    except CheckError as exc:
        errors = [str(exc)]
    return {"errors": errors, "status": "FAIL" if errors else "PASS"}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness_lint", description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd(),
                        help="path inside the harness checkout (default: current directory)")
    result = run(parser.parse_args(argv).repository)
    print(json.dumps(result, sort_keys=True))
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[result["status"]]
