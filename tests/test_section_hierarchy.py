"""章节树回归：覆盖以工代赈文件中出现的混合编号与目录。"""

import pytest

from service.extraction_service import _classify_heading, parse_sections, search_section


def document(*titles):
    return "".join(f"# {title}\n\n正文{idx}\n\n" for idx, title in enumerate(titles))


def test_arabic_chapter_contains_sections_until_next_chapter():
    content = document("第1章概述", "1.1.项目概况", "1.1.1.项目名称", "第2章 建设背景", "2.1.政策")
    sections = parse_sections(content)
    chapter = sections[0]
    assert chapter.number == "第1章"
    assert chapter.title == "概述"
    assert chapter.tree_end_pos == sections[3].start_pos
    assert sections[1].title == "项目概况"
    assert sections[1].tree_end_pos == sections[3].start_pos


@pytest.mark.parametrize("local", ["1. 分项", "1、分项", "（1）分项", "1）分项", "一、分项", "（一）分项"])
def test_local_numbering_stays_inside_decimal_section(local):
    content = document("第四章 建设方案", "4.3 排水工程", "4.3.4 设计做法", "4.3.4.1 新建排水渠", local, "4.3.4.2 暗排水渠", "4.4 挡土墙")
    sections = parse_sections(content)
    assert sections[4].numbered
    assert sections[4].level > sections[3].level
    assert sections[3].tree_end_pos == sections[5].start_pos
    assert sections[2].tree_end_pos == sections[6].start_pos
    assert sections[1].tree_end_pos == sections[6].start_pos


def test_local_siblings_and_children_reset_at_next_decimal_section():
    content = document("第四章 建设方案", "4.1 道路", "1. 施工", "(1) 材料", "1）规格", "2）型号", "(2) 工艺", "2. 验收", "4.2 供水", "(1) 设计参数", "第五章 投资")
    sections = parse_sections(content)
    assert sections[2].level == sections[7].level
    assert sections[3].level == sections[6].level
    assert sections[4].level == sections[5].level
    assert sections[2].tree_end_pos == sections[7].start_pos
    assert sections[3].tree_end_pos == sections[6].start_pos
    assert sections[1].tree_end_pos == sections[8].start_pos
    assert sections[9].level > sections[8].level
    assert sections[8].tree_end_pos == sections[10].start_pos


def test_chapter_and_chinese_list_are_different_levels():
    content = document("第一章 总则", "一、范围", "（一）子项", "二、对象", "第二章 规定")
    sections = parse_sections(content)
    assert sections[0].level < sections[1].level < sections[2].level
    assert sections[1].level == sections[3].level
    assert sections[0].tree_end_pos == sections[4].start_pos


@pytest.mark.parametrize("root1,root2", [("一、概况", "二、预算"), ("（一）概况", "（二）预算")])
def test_chinese_root_stays_open_while_decimal_children_are_parsed(root1, root2):
    content = document(root1, "1.1 位置", root2, "2.1 费用")
    sections = parse_sections(content)
    assert sections[0].level == sections[2].level
    assert sections[0].tree_end_pos == sections[2].start_pos
    assert sections[2].level < sections[3].level
    assert sections[2].tree_end_pos == len(content)


def test_single_number_root_contains_decimal_children():
    content = document("1 概况", "1.1 位置", "1.1.1 坐标", "2 方案", "2.1 道路")
    sections = parse_sections(content)
    assert sections[0].level < sections[1].level < sections[2].level
    assert sections[0].tree_end_pos == sections[3].start_pos
    assert sections[0].level == sections[3].level


def test_numeric_root_sibling_without_children_still_closes_previous_root():
    content = document("1 概况", "1.1 位置", "2 结论", "3 预算", "3.1 明细")
    sections = parse_sections(content)
    assert sections[0].level == sections[2].level == sections[3].level
    assert sections[0].tree_end_pos == sections[2].start_pos
    assert sections[1].tree_end_pos == sections[2].start_pos


def test_numeric_root_can_have_a_plain_heading_before_its_child():
    content = document("1 概况", "位置示意图", "1.1 位置", "2 结论")
    sections = parse_sections(content)
    assert sections[0].level < sections[2].level
    assert sections[0].tree_end_pos == sections[3].start_pos


def test_local_numeric_series_does_not_advance_root_series():
    content = document("1. 概况", "1.1 位置", "1. 施工", "2. 材料", "1.2 方案", "2. 预算")
    sections = parse_sections(content)
    assert sections[0].level == sections[5].level
    assert sections[2].level == sections[3].level > sections[1].level
    assert sections[1].tree_end_pos == sections[4].start_pos
    assert sections[0].tree_end_pos == sections[5].start_pos


def test_measurement_heading_does_not_close_section():
    content = document("第四章 建设方案", "4.4 挡土墙", "4.4.2 详细做法", "2.5米高毛石挡土墙做法", "第五章 投资")
    sections = parse_sections(content)
    assert not sections[3].numbered
    assert sections[2].tree_end_pos == sections[4].start_pos


