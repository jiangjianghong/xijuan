"""指标级模型额外参数的校验、覆盖与调试入口。"""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from blue_print.analysis_router import _load_debug_rule
from blue_print.extraction_router import _build_temp_field
from model.schemas import (
    AnalysisRuleCreate,
    AnalysisTestRequest,
    ExportFieldItem,
    ExportRuleItem,
    ExtractionFieldCreate,
)
from service import analysis_service
from utils.config import AppConfig
from utils.model_config import (
    metric_extra_params,
    model_config_context,
    with_field_extra_params,
)
from utils import llm_client, vl_client


def test_metric_schemas_accept_json_objects_and_reject_reserved_keys():
    field = ExtractionFieldCreate(
        field_id="f1",
        field_name="字段",
        source_type="text",
        text_extract_prompt="提取<search_result>内容</search_result>",
        extra_params={"seed": 7},
    )
    rule = AnalysisRuleCreate(
        rule_id="r1",
        rule_name="规则",
        rule_type="judge",
        expression="判断<field_result>f1</field_result>",
        extra_params={"top_k": 5},
    )
    assert field.extra_params == {"seed": 7}
    assert rule.extra_params == {"top_k": 5}

    with pytest.raises(ValidationError, match="messages"):
        ExtractionFieldCreate(
            field_id="f2",
            field_name="字段",
            source_type="text",
            text_extract_prompt="提取<search_result>内容</search_result>",
            extra_params={"messages": []},
        )
    with pytest.raises(ValidationError, match="model"):
        AnalysisRuleCreate(
            rule_id="r2",
            rule_name="规则",
            rule_type="judge",
            expression="判断<field_result>f1</field_result>",
            extra_params={"model": "override"},
        )


def test_type_export_schemas_preserve_metric_extra_params():
    field = ExportFieldItem(
        field_id="f1", field_name="字段", source_type="vl",
        extra_params={"seed": 7},
    )
    rule = ExportRuleItem(
        rule_id="r1", rule_name="规则", rule_type="judge",
        expression="判断<field_result>f1</field_result>",
        extra_params={"top_k": 5},
    )
    assert field.model_dump()["extra_params"] == {"seed": 7}
    assert rule.model_dump()["extra_params"] == {"top_k": 5}


def test_temporary_extraction_debug_config_keeps_extra_params():
    field = _build_temp_field({
        "field_id": "f1",
        "field_name": "字段",
        "source_type": "text",
        "extra_params": {"seed": 7},
    })
    assert field.extra_params == {"seed": 7}

    with pytest.raises(HTTPException) as exc_info:
        _build_temp_field({"extra_params": {"stream": True}})
    assert exc_info.value.status_code == 422


async def test_temporary_analysis_debug_config_keeps_extra_params():
    req = AnalysisTestRequest(
        file_id="file-1",
        config={
            "rule_id": "r1",
            "rule_name": "规则",
            "rule_type": "judge",
            "expression": "判断<field_result>f1</field_result>",
            "extra_params": {"seed": 9},
        },
    )
    rule = await _load_debug_rule(req, None)
    assert rule.extra_params == {"seed": 9}

    bad_req = AnalysisTestRequest(
        file_id="file-1",
        config={
            "rule_id": "r1",
            "rule_name": "规则",
            "rule_type": "judge",
            "expression": "判断<field_result>f1</field_result>",
            "extra_params": {"messages": []},
        },
    )
    with pytest.raises(HTTPException) as exc_info:
        await _load_debug_rule(bad_req, None)
    assert exc_info.value.status_code == 422


async def test_field_context_overrides_global_params_and_replaces_extra_body(monkeypatch):
    cfg = AppConfig()
    cfg.extraction.extra_params = {
        "vendor_option": "global",
        "global_only": "global",
        "temperature": 0.2,
        "extra_body": {"global": True},
    }
    monkeypatch.setattr(llm_client, "get_config", lambda: cfg)
    payloads = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, json, **kwargs):
            payloads.append(json)
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"choices": [{"message": {"content": "ok"}}]},
            )

    monkeypatch.setattr(llm_client, "get_model_client", lambda: Client())

    @with_field_extra_params("extraction")
    async def invoke(file_id, field):
        return await llm_client.chat_completion("prompt")

    field = SimpleNamespace(extra_params={
        "vendor_option": "metric",
        "temperature": 0.8,
        "extra_body": {"metric": True},
    })
    with model_config_context({
        "extraction": {"extra_params": {
            "vendor_option": "request",
            "request_only": "request",
            "temperature": 0.3,
            "extra_body": {"request": True},
        }},
    }):
        assert await invoke("file-1", field) == "ok"
    assert payloads[0]["vendor_option"] == "metric"
    assert payloads[0]["global_only"] == "global"
    assert payloads[0]["request_only"] == "request"
    assert payloads[0]["temperature"] == 0.8
    assert payloads[0]["extra_body"] == {"metric": True}


async def test_field_extra_params_stream_context_is_isolated():
    @with_field_extra_params("extraction")
    async def debug_stream(file_id, field):
        yield dict(metric_extra_params("extraction"))

    results = [item async for item in debug_stream(
        "file-1", SimpleNamespace(extra_params={"seed": 13})
    )]
    assert results == [{"seed": 13}]
    assert metric_extra_params("extraction") == {}


async def test_vl_field_extra_params_override_global_and_replace_extra_body(monkeypatch):
    cfg = AppConfig()
    cfg.vl_model.base_url = "http://localhost:8000/v1"
    cfg.vl_model.model = "vl-model"
    cfg.vl_model.extra_params = {
        "top_k": 2,
        "global_only": True,
        "extra_body": {"global": True},
    }
    monkeypatch.setattr(vl_client, "get_config", lambda: cfg)
    payloads = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, json, **kwargs):
            payloads.append(json)
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"choices": [{"message": {"content": "ok"}}]},
            )

    monkeypatch.setattr(vl_client, "get_model_client", lambda: Client())
    @with_field_extra_params("extraction")
    async def invoke(file_id, field):
        await vl_client.vl_chat([{"role": "user", "content": "prompt"}])

    with model_config_context({"vl_model": {"extra_params": {
        "top_k": 5,
        "request_only": True,
        "extra_body": {"request": True},
    }}}):
        await invoke("file-1", SimpleNamespace(extra_params={
            "top_k": 9, "extra_body": {"metric": True}
        }))

    assert payloads[0]["top_k"] == 9
    assert payloads[0]["global_only"] is True
    assert payloads[0]["request_only"] is True
    assert payloads[0]["extra_body"] == {"metric": True}


async def test_analysis_judge_and_custom_forward_rule_extra_params(monkeypatch):
    calls = []
    responses = iter([
        '{"result": "true", "reason": "ok"}',
        '{"value": "done", "reason": "ok"}',
    ])

    async def fake_chat_completion(prompt, **kwargs):
        calls.append(kwargs)
        return next(responses)

    monkeypatch.setattr(analysis_service, "chat_completion", fake_chat_completion)
    await analysis_service.execute_judge(
        "判断结果", extra_params={"seed": 11}
    )
    await analysis_service.execute_custom(
        "生成结果", extra_params={"seed": 12}
    )
    assert [call["extra_params"] for call in calls] == [
        {"seed": 11}, {"seed": 12},
    ]
