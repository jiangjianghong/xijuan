import json
import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from service.extraction_snapshot import FileExtractionSnapshot, TableRow
from utils.config import AgentConfig
from xijuan_agent import agent
from xijuan_agent.context import compact_messages, estimate_tokens, sanitize_history
from xijuan_agent.skills import LoadedSkill, SkillMetadata
from xijuan_agent.tools import (
    AgentFileContext,
    AgentToolContext,
    TOOL_DEFINITIONS,
    ToolOutput,
    _parse_page_selection,
    execute_tool,
    limit_tool_output,
)


def _snapshot(content="", *, tables=(), pages=None):
    return FileExtractionSnapshot(
        file_id="file-1",
        type_id="default",
        content=content,
        page_mapping=[],
        page_contents=pages or {},
        tables=tuple(tables),
        chunks=(),
    )


def _loaded_skill(name, allowed_tools, body):
    return LoadedSkill(
        metadata=SkillMetadata(name, f"{name} research instructions"),
        body=body,
        allowed_tools=tuple(allowed_tools),
        content_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
    )


def _patch_test_estimates(monkeypatch):
    import xijuan_agent.context as agent_context

    def estimate(messages, _encoding_name=None):
        return len(json.dumps(messages, ensure_ascii=False, default=str))

    monkeypatch.setattr(agent, "estimate_tokens", estimate)
    monkeypatch.setattr(agent_context, "estimate_tokens", estimate)


def _patch_stream_dependencies(monkeypatch, config):
    import model.database
    from service import extraction_snapshot

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(
                file_id="file-1", file_name="合同.pdf", type_id="default", input_params={},
            ))

    async def load_snapshot(*_args, **_kwargs):
        return _snapshot()

    monkeypatch.setattr(model.database, "get_session_factory", lambda: lambda: FakeSession())
    monkeypatch.setattr(extraction_snapshot, "load_extraction_snapshot", load_snapshot)
    monkeypatch.setattr(agent, "get_config", lambda: SimpleNamespace(agent=config))
    monkeypatch.setattr(agent, "limit_tool_output", lambda output, *_args, **_kwargs: output)
    _patch_test_estimates(monkeypatch)


def test_tool_catalog_has_split_section_and_table_workflows():
    tools = {item["function"]["name"]: item["function"] for item in TOOL_DEFINITIONS}

    assert {"list_sections", "read_section", "list_tables", "read_table", "pdf_reader"} <= tools.keys()
    for name in ("search_context", "list_sections", "search_rule", "search_chunk_db", "search_bm25", "search_vector_db", "search_page", "list_tables"):
        assert "file_ids" in tools[name]["parameters"]["required"]
    assert "file_id" in tools["read_section"]["parameters"]["required"]
    assert "file_id" in tools["read_table"]["parameters"]["required"]
    assert "file_id" in tools["pdf_reader"]["parameters"]["required"]
    assert "section_index" in tools["read_section"]["parameters"]["required"]
    assert "table_index" in tools["read_table"]["parameters"]["required"]
    assert "最多 8 页" in tools["pdf_reader"]["description"]
    assert "不执行 exact/fuzzy/contains/LLM" in tools["read_table"]["description"]


def test_parse_page_selection_validates_and_expands_ranges():
    assert _parse_page_selection("2-4", [1, 2, 3, 4, 6]) == [2, 3, 4]
    assert _parse_page_selection("all", [1, 3, 7]) == [1, 3, 7]
    with pytest.raises(ValueError):
        _parse_page_selection("4-2", [1, 2, 3, 4])
    with pytest.raises(ValueError):
        _parse_page_selection("2,4", [1, 2, 3, 4])


def test_agent_config_defaults_to_twenty_five_rounds_and_caps_at_one_hundred():
    assert AgentConfig().max_rounds == 25
    assert AgentConfig().context_max_tokens == 24000
    assert AgentConfig().context_compress_threshold == 20000
    assert AgentConfig().context_recent_tool_rounds == 4
    assert AgentConfig().tool_result_max_chars == 20000
    with pytest.raises(ValueError):
        AgentConfig(max_rounds=101)
    with pytest.raises(ValueError):
        AgentConfig(context_max_tokens=4000, context_compress_threshold=5000)
    AgentConfig(context_max_tokens=1_000_000, context_compress_threshold=1_000_000)
    with pytest.raises(ValueError):
        AgentConfig(context_max_tokens=1_000_001, context_compress_threshold=18_000)
    with pytest.raises(ValueError):
        AgentConfig(context_max_tokens=1_000_000, context_compress_threshold=1_000_001)
    with pytest.raises(ValueError):
        AgentConfig(tool_result_max_chars=999)
    with pytest.raises(ValueError):
        AgentConfig(tool_result_max_chars=200001)


def test_agent_extra_params_are_merged_and_cannot_replace_request_structure():
    config = AgentConfig(extra_params={"enable_thinking": True, "thinking_budget": 4096})
    schemas = agent._tool_schemas([], agent.discover_skills())
    payload = agent._request_payload([{"role": "user", "content": "分析"}], config, schemas)

    assert payload["enable_thinking"] is True
    assert payload["thinking_budget"] == 4096
    assert payload["messages"] == [{"role": "user", "content": "分析"}]
    assert payload["stream"] is True
    with pytest.raises(ValueError):
        AgentConfig(extra_params={"messages": []})


def test_request_payload_merges_multiple_and_mid_system_messages_to_front():
    config = AgentConfig()
    original = [
        {"role": "system", "content": "主系统指令"},
        {"role": "system", "content": "Skill 正文"},
        {"role": "system", "content": "[xijuan_agent_memory]\n证据台账"},
        {"role": "user", "content": "问题一", "_agent_tool_round": 1},
        {"role": "system", "content": "意外位于中间的系统提示"},
        {"role": "assistant", "content": "回答一"},
    ]
    payload = agent._request_payload(original, config, [])
    sent = payload["messages"]

    # 只保留唯一一条 system 且位于索引 0，按原序合并，非 system 消息保序且剥离内部字段
    assert [m["role"] for m in sent] == ["system", "user", "assistant"]
    assert sent[0]["content"] == "主系统指令\n\nSkill 正文\n\n[xijuan_agent_memory]\n证据台账\n\n意外位于中间的系统提示"
    assert sent[1] == {"role": "user", "content": "问题一"}
    assert sent[2] == {"role": "assistant", "content": "回答一"}
    # 不原地修改输入列表
    assert len(original) == 6 and original[1]["role"] == "system"