def test_explicit_markdown_hierarchy_keeps_plain_parent():
    content = "# 建设方案\n\n## 道路\n\n### 路面\n\n材料\n\n## 供水\n\n参数\n\n# 投资\n"
    sections = parse_sections(content)
    assert [s.level for s in sections] == [1, 2, 3, 2, 1]
    assert sections[0].tree_end_pos == sections[4].start_pos
    assert sections[1].tree_end_pos == sections[3].start_pos


def test_partial_markdown_depth_does_not_override_numbered_hierarchy():
    content = "# 第一章 概况\n\n# 1.1 位置\n\n## 插图\n\n图说明\n\n# 第二章 预算\n"
    sections = parse_sections(content)
    assert sections[0].level < sections[1].level < sections[2].level
    assert sections[0].tree_end_pos == sections[3].start_pos
    assert sections[1].tree_end_pos == sections[3].start_pos


def test_plain_same_markdown_heading_with_child_does_not_close_numbered_chapter():
    content = "# 第一章 概况\n\n# 1.1 位置\n\n# 插图\n\n## 细节\n\n# 1.2 方案\n\n# 第二章 预算\n"
    sections = parse_sections(content)
    assert sections[0].tree_end_pos == sections[5].start_pos
    assert sections[1].tree_end_pos == sections[4].start_pos
    assert sections[1].level < sections[2].level < sections[3].level


def test_toc_leaders_and_decimal_trailing_dot_are_not_title():
    assert _classify_heading("第7章 群众务工组织 ..... 71")[1:3] == ("第7章", "群众务工组织")
    assert _classify_heading("7.1. 组织架构")[1:3] == ("7.1", "组织架构")


async def test_search_selects_body_when_llm_selects_toc(monkeypatch):
    content = document("第9章 劳务报酬发放 ..... 76", "第10章 技能培训 ..... 78", "第9章 劳务报酬发放", "9.1 发放标准", "9.2 发放方式", "第10章 技能培训")

    async def select_first(*args, **kwargs):
        return "1"

    monkeypatch.setattr("service.extraction_service.chat_completion", select_first)
    results = await search_section(content, {"section_pattern": "劳务报酬发放", "section_match_type": "llm", "max_results": 1})
    assert len(results) == 1
    assert results[0]["section_index"] == 2
    assert "发放标准" in results[0]["content"]
    assert "技能培训" not in results[0]["content"]


async def test_same_title_in_different_body_sections_is_not_dropped():
    content = document("第一章 建设", "1.1 保障措施", "第二章 运营", "2.1 保障措施")
    results = await search_section(content, {"section_pattern": "保障措施", "section_match_type": "exact"})
    assert [r["section_number"] for r in results] == ["1.1", "2.1"]


@pytest.mark.parametrize("match_type", ["contains", "exact", "fuzzy"])
async def test_section_retrieval_includes_local_subsections(match_type):
    content = document("第4章 建设方案", "4.3 道路工程", "4.3.1 施工方案", "1. 材料", "(1) 规格", "4.4 供水工程")
    results = await search_section(content, {"section_pattern": "道路工程", "section_match_type": match_type})
    assert len(results) == 1
    assert "材料" in results[0]["content"] and "规格" in results[0]["content"]
    assert "供水工程" not in results[0]["content"]


async def test_outline_endpoint_and_search_share_subtree_boundaries():
    """直接调用真实路由，数据库仅返回固定原文，验证 API 和检索切片一致。"""
    from types import SimpleNamespace
    from blue_print.file_router import get_file_outline

    content = document("第1章 概况", "1.1 项目概况", "1.1.1 位置", "(1) 坐标", "第2章 预算")

    class ReadOnlySession:
        async def execute(self, _statement):
            return SimpleNamespace(
                one_or_none=lambda: SimpleNamespace(file_content=content, page_mapping=None)
            )

    outline = (await get_file_outline("fixture", ReadOnlySession())).data
    result = (await search_section(content, {"section_pattern": "项目概况", "section_match_type": "exact"}))[0]
    assert outline[1]["tree_content"] == result["content"]
    assert outline[1]["tree_end_pos"] == result["end_pos"] == outline[4]["start_pos"]
    assert "坐标" in outline[1]["tree_content"]
    assert "坐标" not in outline[1]["content"]
    assert outline[1]["start_page"] is None
    assert outline[1]["end_page"] is None
    assert outline[1]["content_start_page"] is None
    assert outline[1]["content_end_page"] is None


