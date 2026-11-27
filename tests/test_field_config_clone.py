"""字段配置载体兼容：进阶引用和入参渲染都不能改写原配置。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from model.schemas import ExtractionFieldCreate
from model.tables import ExtractionField
from service.config_version_service import config_from_row
from service.extraction_service import _clone_field_transient, resolve_advanced_field
from service.type_params import render_field_params


def _field_config(carrier, **overrides):
    config = {
        "field_id": "advanced", "type_id": "default", "field_name": "进阶字段",
        "source_type": "text", "is_advanced": 1, "enabled": 1, "priority": 0,
        "search_type": "context",
        "search_config": {"keywords": ["<field_result>base</field_result>"]},
        "text_extract_prompt": "提取 <field_result>base</field_result>",
        "extra_params": {"nested": {"seed": 7}},
    }
    config.update(overrides)
    field = ExtractionField(**config)
    if carrier == "snapshot":
        return SimpleNamespace(**config_from_row(field, ExtractionFieldCreate, 3))
    return field


@pytest.mark.parametrize("carrier", ["orm", "snapshot"])
@pytest.mark.parametrize("method", ["text", "table", "vl", "hybrid"])
def test_advanced_field_resolves_without_mutating_config(carrier, method):
    """真实版本快照与旧 ORM 配置都支持引用替换和页码联动。"""
    overrides = {}
    if method == "text":
        overrides = {
            "search_type": "page",
            "search_config": {"page_source_field": "base", "max_pages": 5},
        }
    elif method == "table":
        overrides = {
            "source_type": "table", "search_type": None, "search_config": None,
            "table_name_pattern": "<field_result>base</field_result>",
            "table_match_keywords": ["<field_result>base</field_result>"],
            "table_match_prompt": "匹配 <field_result>base</field_result>",
        }
    elif method == "vl":
        overrides = {
            "source_type": "vl", "search_type": None, "search_config": None,
            "vl_method": "vl_model",
            "vl_config": {
                "page_source_field": "base",
                "field_hints": "<field_result>base</field_result>",
            },
        }
    elif method == "hybrid":
        overrides = {
            "search_type": "hybrid",
            "search_config": {"items": [{
                "id": "page_item", "source_type": "text", "method": "page",
                "config": {"page_source_field": "base"},
            }]},
        }
    field = _field_config(carrier, **overrides)
    original = deepcopy({
        key: getattr(field, key)
        for key in ExtractionFieldCreate.model_fields
        if hasattr(field, key)
    })

    resolved, provenance = resolve_advanced_field(field, {"base": "甲方"}, {"base": [3, 5]})

    assert type(resolved) is type(field)
    assert resolved.text_extract_prompt == "提取 甲方"
    assert provenance["_resolved_refs"] == {"base": "甲方"}
    assert {key: getattr(field, key) for key in original} == original
    if carrier == "snapshot":
        assert resolved.version == 3
    if method == "text":
        assert resolved.search_config["page_range"] == "3-5"
    elif method == "table":
        assert resolved.table_name_pattern == "甲方"
        assert resolved.table_match_keywords == ["甲方"]
        assert resolved.table_match_prompt == "匹配 甲方"
    elif method == "vl":
        assert resolved.vl_config["page_range"] == "3,5"
        assert resolved.vl_config["field_hints"] == "甲方"
    else:
        assert resolved.search_config["items"][0]["config"]["page_range"] == "3-5"


@pytest.mark.parametrize("carrier", ["orm", "snapshot"])
@pytest.mark.parametrize("advanced", [False, True])
def test_params_and_field_refs_keep_config_and_version(carrier, advanced):
    """普通参数字段与两次克隆的进阶字段均能保留原配置及快照版本。"""
    prompt = "年度 <param>year</param>"
    if advanced:
        prompt += "，主体 <field_result>base</field_result>"
    field = _field_config(
        carrier, is_advanced=int(advanced), text_extract_prompt=prompt,
        search_config={"keywords": ["<param>year</param>"]},
    )

    rendered, param_provenance = render_field_params(field, {"year": "2026"})
    assert rendered.search_config == {"keywords": ["2026"]}
    assert param_provenance == {"_params": {"year": "2026"}}
    if advanced:
        rendered, provenance = resolve_advanced_field(rendered, {"base": "甲方"}, {})
        assert provenance == {"_resolved_refs": {"base": "甲方"}}
    assert rendered.text_extract_prompt == ("年度 2026，主体 甲方" if advanced else "年度 2026")
    assert field.text_extract_prompt == prompt
    assert field.search_config == {"keywords": ["<param>year</param>"]}
    if carrier == "snapshot":
        assert rendered.version == field.version == 3
        rendered.extra_params["nested"]["seed"] = 9
        assert field.extra_params == {"nested": {"seed": 7}}


def test_cloned_orm_field_has_independent_session_state():
    """ORM 分支仍创建未入会话的实例，不复用原对象的 SQLAlchemy 状态。"""
    field = _field_config("orm")
    with Session() as session:
        session.add(field)
        cloned = _clone_field_transient(field, text_extract_prompt="已解析")

        assert inspect(cloned).transient
        assert inspect(field).session is session
        assert list(session.new) == [field]
        assert field.text_extract_prompt == "提取 <field_result>base</field_result>"