def test_agent_stream_route_is_registered():
    from scripts.gen_openapi import build_app

    schema = build_app().openapi()
    operation = schema["paths"]["/agent/stream"]["post"]
    assert "text/event-stream" in operation["responses"]["200"]["content"]
    assert "/agent/files" in schema["paths"]


def test_agent_request_accepts_only_server_owned_continuation_fields():
    from xijuan_agent.router import AgentRunRequest

    assert AgentRunRequest(file_ids=["a", "b", "a"], question="问题").file_ids == ["a", "b"]
    request = AgentRunRequest(
        file_ids=["a"], question="问题", conversation_id="  123E4567-E89B-12D3-A456-426614174000  ",
    )
    assert request.conversation_id == "123e4567-e89b-12d3-a456-426614174000"
    assert set(request.model_dump()) == {"file_ids", "question", "conversation_id", "reasoning_effort"}
    assert request.reasoning_effort is None
    for effort in ("none", "low", "medium", "high"):
        assert AgentRunRequest(file_ids=["a"], question="问题", reasoning_effort=effort).reasoning_effort == effort
    with pytest.raises(ValueError):
        AgentRunRequest(file_ids=["a"], question="问题", reasoning_effort="extreme")
    with pytest.raises(ValueError):
        AgentRunRequest(file_ids=["a"], question="问题", history=[])
    with pytest.raises(ValueError):
        AgentRunRequest(file_id="legacy", question="问题")
    with pytest.raises(ValueError):
        AgentRunRequest(question="缺文件")


@pytest.mark.asyncio
async def test_section_and_table_tools_list_then_read_by_index():
    snapshot = _snapshot(
        "# 1 总则\n正文\n## 1.1 范围\n适用范围\n# 2 附则\n结束",
        tables=(TableRow(0, "费用表", "<table><tr><td>100</td></tr></table>", 0, 20, "2"),),
    )
    context = AgentToolContext(file_id="file-1", snapshot=snapshot)

    sections = json.loads((await execute_tool("list_sections", {"file_ids": ["file-1"]}, context)).content)
    assert [item["title"] for item in sections] == ["总则", "范围", "附则"]
    assert sections[1]["level"] > sections[0]["level"]

    section = json.loads((await execute_tool("read_section", {"file_id": "file-1", "section_index": 0}, context)).content)
    assert "适用范围" in section["content"]

    tables = json.loads((await execute_tool("list_tables", {"file_ids": ["file-1"]}, context)).content)
    assert tables == [{"table_index": 0, "table_name": "费用表", "page_num": "2"}]
    table = json.loads((await execute_tool("read_table", {"file_id": "file-1", "table_index": 0}, context)).content)
    assert "100" in table["table_content"]


@pytest.mark.asyncio
async def test_multi_file_tools_merge_sources_and_keep_file_boundaries():
    from xijuan_agent.tools import AgentFileContext

    first = _snapshot("# 1 付款\n合同一约定付款期限为三十天。")
    second = FileExtractionSnapshot(
        file_id="file-2", type_id="default", content="# 1 付款\n合同二约定付款期限为四十五天。",
        page_mapping=[], page_contents={}, tables=(), chunks=(),
    )
    context = AgentToolContext(files={
        "file-1": AgentFileContext("file-1", "合同一.pdf", first),
        "file-2": AgentFileContext("file-2", "合同二.pdf", second),
    })

    found = json.loads((await execute_tool("search_context", {"file_ids": ["file-1", "file-2"], "keywords": ["付款期限"]}, context)).content)
    assert {row["file_id"] for row in found} == {"file-1", "file-2"}
    assert {row["file_name"] for row in found} == {"合同一.pdf", "合同二.pdf"}
    selected = json.loads((await execute_tool("search_context", {"file_ids": ["file-2"], "keywords": ["付款期限"]}, context)).content)
    assert {row["file_id"] for row in selected} == {"file-2"}

    sections = json.loads((await execute_tool("list_sections", {"file_ids": ["file-1", "file-2"]}, context)).content)
    assert {row["file_id"] for row in sections} == {"file-1", "file-2"}
    section = json.loads((await execute_tool("read_section", {"file_id": "file-2", "section_index": 0}, context)).content)
    assert section["file_name"] == "合同二.pdf"
    assert "四十五天" in section["content"]

    with pytest.raises(ValueError, match="不在当前消息引用范围"):
        await execute_tool("read_section", {"file_id": "outside", "section_index": 0}, context)

    with pytest.raises(ValueError, match="不在当前消息引用范围"):
        await execute_tool("list_sections", {"file_ids": ["outside"]}, context)
    with pytest.raises(ValueError, match="必须在参数中提供非空 file_ids"):
        await execute_tool("list_tables", {}, context)


@pytest.mark.asyncio
async def test_context_window_summarizes_old_tool_groups_and_keeps_recent_group():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "old", "function": {"name": "search_context", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "old", "content": "OLD_EVIDENCE " + "x" * 500},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "新问题"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "new", "function": {"name": "search_rule", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "new", "content": "NEW_EVIDENCE " + "y" * 500},
        {"role": "assistant", "content": "新回答"},
        {"role": "user", "content": "当前问题"},
    ]
    summaries = []

    async def summarize(text):
        summaries.append(text)
        return "已记录早期付款证据"

    result, changed, tokens = await compact_messages(
        messages, threshold_tokens=100, max_tokens=4000, recent_tool_rounds=1, summarize=summarize,
    )

    assert changed
    assert tokens <= 4000
    assert summaries and "OLD_EVIDENCE" in summaries[0]
    assert "OLD_EVIDENCE" not in json.dumps(result, ensure_ascii=False)
    assert any("NEW_EVIDENCE" in str(item.get("content")) for item in result)
    assert any(str(item.get("content", "")).startswith("[xijuan_agent_memory]") for item in result)