def test_lookup_section_page_range_heading_prefix_and_boundaries():
    """跳过行首 # 前缀且严格半开区间，不向前借上一页也不向后吞下一章。"""
    from utils.page_mapping import lookup_section_page_range

    ch1 = "# 第一章 项目总论与概述\n\n第一章正文结束内容。"
    # 12->21 跨 9 页，填充真实文本长度以避免触发 split_span_by_pages 的假锚防御
    ch2_filler = "本章节详细阐述工程总体设计方案与核心技术指标。" * 45
    ch2 = f"\n\n# 第二章 工程总体设计方案\n\n{ch2_filler}\n\n第二章末页补充说明。"
    ch3 = "\n\n# 第三章 投资估算与资金筹措\n\n第三章正文。"
    content = ch1 + ch2 + ch3

    ch2_text_pos = content.index("第二章 工程总体设计方案")
    ch2_end_block_pos = content.index("第二章末页补充说明")
    ch3_start_pos = content.index("# 第三章")
    ch3_text_pos = content.index("第三章 投资估算与资金筹措")

    mapping = [
        {"start_pos": content.index("第一章 项目总论与概述"), "end_pos": 14, "page_num": 11},
        {"start_pos": ch2_text_pos, "end_pos": ch2_text_pos + 12, "page_num": 12},
        {"start_pos": ch2_end_block_pos, "end_pos": ch2_end_block_pos + 9, "page_num": 21},
        {"start_pos": ch3_text_pos, "end_pos": ch3_text_pos + 13, "page_num": 22},
    ]

    assert lookup_section_page_range(content, mapping, 0, content.index("# 第二章")) == (11, 11)
    assert lookup_section_page_range(content, mapping, content.index("# 第二章"), ch3_start_pos) == (12, 21)
    assert lookup_section_page_range(content, mapping, ch3_start_pos, len(content)) == (22, 22)


def test_lookup_section_page_range_short_unanchored_heading():
    """短标题无自身锚点且紧接新页首块时对齐首块页码；若有自身正文则保留跨页。"""
    from utils.page_mapping import lookup_section_page_range

    # 场景 1：短标题紧接新页正文，无中间正文
    content1 = "# 第一章 项目总论说明\n\n前页正文。\n\n# 四、结论\n\n本项目技术可行且经济合理，建议尽快实施。"
    sec_start1 = content1.index("# 四、结论")
    body_pos1 = content1.index("本项目技术可行")
    mapping1 = [
        {"start_pos": content1.index("第一章 项目总论说明"), "end_pos": 13, "page_num": 11},
        {"start_pos": body_pos1, "end_pos": body_pos1 + 18, "page_num": 12},
    ]
    assert lookup_section_page_range(content1, mapping1, sec_start1, len(content1)) == (12, 12)

    # 场景 2：短标题后有本页简短正文再翻页，应保留 (11, 12)
    content2 = "# 第一章 项目总论说明\n\n前页正文。\n\n# 四、结论\n\n引言。\n\n本项目技术可行且经济合理，建议尽快实施。"
    sec_start2 = content2.index("# 四、结论")
    body_pos2 = content2.index("本项目技术可行")
    mapping2 = [
        {"start_pos": content2.index("第一章 项目总论说明"), "end_pos": 13, "page_num": 11},
        {"start_pos": body_pos2, "end_pos": body_pos2 + 18, "page_num": 12},
    ]
    assert lookup_section_page_range(content2, mapping2, sec_start2, len(content2)) == (11, 12)


async def test_outline_endpoint_returns_subtree_and_content_page_ranges():
    """大纲接口应返回整章子树页码与自身正文页码，且父章短标题平铺页码不低于子树起始页。"""
    from types import SimpleNamespace
    from blue_print.file_router import get_file_outline

    sec21_body = "总体方案正文内容详述。" * 90
    content = (
        "# 第一章 项目总论与概述\n\n第一章正文。\n\n"
        "# 第二章 设计\n\n"
        f"## 2.1 总体设计方案与原则\n\n{sec21_body}\n\n"
        "## 2.2 详细施工组织设计\n\n施工组织末页正文。\n\n"
        "# 第三章 投资估算与资金筹措\n\n预算正文。\n"
    )
    mapping = [
        {"start_pos": content.index("第一章 项目总论与概述"), "end_pos": 14, "page_num": 11},
        {"start_pos": content.index("2.1 总体设计方案与原则"), "end_pos": content.index("2.1 总体设计方案与原则") + 13, "page_num": 12},
        {"start_pos": content.index("2.2 详细施工组织设计"), "end_pos": content.index("2.2 详细施工组织设计") + 12, "page_num": 21},
        {"start_pos": content.index("第三章 投资估算与资金筹措"), "end_pos": content.index("第三章 投资估算与资金筹措") + 13, "page_num": 22},
    ]

    class ReadOnlySession:
        async def execute(self, _statement):
            return SimpleNamespace(
                one_or_none=lambda: SimpleNamespace(
                    file_content=content,
                    page_mapping=mapping,
                )
            )

    outline = (await get_file_outline("fixture-pages", ReadOnlySession())).data
    # 第一章（单页叶子）
    assert (outline[0]["start_page"], outline[0]["end_page"]) == (11, 11)
    assert (outline[0]["content_start_page"], outline[0]["content_end_page"]) == (11, 11)
    # 第二章（无锚点短父标题：整章 P12-P21，自身平铺页码对齐到 P12，不退回 P11）
    assert (outline[1]["start_page"], outline[1]["end_page"]) == (12, 21)
    assert (outline[1]["content_start_page"], outline[1]["content_end_page"]) == (12, 12)
    # 2.1 / 2.2 子节
    assert (outline[2]["start_page"], outline[2]["end_page"]) == (12, 12)
    assert (outline[3]["start_page"], outline[3]["end_page"]) == (21, 21)
    # 第三章
    assert (outline[4]["start_page"], outline[4]["end_page"]) == (22, 22)
