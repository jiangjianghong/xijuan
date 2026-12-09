import pytest

import xijuan_agent.skills as skills_module
from xijuan_agent.skills import (
    LoadedSkill,
    SkillMetadata,
    discover_skills,
    load_skill,
)


EXPECTED_DESCRIPTION = (
    "根据证据需求选择检索工具，搜索、比较、核验并读取引用 PDF 的正文、章节和表格证据。"
)
EXPECTED_WORKFLOW_ADVISOR_DESCRIPTION = (
    "基于对当前引用 PDF 的现场检索测试，为同类文档推荐可落地的字段抽取与逻辑分析工作流配置"
    "（包含来源类型、检索/匹配方式、关键词与正则、上下文字数/停用词/阈值等参数、占位符、提示词及多文档泛化建议）。"
    "当用户希望设计、推荐、优化或排查文档抽取配置、分析规则或整套同类文件工作流时使用。"
)
EXPECTED_TOOLS = (
    "search_context",
    "search_rule",
    "search_chunk_db",
    "search_bm25",
    "search_vector_db",
    "search_page",
    "list_sections",
    "read_section",
    "list_tables",
    "read_table",
)


def _write_skill(root, directory_name, *, name=None, description=EXPECTED_DESCRIPTION,
                 allowed_tools=(), body="依据来源证据作答。"):
    skill_dir = root / directory_name
    skill_dir.mkdir(parents=True)
    frontmatter = ["---", f"name: {name or directory_name}", f"description: {description}"]
    if allowed_tools:
        frontmatter.append(f"allowed-tools: {' '.join(allowed_tools)}")
    (skill_dir / "SKILL.md").write_text(
        "\n".join([*frontmatter, "---", body]), encoding="utf-8"
    )
    return skill_dir / "SKILL.md"


def test_discovery_returns_metadata_without_reading_skill_bodies(tmp_path, monkeypatch):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    skill_file = _write_skill(skills_root, "document-research")
    original_read_text = type(skill_file).read_text

    def metadata_only_read(path, *args, **kwargs):
        if path == skill_file:
            raise AssertionError("discover_skills 不应读取 Skill 正文")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(type(skill_file), "read_text", metadata_only_read)
    assert discover_skills(root=skills_root) == [
        SkillMetadata(name="document-research", description=EXPECTED_DESCRIPTION)
    ]


def test_load_skill_returns_body_tools_and_content_hash(tmp_path):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    body = "搜索、比较并核验引用 PDF 中的证据。"
    _write_skill(skills_root, "document-research", allowed_tools=EXPECTED_TOOLS, body=body)

    loaded = load_skill("document-research", root=skills_root)

    assert isinstance(loaded, LoadedSkill)
    assert loaded.metadata == SkillMetadata("document-research", EXPECTED_DESCRIPTION)
    assert loaded.body == body
    assert loaded.allowed_tools == EXPECTED_TOOLS
    assert len(loaded.content_hash) == 64


@pytest.mark.parametrize(
    "name",
    ["-bad", "bad-", "two--hyphens", "Upper", "with space", "x" * 65],
)
def test_discovery_rejects_invalid_names(tmp_path, name):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _write_skill(skills_root, name, name=name)
    assert discover_skills(root=skills_root) == []


def test_discovery_rejects_directory_frontmatter_name_mismatch(tmp_path):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _write_skill(skills_root, "expected", name="different")
    assert discover_skills(root=skills_root) == []


@pytest.mark.parametrize("frontmatter", ["", "---\nname: [\n---\nbody", "name: absent"])
def test_discovery_rejects_malformed_or_missing_frontmatter(tmp_path, frontmatter):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    skill_dir = skills_root / "document-research"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(frontmatter, encoding="utf-8")
    assert discover_skills(root=skills_root) == []


@pytest.mark.parametrize("description", ["", "   ", "x" * 1025])
def test_discovery_rejects_empty_or_overlong_descriptions(tmp_path, description):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _write_skill(skills_root, "document-research", description=description)
    assert discover_skills(root=skills_root) == []