def test_history_trimming_preserves_complete_turn_boundaries_and_estimates_images_without_base64():
    history = [
        {"role": "user", "content": "第一轮"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "结果"},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "第二轮"},
        {"role": "assistant", "content": "答复"},
    ]
    trimmed = sanitize_history(history, max_messages=4)
    assert [item["role"] for item in trimmed] == ["user", "assistant"]
    assert trimmed[0]["content"] == "第二轮"

    with_image = [{"role": "user", "content": [
        {"type": "text", "text": "图片"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 100_000}},
    ]}]
    assert estimate_tokens(with_image) < 2000

    long_tool_history = [{"role": "tool", "tool_call_id": "large", "content": "字" * 90000}]
    assert sanitize_history(long_tool_history) == long_tool_history


@pytest.mark.asyncio
async def test_pdf_reader_rejects_more_than_eight_pages_before_file_access():
    context = AgentToolContext(file_id="missing", snapshot=_snapshot())

    with pytest.raises(ValueError, match="最多读取 8 页"):
        await execute_tool("pdf_reader", {"file_id": "missing", "start_page": 1, "end_page": 9}, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [4000, 20000, 35000])
async def test_tool_text_limit_is_configurable_and_preserves_json_and_sources(limit):
    snapshot = _snapshot(
        "# 1 长章节\n" + '正文含"引号"和换行\n' * 6000,
        tables=(TableRow(0, "长表格", '<table><td title="金额">100</td></table>' * 4000, 0, 20, "2"),),
    )
    context = AgentToolContext(
        files={"file-1": AgentFileContext("file-1", "文档.pdf", snapshot)},
        tool_result_max_chars=limit,
    )
    for tool, args, key in (
        ("read_section", {"file_id": "file-1", "section_index": 0}, "content"),
        ("read_table", {"file_id": "file-1", "table_index": 0}, "table_content"),
    ):
        output = (await execute_tool(tool, args, context)).content
        result = json.loads(output)
        assert len(output) <= limit
        assert len(output) > limit - 30
        assert result["truncated"] is True
        assert result["file_id"] == "file-1" and result["file_name"] == "文档.pdf"
        assert len(result[key]) > 1000
        assert "preview" not in result


@pytest.mark.asyncio
async def test_page_text_defaults_to_settings_instead_of_twelve_thousand_chars():
    snapshot = _snapshot(pages={1: "正文" * 7400 + "页尾标记"})
    context = AgentToolContext(file_id="file-1", snapshot=snapshot)
    output = (await execute_tool("search_page", {"file_ids": ["file-1"], "page_range": "1"}, context)).content
    assert "页尾标记" in output and len(output) < 20000
    assert json.loads(output)["truncated"] is False
    context.tool_result_max_chars = 35000
    context.snapshot.page_contents[1] = "正文" * 13000 + "较大预算页尾"
    output = (await execute_tool("search_page", {"file_ids": ["file-1"], "page_range": "1"}, context)).content
    assert "较大预算页尾" in output and 20000 < len(output) < 35000


def test_request_budget_accounts_for_tool_schemas_and_output_overrides(monkeypatch):
    _patch_test_estimates(monkeypatch)
    config = AgentConfig(max_tokens=4096, extra_params={"max_completion_tokens": 6000})
    schemas = agent._tool_schemas([], agent.discover_skills())
    assert agent._request_overhead(config, []) == 6000
    assert agent._request_overhead(config, schemas) > 6000


def test_tool_schema_payload_keeps_current_round_authoritative():
    config = AgentConfig(extra_params={
        "tools": [{"type": "function", "function": {"name": "forged_tool"}}],
        "tool_choice": "none",
    })
    schemas = agent._tool_schemas([], agent.discover_skills())

    payload = agent._request_payload([], config, schemas)
    assert payload["tools"] == schemas
    assert payload["tool_choice"] == "auto"

    payload_without_tools = agent._request_payload([], config, [])
    assert "tools" not in payload_without_tools
    assert "tool_choice" not in payload_without_tools


def test_initial_tool_schema_exposes_only_activation_and_shared_tools():
    from xijuan_agent import tools

    schemas = agent._tool_schemas(
        [], [SkillMetadata("document-research", "检索引用 PDF 中的证据。")]
    )
    names = [item["function"]["name"] for item in schemas]
    shared_names = tools.SHARED_TOOL_NAMES
    registered_names = set(tools.TOOL_DEFINITIONS_BY_NAME)

    assert shared_names == {"web_search", "pdf_reader", "calculator"}
    assert registered_names == {item["function"]["name"] for item in TOOL_DEFINITIONS}
    assert set(names) == {"activate_skill", *shared_names}
    assert not (set(names) & (registered_names - shared_names))


def test_initial_tool_schema_omits_activation_when_skill_catalog_is_empty():
    from xijuan_agent import tools

    schemas = agent._tool_schemas([], [])
    names = {item["function"]["name"] for item in schemas}

    assert names == tools.SHARED_TOOL_NAMES


def test_request_overhead_counts_the_exact_tool_schemas_sent(monkeypatch):
    _patch_test_estimates(monkeypatch)
    config = AgentConfig(max_tokens=128)
    schemas = agent._tool_schemas([], agent.discover_skills())
    payload = agent._request_payload([], config, schemas)

    assert payload["tools"] == schemas
    assert agent._request_overhead(config, schemas) == (
        config.max_tokens + agent.estimate_tokens([{"role": "system", "content": schemas}])
    )


