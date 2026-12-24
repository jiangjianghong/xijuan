"""Bug 53 专项测试：Agent 缓存、算法降复杂度、线程化、工具限额超时与附件私有缓存头。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from httpx import ASGITransport, AsyncClient

import xijuan_agent.agent as agent_module
import xijuan_agent.context as context_module
import xijuan_agent.router as router_module
import xijuan_agent.skills as skills_module
import xijuan_agent.tools as tools_module
from service.extraction_snapshot import ChunkRow, FileExtractionSnapshot, TableRow
from utils.auth_middleware import AuthMiddleware
from utils.config import AgentConfig
from utils.tokenizer import count_tokens
from utils.token_usage import token_usage_scope
from xijuan_agent.calculator import evaluate_expression
from xijuan_agent.context import (
    ContextWindow,
    _select_force_cutoff,
    _truncate_markdown_to_tokens,
    clear_message_token_cache,
    estimate_tokens,
    mask_old_observations,
    plan_compaction,
)
from xijuan_agent.skills import clear_skill_cache, discover_skills, load_skill
from xijuan_agent.tools import (
    AgentFileContext,
    AgentToolContext,
    ToolOutput,
    _json_result,
    execute_tool,
)


class _DummyAuth:
    def validate(self, cookie):
        return cookie == "valid-session"


def _make_auth_app() -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/sensitive/json")
    async def sensitive_json():
        return JSONResponse({"secret": "data"})

    @app.get("/stream/sse")
    async def stream_sse():
        async def gen():
            yield b"data: ok\n\n"

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform"},
        )

    @app.get("/agent/conversations/{cid}/attachments/{aid}")
    async def attachment(cid: str, aid: str):
        return Response(
            content=b"fake-jpeg-bytes",
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    app.add_middleware(AuthMiddleware, auth=_DummyAuth())
    return app


@pytest.mark.asyncio
async def test_auth_middleware_preserves_private_attachment_cache_and_defaults_no_store(monkeypatch):
    monkeypatch.setattr("utils.auth_middleware.get_compiled_access_control", lambda: SimpleNamespace(
        trusted_proxies=(), ip_allowlist=(), api_keys_by_hash={}
    ))
    app = _make_auth_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={"xijuan_session": "valid-session"},
    ) as client:
        # 1. 附件接口：仅保留 private, max-age=3600，不被追加 no-store
        att_resp = await client.get("/agent/conversations/c1/attachments/a1")
        assert att_resp.status_code == 200
        att_cc = att_resp.headers.get_list("cache-control")
        assert att_cc == ["private, max-age=3600"]
        assert "no-store" not in ",".join(att_cc).lower()

        # 2. 敏感 JSON API：默认仍自动注入 no-store
        json_resp = await client.get("/sensitive/json")
        assert json_resp.status_code == 200
        assert json_resp.headers.get_list("cache-control") == ["no-store"]

        # 3. SSE 接口：保留原 no-cache, no-transform
        sse_resp = await client.get("/stream/sse")
        assert sse_resp.status_code == 200
        assert sse_resp.headers.get_list("cache-control") == ["no-cache, no-transform"]

        # 4. 未登录错误响应：仍返回 no-store
        client.cookies.clear()
        unauth_resp = await client.get("/sensitive/json")
        assert unauth_resp.status_code == 401
        assert "no-store" in unauth_resp.headers["cache-control"].lower()


@pytest.mark.asyncio
async def test_router_attachment_endpoint_returns_only_private_cache_control(monkeypatch):
    monkeypatch.setattr(
        router_module.conversation_service,
        "get_attachment",
        AsyncMock(return_value={"image_bytes": b"\xff\xd8\xff", "mime_type": "image/jpeg"}),
    )
    monkeypatch.setattr("utils.auth_middleware.get_compiled_access_control", lambda: SimpleNamespace(
        trusted_proxies=(), ip_allowlist=(), api_keys_by_hash={}
    ))
    app = FastAPI()
    app.include_router(router_module.router)
    app.add_middleware(AuthMiddleware, auth=_DummyAuth())
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={"xijuan_session": "valid-session"},
    ) as client:
        resp = await client.get("/agent/conversations/00000000-0000-0000-0000-000000000001/attachments/att1")
        assert resp.status_code == 200
        assert resp.headers.get_list("cache-control") == ["private, max-age=3600"]


def test_calculator_log_base_near_one_raises_value_error():
    with pytest.raises(ValueError, match="log"):
        evaluate_expression("log(10, 1 + 1e-20)")


def test_skills_cache_hits_and_invalidates_on_mtime_change(tmp_path, monkeypatch):
    clear_skill_cache()
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "sample-skill"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\nname: sample-skill\ndescription: 初始描述\n---\n初始正文内容。",
        encoding="utf-8",
    )

    read_bytes_calls = 0
    orig_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        nonlocal read_bytes_calls
        if self == skill_file:
            read_bytes_calls += 1
        return orig_read_bytes(self)

    open_calls = 0
    orig_open = Path.open

    def counting_open(self, *args, **kwargs):
        nonlocal open_calls
        if self == skill_file:
            open_calls += 1
        return orig_open(self, *args, **kwargs)

    frontmatter_calls = 0
    orig_frontmatter = skills_module._frontmatter

    def counting_frontmatter(lines, directory_name):
        nonlocal frontmatter_calls
        frontmatter_calls += 1
        return orig_frontmatter(lines, directory_name)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    monkeypatch.setattr(Path, "open", counting_open)
    monkeypatch.setattr(skills_module, "_frontmatter", counting_frontmatter)

    # discover_skills 连续两次仅读取解析 1 次
    assert len(discover_skills(root=skills_root)) == 1
    assert len(discover_skills(root=skills_root)) == 1
    assert open_calls == 1
    assert frontmatter_calls == 1

    # load_skill 连续两次仅 read_bytes 与解析 1 次
    first = load_skill("sample-skill", root=skills_root)
    second = load_skill("sample-skill", root=skills_root)
    assert first is second
    assert read_bytes_calls == 1
    assert frontmatter_calls == 2

    # 修改内容并显式推进 mtime_ns，验证自动失效重载
    old_stat = skill_file.stat()
    skill_file.write_text(
        "---\nname: sample-skill\ndescription: 更新描述\n---\n更新正文内容。",
        encoding="utf-8",
    )
    os.utime(skill_file, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 10_000_000))
    third = load_skill("sample-skill", root=skills_root)
    assert third.body == "更新正文内容。"
    assert third.content_hash != first.content_hash
    assert read_bytes_calls == 2
    assert frontmatter_calls == 3
    assert discover_skills(root=skills_root)[0].description == "更新描述"
    assert frontmatter_calls == 4


def test_estimate_tokens_sidecar_cache_does_not_mutate_messages(monkeypatch):
    clear_message_token_cache()
    calls = 0
    orig_count = context_module.count_tokens

    def counting_count_tokens(text, encoding_name=None):
        nonlocal calls
        calls += 1
        return orig_count(text, encoding_name)

    monkeypatch.setattr(context_module, "count_tokens", counting_count_tokens)

    msg = {"role": "user", "content": "合同金额与履约期限核验" * 20}
    tokens_1 = estimate_tokens([msg], "o200k_base")
    tokens_2 = estimate_tokens([msg], "o200k_base")
    assert tokens_1 == tokens_2
    assert calls == 1
    assert not any(key.startswith("_agent_") for key in msg)

    # 原地变更消息内容后旁路缓存必须失效重算，避免返回陈旧值
    msg["content"] = "短文本"
    tokens_3 = estimate_tokens([msg], "o200k_base")
    assert tokens_3 < tokens_1
    assert calls == 2


def test_truncate_markdown_5000_lines_uses_binary_search_and_respects_budget(monkeypatch):
    lines = [f"- 条目 {i:04d}：合同金额 {i * 100} 元，页码 {i % 30 + 1}" for i in range(5000)]
    text = "\n".join(lines)
    calls = 0
    orig_count = context_module.count_tokens

    def counting(s, enc=None):
        nonlocal calls
        calls += 1
        return orig_count(s, enc)

    monkeypatch.setattr(context_module, "count_tokens", counting)
    started = time.perf_counter()
    truncated = _truncate_markdown_to_tokens(text, max_tokens=600, encoding_name="o200k_base")
    elapsed = time.perf_counter() - started

    assert truncated
    assert count_tokens(truncated, "o200k_base") <= 600
    assert calls <= 30
    assert elapsed < 1.0


def test_plan_compaction_strips_base64_for_sha256_and_formats_once(monkeypatch):
    big_b64_a = "A" * 500_000 + "END1"
    big_b64_b = "A" * 500_000 + "END2"
    img_msg_a = {
        "role": "user",
        "content": [
            {"type": "text", "text": "以下是 pdf_reader 返回的原始 PDF 页图"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{big_b64_a}"}},
        ],
    }
    img_msg_b = {
        "role": "user",
        "content": [
            {"type": "text", "text": "以下是 pdf_reader 返回的原始 PDF 页图"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{big_b64_b}"}},
        ],
    }

    def build_messages(img_msg):
        return [
            {"role": "system", "content": "系统"},
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c0", "function": {"name": "read_section", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c0", "content": "证据零" * 200},
            img_msg,
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "read_section", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "证据一" * 100},
        ]

    dumped_lengths: list[int] = []
    orig_dumps = json.dumps

    def spy_dumps(obj, *args, **kwargs):
        dumped = orig_dumps(obj, *args, **kwargs)
        dumped_lengths.append(len(dumped))
        return dumped

    format_calls = 0
    orig_format = context_module._format_summary_line

    def spy_format(msg):
        nonlocal format_calls
        format_calls += 1
        return orig_format(msg)

    monkeypatch.setattr(context_module.json, "dumps", spy_dumps)
    monkeypatch.setattr(context_module, "_format_summary_line", spy_format)

    msgs_a = build_messages(img_msg_a)
    plan_a = plan_compaction(msgs_a, recent_tool_rounds=1, max_tokens=8000, encoding_name="o200k_base")
    assert plan_a is not None
    # prefix 5 条消息仅格式化 1 遍，而不是 4 遍（5 次而非 15+ 次）
    assert format_calls == len(plan_a.prefix)
    # 指纹哈希 JSON 不含 500KB base64 原文
    assert max(dumped_lengths) < 50_000

    plan_b = plan_compaction(
        build_messages(img_msg_b), recent_tool_rounds=1, max_tokens=8000, encoding_name="o200k_base"
    )
    assert plan_b is not None
    assert plan_a.fingerprint != plan_b.fingerprint


def test_mask_and_force_cutoff_linear_calls(monkeypatch):
    clear_message_token_cache()
    messages = [{"role": "system", "content": "系统"}, {"role": "user", "content": "汇总"}]
    for i in range(12):
        messages.append({
            "role": "assistant", "content": None,
            "tool_calls": [{"id": f"c{i}", "function": {"name": "read_section", "arguments": '{"file_id":"f1","section_index":1}'}}],
        })
        messages.append({
            "role": "tool", "tool_call_id": f"c{i}",
            "content": json.dumps({"file_id": "f1", "section_index": i, "content": f"条目{i}" * 220}, ensure_ascii=False),
        })

    est_calls = 0
    orig_est = context_module.estimate_single_message_tokens

    def spy_est(msg, enc=None):
        nonlocal est_calls
        est_calls += 1
        return orig_est(msg, enc)

    monkeypatch.setattr(context_module, "estimate_single_message_tokens", spy_est)

    groups = context_module._tool_groups(messages)
    cutoff = _select_force_cutoff(
        messages,
        groups,
        latest_question=1,
        max_tokens=2500,
        target_tokens=1800,
        overhead_tokens=200,
        tool_schema_tokens=0,
        reserved_output_tokens=0,
        calibration_ratio=1.0,
        encoding_name="o200k_base",
    )
    assert cutoff is not None
    # 线性化：只对每条消息调用 1 次（26 条），而非 O(G*N) 的上百次
    assert est_calls == len(messages)

    est_calls = 0
    masked = mask_old_observations(
        messages,
        keep_recent_groups=1,
        trigger_tokens=100,
        target_tokens=100,
        encoding_name="o200k_base",
    )
    assert masked > 0
    # 线性化：初始化 len(messages) + 每个被遮蔽项 1 次
    assert est_calls == len(messages) + masked


@pytest.mark.asyncio
async def test_health_latency_during_heavy_compaction_and_20_file_search():
    # 构造 52 条消息（含大段 Markdown 与 base64 图片）
    big_img = "data:image/jpeg;base64," + ("B" * 400_000)
    messages = [{"role": "system", "content": "系统"}, {"role": "user", "content": "分析全部文档"}]
    for i in range(25):
        messages.append({
            "role": "assistant", "content": None,
            "tool_calls": [{"id": f"call_{i}", "function": {"name": "search_context", "arguments": '{"file_ids":["f1"],"keywords":["金额"]}'}}],
        })
        if i == 3:
            messages.append({"role": "tool", "tool_call_id": f"call_{i}", "content": f"结果{i} " + ("合同金额与条款说明。" * 300)})
            messages.append({"role": "user", "content": [{"type": "image_url", "image_url": {"url": big_img}}]})
        else:
            messages.append({"role": "tool", "tool_call_id": f"call_{i}", "content": f"结果{i} " + ("合同金额与条款说明。" * 250)})

    async def fake_summary(_e, _d, _t):
        await asyncio.sleep(0.05)
        return "## 2. 已确认事实与证据索引\n- 汇总完成"

    window = ContextWindow(
        threshold_tokens=500,
        max_tokens=12000,
        recent_tool_rounds=2,
        summarize=fake_summary,
        encoding_name="o200k_base",
    )

    files = {}
    large_md = ("这是招标文件正文段落，包含合同金额 1000 万元和保证金条款。\n") * 800
    for i in range(20):
        fid = f"f_{i}"
        snap = FileExtractionSnapshot(
            file_id=fid,
            type_id="default",
            content=large_md,
            page_mapping=[],
            page_contents={},
            tables=(),
            chunks=(ChunkRow(chunk_id=f"c_{i}", chunk_index=0, chunk_content=large_md[:2000], start_pos=0, end_pos=2000, page_num=1),),
            params={},
            vector_index=None,
            page_projection=None,
        )
        files[fid] = AgentFileContext(file_id=fid, file_name=f"文档_{i}.pdf", snapshot=snap)
    tool_ctx = AgentToolContext(files=files, tool_result_max_chars=20000, tool_result_max_tokens=2000)

    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    latencies_ms: list[float] = []
    stop_probe = asyncio.Event()

    async def probe_health():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            while not stop_probe.is_set():
                t0 = time.perf_counter()
                resp = await client.get("/health")
                assert resp.status_code == 200
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                await asyncio.sleep(0.002)

    async def run_workloads():
        async def do_compact():
            async for _ in window.prepare(messages):
                pass
            await window.close()

        async def do_search():
            out = await execute_tool(
                "search_context",
                {"file_ids": list(files.keys()), "keywords": ["合同金额"], "top_k": 5},
                tool_ctx,
            )
            assert "合同金额" in out.content

        await asyncio.gather(do_compact(), do_search())

    probe_task = asyncio.create_task(probe_health())
    try:
        await run_workloads()
    finally:
        stop_probe.set()
        await probe_task

    assert len(latencies_ms) >= 3
    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))
    assert latencies_ms[p95_idx] < 20.0, f"事件循环 P95 延迟过高: {latencies_ms[p95_idx]:.2f}ms"


def _patch_minimal_agent_env(monkeypatch, *, stream_turn_fn, execute_tool_fn):
    cfg = SimpleNamespace(
        agent=AgentConfig(
            base_url="http://mock-llm",
            api_key="k",
            model="m",
            max_rounds=4,
            context_max_tokens=32000,
            context_compress_threshold=28000,
        ),
        agent_helper=None,
        tokenizer=SimpleNamespace(encoding="o200k_base"),
    )
    monkeypatch.setattr(agent_module, "get_config", lambda: cfg)
    monkeypatch.setattr(agent_module, "discover_skills", lambda: [])
    monkeypatch.setattr(agent_module, "_stream_turn", stream_turn_fn)
    monkeypatch.setattr(agent_module, "execute_tool", execute_tool_fn)

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("model.database.get_session_factory", lambda: (lambda: _FakeSession()))

    async def fake_load_contexts(file_ids, _session, *, file_metadata=None):
        snap = FileExtractionSnapshot(
            file_id="f1", type_id="default", content="测试正文", page_mapping=[],
            page_contents={}, tables=(), chunks=(), params={}, vector_index=None, page_projection=None,
        )
        return {"f1": AgentFileContext(file_id="f1", file_name="test.pdf", snapshot=snap)}, None

    monkeypatch.setattr(agent_module, "load_agent_file_contexts", fake_load_contexts)


@pytest.mark.asyncio
async def test_agent_tool_call_limit_enforces_max_10_per_round(monkeypatch):
    assert agent_module.MAX_TOOL_CALLS_PER_ROUND == 10
    assert agent_module.SINGLE_TOOL_TIMEOUT_SEC == 30.0

    executed_ids: list[str] = []
    round_num = 0

    async def fake_stream_turn(messages, config, *, round_number, tool_schemas):
        nonlocal round_num
        round_num += 1
        if round_num == 1:
            calls = [
                {"id": f"c_{i}", "type": "function", "function": {"name": "calculator", "arguments": '{"expression":"1+1"}'}}
                for i in range(15)
            ]
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": None, "tool_calls": calls},
                "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600},
            }
        else:
            # 第二轮收到的 tool 消息必须覆盖全部 15 个 call_id，后 5 个带超限提示
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            assert len(tool_msgs) == 15
            for m in tool_msgs[10:]:
                assert "单轮工具调用超过上限 10，请分批调用" in m["content"]
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": "已分批完成"},
                "usage": {"prompt_tokens": 650, "completion_tokens": 20, "total_tokens": 670},
            }

    async def fake_execute_tool(name, arguments, context):
        executed_ids.append(f"{name}:{len(executed_ids)}")
        return ToolOutput(content='{"result":"2"}')

    _patch_minimal_agent_env(monkeypatch, stream_turn_fn=fake_stream_turn, execute_tool_fn=fake_execute_tool)

    events = [ev async for ev in agent_module.iter_agent_events(["f1"], "测试超限")]
    assert len(executed_ids) == 10
    tool_results = [ev for ev in events if ev["type"] == "tool_result"]
    assert len(tool_results) == 15
    for ev in tool_results[10:]:
        assert "单轮工具调用超过上限 10，请分批调用" in ev["content"]
    assert any(ev["type"] == "done" for ev in events)


@pytest.mark.asyncio
async def test_agent_single_tool_timeout_returns_error_json(monkeypatch):
    monkeypatch.setattr(agent_module, "SINGLE_TOOL_TIMEOUT_SEC", 0.05)
    round_num = 0

    async def fake_stream_turn(messages, config, *, round_number, tool_schemas):
        nonlocal round_num
        round_num += 1
        if round_num == 1:
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "slow_1", "type": "function", "function": {"name": "calculator", "arguments": '{"expression":"1+1"}'}},
                ]},
                "usage": {"prompt_tokens": 300, "completion_tokens": 20, "total_tokens": 320},
            }
        else:
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": "收到超时提示并降级回答"},
                "usage": {"prompt_tokens": 350, "completion_tokens": 20, "total_tokens": 370},
            }

    async def slow_execute_tool(name, arguments, context):
        await asyncio.sleep(0.5)
        return ToolOutput(content='{"result":"2"}')

    _patch_minimal_agent_env(monkeypatch, stream_turn_fn=fake_stream_turn, execute_tool_fn=slow_execute_tool)

    started = time.perf_counter()
    events = [ev async for ev in agent_module.iter_agent_events(["f1"], "测试超时")]
    elapsed = time.perf_counter() - started
    assert elapsed < 0.4
    tool_results = [ev for ev in events if ev["type"] == "tool_result"]
    assert len(tool_results) == 1
    payload = json.loads(tool_results[0]["content"])
    assert "超时" in payload["error"]
    assert any(ev["type"] == "done" for ev in events)


@pytest.mark.asyncio
async def test_agent_merges_duplicate_estimate_and_uses_incremental_tail_after_actual_usage(monkeypatch):
    seen_estimate_lens: list[int] = []
    orig_estimate_tokens = agent_module.estimate_tokens

    def spy_estimate_tokens(msgs, encoding_name=None):
        # 排除 tool_schemas 估算（单条 system + list），仅统计对话消息估算
        if not (
            len(msgs) == 1
            and msgs[0].get("role") == "system"
            and isinstance(msgs[0].get("content"), list)
        ):
            seen_estimate_lens.append(len(msgs))
        return orig_estimate_tokens(msgs, encoding_name)

    monkeypatch.setattr(agent_module, "estimate_tokens", spy_estimate_tokens)

    round_num = 0

    async def fake_stream_turn(messages, config, *, round_number, tool_schemas):
        nonlocal round_num
        round_num += 1
        if round_num == 1:
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "calculator", "arguments": '{"expression":"1+1"}'}},
                ]},
                "usage": {"prompt_tokens": 1200, "completion_tokens": 50, "total_tokens": 1250},
            }
        else:
            yield {
                "type": "turn_complete",
                "round": round_number,
                "message": {"role": "assistant", "content": "完成"},
                "usage": {"prompt_tokens": 1260, "completion_tokens": 20, "total_tokens": 1280},
            }

    async def fast_tool(name, arguments, context):
        return ToolOutput(content='{"result":"2"}')

    _patch_minimal_agent_env(monkeypatch, stream_turn_fn=fake_stream_turn, execute_tool_fn=fast_tool)

    events = [ev async for ev in agent_module.iter_agent_events(["f1"], "测试增量估算")]
    cw_events = [ev for ev in events if ev["type"] == "context_window"]
    assert len(cw_events) == 2
    # 第一轮：只调用 1 次全量 estimate_tokens（2 条消息），而非连续 2 次
    # 第二轮：已有真实 usage.prompt_tokens=1200，仅估算新增尾部 2 条（assistant + tool），而非全量 4 条
    assert seen_estimate_lens == [2, 2]
    # estimated_tokens 为剥离 tool_schema_tokens 后的消息预算，estimated_request_tokens 含 prompt_tokens=1200 + 尾部增量 + 输出预留
    assert cw_events[1]["estimated_request_tokens"] > 1200
    assert cw_events[1]["estimated_tokens"] > 0


@pytest.mark.asyncio
async def test_stream_turn_skips_local_estimate_when_usage_is_complete(monkeypatch):
    class _FakeResp:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"你好"}}]}'
            yield 'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":10,"total_tokens":110}}'
            yield "data: [DONE]"

    class _FakeStreamCtx:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *args):
            return False

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeStreamCtx()

    monkeypatch.setattr(agent_module.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(agent_module, "estimate_tokens", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应调用本地估算")))

    cfg = AgentConfig(base_url="http://mock", api_key="k", model="m")
    async with token_usage_scope("agent_run") as scope:
        events = [
            ev async for ev in agent_module._stream_turn(
                [{"role": "user", "content": "hi"}], cfg, round_number=1, tool_schemas=[]
            )
        ]
    assert any(ev["type"] == "turn_complete" for ev in events)
    snap = scope.snapshot()
    assert snap["actual"]["prompt_tokens"] == 100
    assert snap["actual"]["completion_tokens"] == 10


@pytest.mark.asyncio
async def test_tools_large_table_uses_to_thread_and_json_result_coarse_trim(monkeypatch):
    table_rows = "".join(f"<tr><td>行{i}</td><td>值{i}</td></tr>" for i in range(400))
    big_html = f"<table>{table_rows}</table>"
    assert len(big_html.encode("utf-8")) >= 8192

    thread_calls = 0
    orig_to_thread = tools_module.asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        nonlocal thread_calls
        if func is tools_module.compact_html_table:
            thread_calls += 1
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(tools_module.asyncio, "to_thread", spy_to_thread)

    snap_big = FileExtractionSnapshot(
        file_id="f1", type_id="default", content="", page_mapping=[], page_contents={},
        tables=(
            TableRow(table_index=0, table_name="大表", table_content=big_html, start_pos=0, end_pos=len(big_html), page_num="1"),
            TableRow(table_index=1, table_name="小表", table_content="<table><tr><td>a</td><td>b</td></tr></table>", start_pos=0, end_pos=40, page_num="2"),
        ),
        chunks=(), params={}, vector_index=None, page_projection=None,
    )
    ctx = AgentToolContext(files={"f1": AgentFileContext(file_id="f1", file_name="t.pdf", snapshot=snap_big)})
    out_big = await execute_tool("read_table", {"file_id": "f1", "table_index": 0}, ctx)
    assert thread_calls == 1
    assert "|行0|值0|" in json.loads(out_big.content)["table_content"]

    out_small = await execute_tool("read_table", {"file_id": "f1", "table_index": 1}, ctx)
    assert thread_calls == 1  # 小表原地执行，不额外切线程
    assert "|a|b|" in json.loads(out_small.content)["table_content"]

    # _json_result 粗裁减少 count_tokens 次数且严格不超预算
    tok_calls = 0
    orig_count = tools_module.count_tokens

    def spy_count(text, enc=None):
        nonlocal tok_calls
        tok_calls += 1
        return orig_count(text, enc)

    monkeypatch.setattr(tools_module, "count_tokens", spy_count)
    huge_payload = {"file_id": "f1", "content": "招标文件重要财务数据条款。" * 15000}
    clipped = _json_result(huge_payload, max_chars=20000, max_tokens=1000, encoding_name="o200k_base")
    parsed = json.loads(clipped)
    assert parsed["truncated"] is True
    assert len(clipped) <= 20000
    assert count_tokens(clipped, "o200k_base") <= 1000
    assert tok_calls <= 14


@pytest.mark.asyncio
async def test_agent_files_endpoint_filters_by_type_and_avoids_single_char_leading_wildcard(monkeypatch):
    captured_sql: list[tuple[str, dict]] = []

    class _FakeRows:
        def all(self):
            return []

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def scalar(self, stmt):
            compiled = stmt.compile()
            captured_sql.append((str(compiled), dict(compiled.params)))
            return 0

        async def execute(self, stmt):
            compiled = stmt.compile()
            captured_sql.append((str(compiled), dict(compiled.params)))
            return _FakeRows()

        async def rollback(self):
            return None

        def in_transaction(self):
            return False

    monkeypatch.setattr(router_module, "get_session_factory", lambda: (lambda: _FakeSession()))

    # 单字符搜索：不应使用前导 %，并按 type_id 过滤
    res = await router_module.list_agent_files(q="a", type_id="contract", page=1, page_size=50)
    assert res["page_size"] == 50
    assert captured_sql
    sql_text, params = captured_sql[0]
    assert "files.progress =" in sql_text
    assert "files.type_id =" in sql_text
    assert "contract" in params.values()
    pattern_values = [v for v in params.values() if isinstance(v, str) and "%" in v]
    assert pattern_values and all(not v.startswith("%") for v in pattern_values)

    # 双字符搜索：文件名为 contains，短 file_id 为 prefix
    captured_sql.clear()
    await router_module.list_agent_files(q="合同", type_id=None, page=1, page_size=20)
    _, params2 = captured_sql[0]
    pattern_values2 = [v for v in params2.values() if isinstance(v, str) and "%" in v]
    assert "%合同%" in pattern_values2
    assert "合同%" in pattern_values2
