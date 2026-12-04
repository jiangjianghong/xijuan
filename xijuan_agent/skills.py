"""运行时发现和加载 Agent Skills。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


SKILLS_ROOT = Path(__file__).parent / "skills"
_NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str


@dataclass(frozen=True)
class LoadedSkill:
    metadata: SkillMetadata
    body: str
    allowed_tools: tuple[str, ...]
    content_hash: str


class _InvalidSkill(ValueError):
    pass


def _registered_tool_names() -> set[str]:
    # 直接导入工具注册表，避免反向导入 Agent 循环。
    from xijuan_agent.tools import TOOL_DEFINITIONS

    return {item["function"]["name"] for item in TOOL_DEFINITIONS}


def _validate_name(name: str) -> None:
    if not isinstance(name, str) or len(name) > 64 or not _NAME_PATTERN.fullmatch(name):
        raise _InvalidSkill("invalid Skill name")


def _within_root(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _frontmatter(lines: list[str], directory_name: str) -> tuple[SkillMetadata, tuple[str, ...], int]:
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise _InvalidSkill("missing YAML frontmatter")
    end = next(
        (i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"),
        None,
    )
    if end is None:
        raise _InvalidSkill("unterminated YAML frontmatter")
    try:
        values: Any = yaml.safe_load("".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise _InvalidSkill("malformed YAML frontmatter") from exc
    if not isinstance(values, dict):
        raise _InvalidSkill("frontmatter must be a mapping")

    name = values.get("name")
    description = values.get("description")
    _validate_name(name)
    if name != directory_name:
        raise _InvalidSkill("Skill name must match its directory")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise _InvalidSkill("invalid Skill description")
    allowed_value = values.get("allowed-tools", "")
    if not isinstance(allowed_value, str):
        raise _InvalidSkill("allowed-tools must be a space-separated string")
    allowed = allowed_value.split()
    if len(set(allowed)) != len(allowed) or not set(allowed) <= _registered_tool_names():
        raise _InvalidSkill("allowed-tools contains duplicate or unregistered tools")
    return SkillMetadata(name, description), tuple(allowed), end


def _read_metadata(skill_file: Path, directory_name: str) -> SkillMetadata:
    with skill_file.open("r", encoding="utf-8") as stream:
        lines = [stream.readline()]
        if lines[0].rstrip("\r\n") != "---":
            raise _InvalidSkill("missing YAML frontmatter")
        for line in stream:
            lines.append(line)
            if line.rstrip("\r\n") == "---":
                break
        else:
            raise _InvalidSkill("unterminated YAML frontmatter")
    metadata, _, _ = _frontmatter(lines, directory_name)
    return metadata


def discover_skills(root: Path = SKILLS_ROOT) -> list[SkillMetadata]:
    """只读取有效 Skill 的元数据，不读取正文。"""
    root = Path(root)
    try:
        resolved_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return []
    if not resolved_root.is_dir():
        return []

    found: list[SkillMetadata] = []
    for skill_dir in sorted(root.iterdir(), key=lambda item: item.name):
        if not skill_dir.is_dir() or not _within_root(skill_dir, resolved_root):
            continue
        try:
            _validate_name(skill_dir.name)
            skill_file = skill_dir / "SKILL.md"
            if not _within_root(skill_file, resolved_root) or not skill_file.is_file():
                continue
            found.append(_read_metadata(skill_file, skill_dir.name))
        except (OSError, UnicodeError, _InvalidSkill, yaml.YAMLError):
            continue

    counts: dict[str, int] = {}
    for item in found:
        counts[item.name] = counts.get(item.name, 0) + 1
    return sorted((item for item in found if counts[item.name] == 1), key=lambda item: item.name)


def load_skill(name: str, root: Path = SKILLS_ROOT) -> LoadedSkill:
    """校验 Skill 身份与路径边界后加载正文。"""
    try:
        _validate_name(name)
    except _InvalidSkill as exc:
        raise ValueError("invalid Skill name") from exc
    root = Path(root)
    try:
        resolved_root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Skills root does not exist") from exc
    skill_dir = root / name
    skill_file = skill_dir / "SKILL.md"
    if not _within_root(skill_dir, resolved_root) or not _within_root(skill_file, resolved_root):
        raise ValueError("Skill path is outside the selected root")
    if not skill_dir.is_dir() or not skill_file.is_file():
        raise ValueError(f"Skill not found: {name}")

    try:
        raw = skill_file.read_bytes()
        text = raw.decode("utf-8")
        metadata, allowed_tools, end = _frontmatter(text.splitlines(keepends=True), name)
    except (OSError, UnicodeError, _InvalidSkill, yaml.YAMLError) as exc:
        raise ValueError(f"Skill is unavailable: {name}") from exc
    lines = text.splitlines(keepends=True)
    return LoadedSkill(
        metadata=metadata,
        body="".join(lines[end + 1 :]).strip("\r\n"),
        allowed_tools=allowed_tools,
        content_hash=hashlib.sha256(raw).hexdigest(),
    )