@pytest.mark.asyncio
async def test_skill_activation_accumulates_allowlists_and_snapshots(monkeypatch):
    first = _loaded_skill("first-skill", ["search_context"], "先查找核心证据。")
    second = _loaded_skill("second-skill", ["list_tables"], "再核对相关表格。")
    metadata = [first.metadata, second.metadata]
    config = AgentConfig(max_rounds=4)
    _patch_stream_dependencies(monkeypatch, config)
    monkeypatch.setattr(agent, "discover_skills", lambda: metadata)
    monkeypatch.setattr(
        agent, "load_skill",
        lambda name: {first.metadata.name: first, second.metadata.name: second}[name],
    )

    requests = []
    execute_calls = []
    responses = {
        1: ("activate_skill", '{"name":"first-skill"}'),
        2: ("activate_skill", '{"name":"second-skill"}'),
        3: ("search_context", '{"file_ids":["file-1"],"keywords":["付款"]}'),
    }

    async def fake_turn(messages, turn_config, *, round_number, tool_schemas):
        names = [schema["function"]["name"] for schema in tool_schemas]
        requests.append((names, [message.copy() for message in messages]))
        payload = agent._request_payload(messages, turn_config, tool_schemas)
        assert payload["tools"] == tool_schemas
        assert agent.estimate_tokens(messages) + agent._request_overhead(turn_config, tool_schemas) <= config.context_max_tokens
        response = responses.get(round_number)
        if response:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call-{round_number}",
                "function": {"name": response[0], "arguments": response[1]},
            }]}
        else:
            message = {"role": "assistant", "content": "已核对证据。"}
        yield {"type": "turn_complete", "message": message}

    async def fake_execute(name, _args, _context):
        execute_calls.append(name)
        return ToolOutput("检索结果")

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "付款条件是什么？", [], []
    )]

    assert set(requests[0][0]) == {"activate_skill", "web_search", "pdf_reader", "calculator"}
    assert set(requests[1][0]) == {"activate_skill", "web_search", "pdf_reader", "calculator", "search_context"}
    assert set(requests[2][0]) == {
        "activate_skill", "web_search", "pdf_reader", "calculator", "search_context", "list_tables",
    }
    assert execute_calls == ["search_context"]
    snapshots = [event["skill"] for event in events if event["type"] == "skill_activated"]
    assert snapshots == [
        {"name": skill.metadata.name, "description": skill.metadata.description,
         "body": skill.body, "allowed_tools": list(skill.allowed_tools),
         "content_hash": skill.content_hash}
        for skill in (first, second)
    ]
    assert any("不可信" in str(message.get("content")) for _, messages in requests for message in messages)
    state = next(event for event in events if event["type"] == "history_state")
    assert state["enabled_skills"] == snapshots


@pytest.mark.asyncio
async def test_inactive_skill_retrieval_tool_call_is_rejected_before_execution(monkeypatch):
    config = AgentConfig(max_rounds=2)
    _patch_stream_dependencies(monkeypatch, config)
    execute_calls = []
    turn = 0

    async def fake_turn(_messages, _config, *, round_number, tool_schemas):
        nonlocal turn
        turn += 1
        if turn == 1:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "forged", "function": {
                    "name": "search_context",
                    "arguments": '{"file_ids":["file-1"],"keywords":["付款"]}',
                },
            }]}
        else:
            message = {"role": "assistant", "content": "不能执行未激活工具。"}
        yield {"type": "turn_complete", "message": message}

    async def fake_execute(*args):
        execute_calls.append(args)
        return ToolOutput("不应执行")

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "查找付款依据。", [], []
    )]

    assert execute_calls == []
    rejected = next(event for event in events if event["type"] == "tool_result")
    assert rejected["name"] == "search_context"
    assert json.loads(rejected["content"])["error"]


@pytest.mark.asyncio
async def test_failed_turn_emits_partial_model_state_with_completed_tool_evidence(monkeypatch):
    skill = _loaded_skill("research-skill", ["search_context"], "检索文档中的证据。")
    config = AgentConfig(max_rounds=3)
    _patch_stream_dependencies(monkeypatch, config)
    monkeypatch.setattr(agent, "discover_skills", lambda: [skill.metadata])
    round_number = 0

    async def fake_turn(_messages, _config, *, round_number, tool_schemas):
        if round_number == 1:
            yield {"type": "turn_complete", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": "call-search",
                    "function": {
                        "name": "search_context",
                        "arguments": '{"file_ids":["file-1"],"keywords":["付款"]}',
                    },
                }],
            }}
        else:
            yield {"type": "turn_error", "message": "模型连接失败"}

    async def fake_execute(_name, _args, _context):
        return ToolOutput("已检索到付款期限为 30 日的证据")

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "付款期限是什么？", [], [skill],
    )]

    state_index = next(index for index, event in enumerate(events) if event["type"] == "history_state")
    error_index = next(index for index, event in enumerate(events) if event["type"] == "error")
    state = events[state_index]
    assert state_index < error_index
    assert any(
        message.get("role") == "tool"
        and "付款期限为 30 日" in message.get("content", "")
        for message in state["messages"]
    )
    assert state["enabled_skills"][0]["name"] == "research-skill"


@pytest.mark.asyncio
async def test_iteration_limit_history_keeps_assistant_tool_call_before_error_replies(monkeypatch):
    config = AgentConfig(max_rounds=1)
    _patch_stream_dependencies(monkeypatch, config)

    async def fake_turn(_messages, _config, *, round_number, tool_schemas):
        call_id = "call-first" if round_number == 1 else "call-at-limit"
        yield {"type": "turn_complete", "message": {
            "role": "assistant", "content": None, "tool_calls": [{
                "id": call_id,
                "function": {
                    "name": "web_search",
                    "arguments": '{"query":"contract terms"}',
                },
            }],
        }}

    async def fake_execute(_name, _args, _context):
        return ToolOutput("已检索到付款证据")

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "Find the contract terms.", [], [],
    )]
    state = next(event for event in events if event["type"] == "history_state")
    messages = state["messages"]
    limit_call_index = next((
        index for index, message in enumerate(messages)
        if any(call.get("id") == "call-at-limit" for call in message.get("tool_calls", []))
    ), None)
    assert limit_call_index is not None, events
    assert messages[limit_call_index + 1]["role"] == "tool"
    assert messages[limit_call_index + 1]["tool_call_id"] == "call-at-limit"
    assistant_call_ids = {
        call["id"] for message in messages
        for call in message.get("tool_calls", [])
    }
    tool_reply_ids = {
        message["tool_call_id"] for message in messages if message.get("role") == "tool"
    }
    assert assistant_call_ids == tool_reply_ids