def test_discovery_rejects_duplicate_names(tmp_path, monkeypatch):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _write_skill(skills_root, "first")
    _write_skill(skills_root, "second")
    duplicate = SkillMetadata("duplicate", EXPECTED_DESCRIPTION)
    monkeypatch.setattr(skills_module, "_read_metadata", lambda *_: duplicate)
    assert discover_skills(root=skills_root) == []


def test_discovery_rejects_unregistered_tools(tmp_path):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _write_skill(skills_root, "document-research", allowed_tools=("not-a-tool",))
    assert discover_skills(root=skills_root) == []


@pytest.mark.parametrize("allowed_tools", ["[search_context]", "42", "null"])
def test_discovery_rejects_non_string_allowed_tools(tmp_path, allowed_tools):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    skill_dir = skills_root / "document-research"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: document-research\n"
        f"description: {EXPECTED_DESCRIPTION}\n"
        f"allowed-tools: {allowed_tools}\n"
        "---\n正文\n",
        encoding="utf-8",
    )

    assert discover_skills(root=skills_root) == []


def test_discovery_rejects_skill_directory_symlink_escape(tmp_path):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _write_skill(outside, "document-research")
    (skills_root / "document-research").symlink_to(outside, target_is_directory=True)
    assert discover_skills(root=skills_root) == []


def test_load_skill_rejects_invalid_name_and_path_escape(tmp_path):
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _write_skill(outside, "document-research")
    (skills_root / "document-research").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        load_skill("../document-research", root=skills_root)
    with pytest.raises(ValueError):
        load_skill("document-research", root=skills_root)


def test_production_skill_matches_required_document_research_contract():
    from xijuan_agent import tools

    skills = discover_skills()
    assert skills == [
        SkillMetadata(
            name="document-research",
            description=EXPECTED_DESCRIPTION,
        ),
        SkillMetadata(
            name="workflow-config-advisor",
            description=EXPECTED_WORKFLOW_ADVISOR_DESCRIPTION,
        ),
    ]
    assert load_skill("document-research").allowed_tools == EXPECTED_TOOLS
    assert set(tools.TOOL_DEFINITIONS_BY_NAME) == {
        item["function"]["name"] for item in tools.TOOL_DEFINITIONS
    }
    assert tools.SHARED_TOOL_NAMES == {"web_search", "pdf_reader", "calculator"}
    assert "calculator" not in load_skill("document-research").allowed_tools
    assert set(EXPECTED_TOOLS) <= set(tools.TOOL_DEFINITIONS_BY_NAME)


def test_production_workflow_config_advisor_skill_contract_and_budget():
    from utils.config import AgentConfig
    from xijuan_agent import agent, tools

    loaded = load_skill("workflow-config-advisor")
    assert loaded.metadata == SkillMetadata(
        name="workflow-config-advisor",
        description=EXPECTED_WORKFLOW_ADVISOR_DESCRIPTION,
    )
    assert loaded.allowed_tools == EXPECTED_TOOLS
    assert not (set(loaded.allowed_tools) & tools.SHARED_TOOL_NAMES)

    for required_topic in (
        "list_sections",
        "read_section",
        "section_pattern",
        "list_tables",
        "read_table",
        "table_match_keywords",
        "context_before",
        "context_after",
        "stop_words",
        "search_bm25",
        "search_vector_db",
        "page_content",
        "hybrid",
        "混合检索结果",
        "vl_locate",
        "is_advanced",
        "AnalysisRule",
        "<field_result>",
        "<param>",
        "泛化",
    ):
        assert required_topic in loaded.body, f"Skill 正文缺少关键主题: {required_topic}"

    config = AgentConfig()
    schemas = agent._tool_schemas([loaded], discover_skills())
    fixed_messages = [
        {"role": "system", "content": agent.SYSTEM_PROMPT},
        agent._skill_context_message(loaded),
    ]
    total_fixed = (
        agent.estimate_tokens(fixed_messages, "o200k_base")
        + agent._request_overhead(config, schemas, "o200k_base")
    )
    assert config.context_max_tokens - total_fixed >= 9000