def test_error_and_pdf_text_outputs_obey_the_same_final_character_limit():
    error = ToolOutput(json.dumps({"error": "\n" * 1000}, ensure_ascii=False))
    limited = limit_tool_output(error, 1000)
    assert len(limited.content) <= 1000
    assert json.loads(limited.content)["error"]
    assert json.loads(limited.content)["truncated"] is True
    images = ({"page": 1, "data_url": "data:image/jpeg;base64,AA"},)
    pdf = limit_tool_output(ToolOutput("PDF 页图说明" * 1000, images), 1000)
    assert len(pdf.content) <= 1000
    assert pdf.images == images


@pytest.mark.parametrize("text", ['"' * 15000, '\\\n' * 10000], ids=["quotes", "backslashes-and-newlines"])
def test_summary_input_budget_counts_json_escaping(text):
    config = AgentConfig(max_tokens=1600, context_max_tokens=8000, context_compress_threshold=6000)
    messages = [{"role": "system", "content": "摘要指令"}, {"role": "user", "content": text}]
    agent._fit_summary_input(messages, config)
    assert estimate_tokens(messages) + agent._request_overhead(config, []) <= config.context_max_tokens
    assert "因摘要输入预算省略" in messages[-1]["content"]


@pytest.mark.asyncio
async def test_vector_tool_uses_ann_without_caching_matrix(monkeypatch):
    from xijuan_agent import tools

    ann_calls = []

    async def fake_search_ann(file_id, config, *, parents, candidate_only=False):
        ann_calls.append((file_id, config, set(parents.keys()), candidate_only))
        return [{"chunk_id": "chunk-1", "score": 0.9}]

    monkeypatch.setattr(tools, "search_vector_db_ann", fake_search_ann)
    context = AgentToolContext(file_id="file-1", snapshot=_snapshot())

    assert not hasattr(context, "vector_index")
    assert not hasattr(context.get_file("file-1"), "vector_index")

    await execute_tool("search_vector_db", {"file_ids": ["file-1"], "query_text": "付款"}, context)
    await execute_tool("search_vector_db", {"file_ids": ["file-1"], "query_text": "期限"}, context)

    assert len(ann_calls) == 2
    assert ann_calls[0][0] == "file-1"
    assert ann_calls[0][1]["query_text"] == "付款"
    assert ann_calls[1][1]["query_text"] == "期限"


@pytest.mark.asyncio
async def test_stream_agent_places_pdf_images_after_all_tool_replies(monkeypatch):
    import model.database
    from service import extraction_snapshot

    file_row = SimpleNamespace(
        file_id="file-1", file_name="合同.pdf", type_id="default", input_params={},
    )

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: file_row)

    monkeypatch.setattr(model.database, "get_session_factory", lambda: lambda: FakeSession())

    async def load_snapshot(*_args, **_kwargs):
        return _snapshot()

    monkeypatch.setattr(extraction_snapshot, "load_extraction_snapshot", load_snapshot)
    monkeypatch.setattr(agent, "get_config", lambda: SimpleNamespace(agent=AgentConfig(max_rounds=2)))

    tool_calls = [
        {"id": "call_pdf", "type": "function", "function": {"name": "pdf_reader", "arguments": "{\"file_id\":\"file-1\",\"start_page\":1,\"end_page\":1}"}},
        {"id": "call_search", "type": "function", "function": {"name": "search_context", "arguments": "{\"file_ids\":[\"file-1\"],\"keywords\":[\"付款\"]}"}},
    ]
    captured_messages = []
    first_turn = True

    async def fake_turn(messages, _config, *, round_number, tool_schemas):
        nonlocal first_turn
        if first_turn:
            first_turn = False
            yield {"type": "turn_complete", "round": round_number, "message": {"role": "assistant", "content": None, "tool_calls": tool_calls}}
        else:
            captured_messages.extend(messages)
            yield {"type": "turn_complete", "round": round_number, "message": {"role": "assistant", "content": "回答"}}

    async def fake_execute(name, _args, _context):
        if name == "pdf_reader":
            return ToolOutput("page attached", ({"page": 1, "mime_type": "image/jpeg", "data_url": "data:image/jpeg;base64,AA"},))
        return ToolOutput("search result")

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)
    from xijuan_agent.skills import load_skill
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "金额是什么？", [], [load_skill("document-research")]
    )]

    roles = [message["role"] for message in captured_messages]
    assert roles == ["system", "system", "user", "assistant", "tool", "tool", "user"]
    assert [message["tool_call_id"] for message in captured_messages if message["role"] == "tool"] == ["call_pdf", "call_search"]
    assert any(event["type"] == "tool_result" and event["images"] for event in events)
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_final_synthesis_waits_for_summary_and_respects_budget(monkeypatch):
    import model.database
    from service import extraction_snapshot

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(
                file_id="file-1", file_name="合同.pdf", type_id="default", input_params={},
            ))

    async def load_snapshot(*_args, **_kwargs):
        return _snapshot()

    config = AgentConfig(max_rounds=1, max_tokens=200, context_max_tokens=8000, context_compress_threshold=6000)
    monkeypatch.setattr(model.database, "get_session_factory", lambda: lambda: FakeSession())
    monkeypatch.setattr(extraction_snapshot, "load_extraction_snapshot", load_snapshot)
    monkeypatch.setattr(agent, "get_config", lambda: SimpleNamespace(agent=config))
    requested = []

    async def fake_turn(messages, turn_config, *, round_number, tool_schemas):
        assert estimate_tokens(messages) + agent._request_overhead(turn_config, tool_schemas) <= config.context_max_tokens
        requested.append((round_number, bool(tool_schemas)))
        if round_number == 0:
            yield {"type": "token", "text": "已记录关键金额与来源"}
            return
        if tool_schemas:
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "long_result", "function": {"name": "read_table", "arguments": '{"file_id":"file-1","table_index":0}'}},
            ]}
        else:
            assert any(str(message.get("content", "")).startswith("[xijuan_agent_memory]") for message in messages)
            message = {"role": "assistant", "content": "最终回答"}
        yield {"type": "turn_complete", "message": message}

    async def execute(_name, _args, context):
        assert context.tool_result_max_chars == 20000
        return ToolOutput("证据" * 9900)

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", execute)
    from xijuan_agent.skills import load_skill
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "金额是什么？", [], [load_skill("document-research")]
    )]
    assert events[-1]["type"] == "done"
    assert any(event.get("state") == "waiting" for event in events)
    assert requested == [(1, True), (0, False), (2, False)]


@pytest.mark.asyncio
async def test_stream_turn_emits_text_and_reconstructs_tool_calls(monkeypatch):
    chunks = [
        {"choices": [{"delta": {"reasoning_content": "先查找付款依据。"}}]},
        {"choices": [{"delta": {"content": "正在检索"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "search_context", "arguments": "{\"file_ids\":[\"file-1\"],\"keywords\":[\"付款\"]}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"total_tokens": 12}},
    ]

    class FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for chunk in chunks:
                yield "data: " + json.dumps(chunk)
            yield "data: [DONE]"

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def stream(self, *_args, **_kwargs):
            return FakeResponse()

    class DummyLimiter:
        @asynccontextmanager
        async def context(self, _metadata):
            yield

    monkeypatch.setattr(agent.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(agent, "get_limiter", lambda *_args, **_kwargs: DummyLimiter())
    config = AgentConfig(base_url="https://model.example/v1", model="agent", retry_count=1)
    schemas = agent._tool_schemas([], agent.discover_skills())
    events = [event async for event in agent._stream_turn([], config, round_number=1, tool_schemas=schemas)]

    assert [event["type"] for event in events if event["type"] == "token"] == ["token"]
    assert [event["text"] for event in events if event["type"] == "thinking"] == ["先查找付款依据。"]
    complete = events[-1]
    assert complete["type"] == "turn_complete"
    assert complete["message"]["content"] == "正在检索"
    assert complete["message"]["reasoning_content"] == "先查找付款依据。"
    call = complete["message"]["tool_calls"][0]
    assert call["function"]["name"] == "search_context"
    assert json.loads(call["function"]["arguments"]) == {"file_ids": ["file-1"], "keywords": ["付款"]}
    assert complete["usage"]["total_tokens"] == 12


@pytest.mark.asyncio
async def test_calculator_tool_evaluates_decimal_and_math_functions():
    context = AgentToolContext()

    exact = json.loads((await execute_tool("calculator", {"expression": "0.1 + 0.2"}, context)).content)
    assert exact["result"] == "0.3"
    assert exact["numeric"] == 0.3

    fullwidth = json.loads(
        (await execute_tool("calculator", {"expression": "（1250000 − 980000） ÷ 980000 × 100", "precision": 2}, context)).content
    )
    assert fullwidth["result"] == "27.55"
    assert fullwidth["precision"] == 2
    assert fullwidth["exact_result"].startswith("27.551020408")

    aggregated = json.loads(
        (await execute_tool("calculator", {"expression": "sum(10.1, 20.2, 30.3) + avg([10, 20, 30])"}, context)).content
    )
    assert aggregated["result"] == "80.6"

    funcs = json.loads(
        (await execute_tool("calculator", {"expression": "round(sqrt(2) ** 2 + abs(-3.5) + floor(2.9) + ceil(2.1) + min(4, 1) + max(2, 5), 2)"}, context)).content
    )
    assert funcs["result"] == "16.5"

    sci = json.loads(
        (await execute_tool("calculator", {"expression": "log10(1000) + ln(e) + sin(0) + cos(0)", "precision": 4}, context)).content
    )
    assert sci["result"] == "5.0000"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"expression": ""},
        {"expression": "1 / 0"},
        {"expression": "10 // 0"},
        {"expression": "10 % 0"},
        {"expression": "1,234 + 5"},
        {"expression": "2 ^ 3"},
        {"expression": "2 ** 1001"},
        {"expression": "(-4) ** 0.5"},
        {"expression": "sqrt(-1)"},
        {"expression": "__import__('os').system('echo 1')"},
        {"expression": "(1).__class__"},
        {"expression": "round(1.23, ndigits=1)"},
        {"expression": "1 + 2", "precision": -1},
        {"expression": "1 + 2", "precision": 13},
        {"expression": "1 + 2", "precision": True},
    ],
)
async def test_calculator_tool_rejects_unsafe_and_invalid_expressions(args):
    context = AgentToolContext()
    with pytest.raises(ValueError):
        await execute_tool("calculator", args, context)


@pytest.mark.asyncio
async def test_stream_agent_allows_calculator_without_activating_any_skill(monkeypatch):
    config = AgentConfig(max_rounds=3)
    _patch_stream_dependencies(monkeypatch, config)

    turn = 0

    async def fake_turn(_messages, _turn_config, *, round_number, tool_schemas):
        nonlocal turn
        turn += 1
        names = {schema["function"]["name"] for schema in tool_schemas}
        assert "calculator" in names
        assert "search_context" not in names
        if turn == 1:
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_calc",
                        "type": "function",
                        "function": {
                            "name": "calculator",
                            "arguments": '{"expression": "(120.45 + 79.55) * 0.13", "precision": 2}',
                        },
                    }],
                },
            }
        else:
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": "税额为 26.00。"},
            }

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    events = [
        json.loads(item.split("\n", 1)[0][6:])
        async for item in agent.stream_agent(["file-1"], "计算税额", [], [])
    ]

    tool_result = next(event for event in events if event["type"] == "tool_result")
    assert tool_result["name"] == "calculator"
    payload = json.loads(tool_result["content"])
    assert payload["result"] == "26.00"
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_read_table_compacts_simple_html_to_markdown_and_preserves_merged_cells():
    simple_html = (
        '<table border="1" style="width:100%">'
        '<tr><th colspan="1" rowspan="1" align="left">项目</th><th colspan="1">2024年</th></tr>'
        '<tr><td colspan="1" rowspan="1">营业收入</td><td class="num">1,250,000</td></tr>'
        '</table>'
    )
    merged_html = (
        '<table border="1" style="width:100%">\n'
        '  <tr><th colspan="2" rowspan="1" style="text-align:center">财务汇总</th></tr>\n'
        '  <tr><td colspan="1">营收</td><td rowspan="2" class="v">100万</td></tr>\n'
        '</table>'
    )
    snapshot = _snapshot(
        tables=(
            TableRow(0, "利润表", simple_html, 0, 50, "10"),
            TableRow(1, "合并表", merged_html, 51, 120, "11"),
        ),
    )
    context = AgentToolContext(file_id="file-1", snapshot=snapshot)

    simple_out = json.loads((await execute_tool("read_table", {"file_id": "file-1", "table_index": 0}, context)).content)
    assert simple_out["table_content"] == "|项目|2024年|\n|---|---|\n|营业收入|1,250,000|"
    assert len(simple_out["table_content"]) < len(simple_html) // 2

    merged_out = json.loads((await execute_tool("read_table", {"file_id": "file-1", "table_index": 1}, context)).content)
    assert 'colspan="2"' in merged_out["table_content"]
    assert 'rowspan="2"' in merged_out["table_content"]
    assert 'style=' not in merged_out["table_content"]
    assert 'colspan="1"' not in merged_out["table_content"]
    assert 'rowspan="1"' not in merged_out["table_content"]


@pytest.mark.asyncio
async def test_skill_activation_appends_via_tool_result_without_mutating_prefix_and_folds_on_export(monkeypatch):
    skill = _loaded_skill("first-skill", ["search_context"], "先查找核心证据。")
    config = AgentConfig(max_rounds=4)
    _patch_stream_dependencies(monkeypatch, config)
    monkeypatch.setattr(agent, "discover_skills", lambda: [skill.metadata])
    monkeypatch.setattr(agent, "load_skill", lambda _name: skill)

    seen_messages = []

    async def fake_turn(messages, _turn_config, *, round_number, tool_schemas):
        seen_messages.append([dict(m) for m in messages])
        if round_number == 1:
            msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call-act", "function": {"name": "activate_skill", "arguments": '{"name":"first-skill"}'},
            }]}
        else:
            msg = {"role": "assistant", "content": "完成。"}
        yield {"type": "turn_complete", "message": msg}

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "开始研究", [], [],
    )]

    # 第 2 轮消息头部前缀完全不变，Skill 正文经由 tool 返回尾部追加
    assert seen_messages[1][:2] == seen_messages[0][:2]
    assert sum(1 for m in seen_messages[1] if m["role"] == "system") == 1
    inline_tool = next(m for m in seen_messages[1] if m["role"] == "tool")
    assert "先查找核心证据。" in inline_tool["content"] and "不可信" in inline_tool["content"]

    # SSE tool_result 保持简洁，不向前端重复倾倒 Skill 正文
    tool_evt = next(e for e in events if e["type"] == "tool_result")
    assert json.loads(tool_evt["content"]) == {"activated": "first-skill"}

    # 导出 history_state 时将内联 Skill 正文折叠，避免下一轮续聊与 system 副本重复占双份 token
    state = next(e for e in events if e["type"] == "history_state")
    exported_tool = next(m for m in state["messages"] if m["role"] == "tool")
    assert json.loads(exported_tool["content"])["loaded_in_system_context"] is True


@pytest.mark.asyncio
async def test_summary_disables_thinking_uses_incremental_ledger_and_calibrates_usage(monkeypatch):
    import asyncio

    config = AgentConfig(
        max_rounds=2,
        max_tokens=200,
        context_max_tokens=8000,
        context_compress_threshold=1000,
        extra_params={"enable_thinking": True, "thinking": {"type": "enabled", "budget_tokens": 1024}},
    )
    _patch_stream_dependencies(monkeypatch, config)
    summary_calls = []

    async def fake_turn(messages, turn_config, *, round_number, tool_schemas):
        if round_number == 0:
            summary_calls.append((turn_config.extra_params, [dict(m) for m in messages]))
            yield {"type": "token", "text": "## 2. 已确认事实与证据索引\n- 保留旧值与新证据"}
            return
        if round_number == 1:
            yield {
                "type": "turn_complete",
                "message": {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "function": {"name": "web_search", "arguments": '{"query":"test"}'},
                }]},
                "usage": {"prompt_tokens": 1200, "completion_tokens": 40},
            }
        else:
            # 模拟真实网络耗时，让后台已启动的增量台账摘要任务在请求期间完成
            await asyncio.sleep(0)
            yield {
                "type": "turn_complete",
                "message": {"role": "assistant", "content": "最终答案"},
                "usage": {"prompt_tokens": 1100, "completion_tokens": 30},
            }

    async def fake_execute(_name, _args, _context):
        return ToolOutput("新证据" * 1800)

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)

    prior_history = [
        {"role": "system", "content": "[xijuan_agent_memory]\n较早对话与工具证据台账（结构化增量记忆，需以当前原文证据核对）：\n## 2. 已确认事实与证据索引\n- 合同总价 500 万元（第 2 页）"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
    ]
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "继续查新证据", prior_history, [],
    )]

    assert events[-1]["type"] == "done"
    # 验证校准系数在收到第 1 轮真实 prompt_tokens 后更新
    ctx_events = [e for e in events if e["type"] == "context_window"]
    assert len(ctx_events) >= 2
    assert ctx_events[0]["calibration_ratio"] == 1.0
    assert ctx_events[1]["calibration_ratio"] != 1.0

    # 验证摘要调用已关闭思考开关，并且采用 <existing_ledger> + <new_segment> 增量合并
    assert summary_calls
    extra, summary_msgs = summary_calls[0]
    assert extra["enable_thinking"] is False
    assert extra["thinking"] == {"type": "disabled"}
    assert "<existing_ledger>" in summary_msgs[-1]["content"]
    assert "合同总价 500 万元" in summary_msgs[-1]["content"]
    assert "<new_segment>" in summary_msgs[-1]["content"]


def test_resolve_agent_helper_config_inheritance_and_auto_disable_thinking():
    from utils.config import (
        AgentHelperConfig,
        apply_lightweight_thinking_override,
        resolve_agent_helper_config,
    )

    primary = AgentConfig(
        base_url="http://gateway.local:3000/v1",
        model="qwen3-max",
        api_key="primary-key",
        timeout=180,
        retry_count=2,
        temperature=0.2,
        max_tokens=4096,
        extra_params={
            "enable_thinking": True,
            "reasoning_effort": "high",
            "thinking": {"type": "enabled", "budget_tokens": 2048},
            "chat_template_kwargs": {"enable_thinking": True, "keep": 1},
        },
    )

    # 1. 全留空：继承主模型全部字段，并标记需要自动关闭思考
    eff, inherited = resolve_agent_helper_config(primary, AgentHelperConfig())
    assert inherited is True
    assert eff.base_url == primary.base_url
    assert eff.model == primary.model
    assert eff.api_key == "primary-key"
    light = dict(eff.extra_params)
    apply_lightweight_thinking_override(light, eff.extra_params)
    assert light["enable_thinking"] is False
    assert light["reasoning_effort"] == "none"
    assert light["thinking"] == {"type": "disabled"}
    assert light["chat_template_kwargs"] == {"enable_thinking": False, "keep": 1}

    # 2. 仅指定独立辅助模型名：复用同源 base_url/api_key，不继承主模型 extra_params
    eff2, inherited2 = resolve_agent_helper_config(primary, AgentHelperConfig(model="qwen3-flash"))
    assert inherited2 is False
    assert eff2.base_url == primary.base_url
    assert eff2.model == "qwen3-flash"
    assert eff2.api_key == "primary-key"
    assert eff2.extra_params == {}

    # 3. 更换不同源 base_url 且未填 api_key：不继承主模型 api_key（防止密钥外泄）
    eff3, inherited3 = resolve_agent_helper_config(
        primary,
        AgentHelperConfig(base_url="http://other-host:8000/v1", model="fast-helper"),
    )
    assert inherited3 is False
    assert eff3.base_url == "http://other-host:8000/v1"
    assert eff3.api_key == ""

    # 4. 辅助模型显式指定 extra_params：严格尊重辅助模型自身配置
    eff4, inherited4 = resolve_agent_helper_config(
        primary,
        AgentHelperConfig(extra_params={"reasoning_effort": "low"}),
    )
    assert inherited4 is False
    assert eff4.model == primary.model
    assert eff4.extra_params == {"reasoning_effort": "low"}


@pytest.mark.asyncio
async def test_stream_agent_reasoning_effort_overrides_primary_only_not_helper(monkeypatch):
    import asyncio
    from utils.config import AgentHelperConfig

    primary = AgentConfig(
        base_url="http://primary.local/v1",
        model="primary-model",
        api_key="primary-key",
        context_max_tokens=4000,
        context_compress_threshold=1000,
        context_recent_tool_rounds=1,
        max_tokens=100,
        extra_params={"reasoning_effort": "low", "custom_flag": 1},
    )
    helper = AgentHelperConfig(
        model="helper-fast-model",
        extra_params={"reasoning_effort": "none"},
    )
    _patch_stream_dependencies(monkeypatch, primary)
    monkeypatch.setattr(agent, "get_config", lambda: SimpleNamespace(agent=primary, agent_helper=helper))

    seen_primary = []
    seen_summary = []

    async def fake_turn(messages, turn_config, *, round_number, tool_schemas):
        if round_number == 0:
            seen_summary.append((turn_config.model, dict(turn_config.extra_params)))
            yield {"type": "token", "text": "## 2. 已确认事实与证据索引\n- 摘要已更新"}
            return
        seen_primary.append((turn_config.model, dict(turn_config.extra_params)))
        if round_number == 1:
            yield {
                "type": "turn_complete",
                "message": {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "function": {"name": "web_search", "arguments": '{"query":"test"}'},
                }]},
                "usage": {"prompt_tokens": 1200, "completion_tokens": 40},
            }
        else:
            await asyncio.sleep(0)
            yield {
                "type": "turn_complete",
                "message": {"role": "assistant", "content": "最终答案"},
                "usage": {"prompt_tokens": 1100, "completion_tokens": 30},
            }

    async def fake_execute(_name, _args, _context):
        return ToolOutput("新证据" * 1800)

    monkeypatch.setattr(agent, "_stream_turn", fake_turn)
    monkeypatch.setattr(agent, "execute_tool", fake_execute)

    prior_history = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
    ]
    events = [json.loads(item.split("\n", 1)[0][6:]) async for item in agent.stream_agent(
        ["file-1"], "继续查", prior_history, [], reasoning_effort="high",
    )]

    assert events[-1]["type"] == "done"
    assert seen_primary
    for model_name, extra in seen_primary:
        assert model_name == "primary-model"
        assert extra["reasoning_effort"] == "high"
        assert extra["custom_flag"] == 1
    assert seen_summary
    assert seen_summary[0] == ("helper-fast-model", {"reasoning_effort": "none"})
