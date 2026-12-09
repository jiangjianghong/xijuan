"""验证后台整理的边界、预算、增量合并和生命周期。"""

import asyncio
import json

import pytest

from xijuan_agent.context import (
    MEMORY_MARKER,
    ContextWindow,
    compact_messages,
    estimate_tokens,
    mask_completed_turns,
    mask_old_observations,
    offload_consumed_images,
    plan_compaction,
    remove_image_messages,
    serialize_for_summary,
    strip_stale_reasoning,
)
from utils.tokenizer import count_tokens


def _group(index, size=600):
    return [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"call_{index}", "function": {"name": "read_section", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": f"call_{index}", "content": f"EVIDENCE_{index} " + "文" * size},
    ]


def _messages(count=5):
    return [{"role": "system", "content": "系统"}, {"role": "user", "content": "当前问题"}] + [
        message for index in range(count) for message in _group(index)
    ]


def test_summary_serialization_uses_token_budget_for_chinese_text():
    transcript = serialize_for_summary(
        [{"role": "user", "content": "重要事实和合同金额。" * 3000}],
        max_chars=100_000,
        max_tokens=120,
        encoding_name="o200k_base",
    )

    assert count_tokens(transcript, "o200k_base") <= 120
    assert "摘要输入预算省略" in transcript


@pytest.mark.asyncio
async def test_compaction_within_one_question_is_real_and_does_not_repeat():
    calls = []

    async def summarize(text):
        calls.append(text)
        return "旧工具的证据摘要"

    options = dict(threshold_tokens=100, max_tokens=24000, recent_tool_rounds=4, summarize=summarize)
    first, changed, tokens = await compact_messages(_messages(), **options)
    assert changed and len(calls) == 1
    assert tokens < estimate_tokens(_messages())
    assert "EVIDENCE_0" in calls[0] and "EVIDENCE_1" not in calls[0]
    assert any(message.get("content") == "当前问题" for message in first)
    second, changed, _ = await compact_messages(first, **options)
    assert not changed and second == first and len(calls) == 1


@pytest.mark.asyncio
async def test_no_eligible_evidence_does_not_claim_compaction():
    async def summarize(_text):
        pytest.fail("没有旧证据时不应发起摘要请求")

    messages = _messages(4)
    result, changed, _ = await compact_messages(
        messages, threshold_tokens=100, max_tokens=24000, recent_tool_rounds=4, summarize=summarize,
    )
    assert not changed and result == messages


@pytest.mark.asyncio
async def test_background_summary_does_not_block_and_merge_keeps_new_messages():
    started, release = asyncio.Event(), asyncio.Event()

    async def summarize(_text):
        started.set()
        await release.wait()
        return "早期证据"

    messages = _messages()
    window = ContextWindow(threshold_tokens=100, max_tokens=24000, recent_tool_rounds=1, summarize=summarize)
    try:
        events = [event async for event in window.prepare(messages)]
        assert [event["state"] for event in events] == ["started"]
        await asyncio.wait_for(started.wait(), 1)
        task = window.task
        assert task is not None and not task.done()
        messages.extend(_group(99))
        messages.append({"role": "assistant", "content": "摘要期间的新答复"})
        assert [event async for event in window.prepare(messages)] == []
        assert window.task is task
        release.set()
        await task
        window.threshold_tokens = 20000
        events = [event async for event in window.prepare(messages)]
        assert [event["state"] for event in events] == ["completed"]
        assert messages[-3:] == _group(99) + [{"role": "assistant", "content": "摘要期间的新答复"}]
        assert "EVIDENCE_0" not in json.dumps(messages, ensure_ascii=False)
        assert any(message.get("content") == "当前问题" for message in messages)
    finally:
        await window.close()


@pytest.mark.asyncio
async def test_only_over_budget_request_waits_for_pending_summary():
    release, waiting = asyncio.Event(), asyncio.Event()

    async def summarize(_text):
        await release.wait()
        return "旧证据摘要"

    messages = _messages(6)
    window = ContextWindow(threshold_tokens=100, max_tokens=estimate_tokens(messages) + 100,
                           recent_tool_rounds=1, summarize=summarize)
    await anext(window.prepare(messages))
    # L2 先释放了已消费旧组，这里追加超出剩余可用预算的新组以真正触发超上限等待。
    remaining = max(1800, window.max_tokens - estimate_tokens(messages) + 600)
    messages.extend(_group(99, remaining))
    events = []

    async def prepare():
        async for event in window.prepare(messages):
            events.append(event)
            if event["state"] == "waiting":
                waiting.set()

    pending = asyncio.create_task(prepare())
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert not pending.done()
        release.set()
        await asyncio.wait_for(pending, 1)
        assert estimate_tokens(messages) <= window.max_tokens
        assert any(event["state"] == "completed" for event in events)
        assert messages[-2:] == _group(99, remaining)
    finally:
        pending.cancel()
        await window.close()


@pytest.mark.asyncio
async def test_hard_budget_includes_overhead_and_preserves_tool_pairs():
    async def summarize(_text):
        return "图片及工具证据摘要"

    messages = _messages(1)
    messages.append({"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA"}},
    ]})
    messages.extend(_group(1))
    window = ContextWindow(threshold_tokens=100, max_tokens=1200, recent_tool_rounds=4, summarize=summarize)
    try:
        events = [event async for event in window.prepare(messages, overhead_tokens=400)]
        assert any(event["state"] == "waiting" for event in events)
        assert estimate_tokens(messages) + 400 <= 1200
        assert any(message.get("content") == "当前问题" for message in messages)
        assert [message.get("tool_call_id") for message in messages if message.get("role") == "tool"] == ["call_1"]
        assert [call["id"] for message in messages for call in message.get("tool_calls", [])] == ["call_1"]
        assert not any(isinstance(message.get("content"), list) for message in messages)
    finally:
        await window.close()


@pytest.mark.asyncio
async def test_unread_pdf_images_are_not_replaced_by_text_only_summary():
    async def summarize(_text):
        pytest.fail("尚未被模型读取的页图不能只摘要成文字占位符")

    messages = _messages(1)
    image = {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA"}},
    ]}
    messages.append(image)
    window = ContextWindow(threshold_tokens=100, max_tokens=1000, recent_tool_rounds=4, summarize=summarize)
    with pytest.raises(ValueError, match="超过 Agent 上下文上限"):
        async for _ in window.prepare(messages):
            pass
    assert messages[-1] == image


@pytest.mark.asyncio
async def test_unreducible_question_stops_before_exceeding_budget():
    async def summarize(_text):
        pytest.fail("当前问题不能被摘要替换")

    window = ContextWindow(threshold_tokens=100, max_tokens=200, recent_tool_rounds=4, summarize=summarize)
    with pytest.raises(ValueError, match="超过 Agent 上下文上限"):
        async for _ in window.prepare([{"role": "user", "content": "文" * 1000}]):
            pass


@pytest.mark.asyncio
async def test_close_cancels_pending_summary_without_leaking_task():
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def summarize(_text):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    window = ContextWindow(threshold_tokens=100, max_tokens=24000, recent_tool_rounds=1, summarize=summarize)
    messages = _messages()
    async for _ in window.prepare(messages):
        pass
    await asyncio.wait_for(started.wait(), 1)
    event = await window.finish(messages)
    assert event["state"] == "cancelled"
    assert cancelled.is_set() and window.task is None
    await window.close()


@pytest.mark.asyncio
async def test_summary_failure_falls_back_once_instead_of_retry_loop():
    calls = 0

    async def summarize(_text):
        nonlocal calls
        calls += 1
        raise RuntimeError("模型摘要失败")

    messages = _messages()
    window = ContextWindow(threshold_tokens=100, max_tokens=24000, recent_tool_rounds=4, summarize=summarize)
    try:
        async for _ in window.prepare(messages):
            pass
        await window.task
        events = [event async for event in window.prepare(messages)]
        assert [event["state"] for event in events] == ["completed"]
        assert [event async for event in window.prepare(messages)] == []
        assert calls == 1
    finally:
        await window.close()


def test_consumed_pdf_images_offload_immediately_while_unread_images_remain():
    consumed_img = {
        "role": "user",
        "content": [
            {"type": "text", "text": "以下是 pdf_reader 返回的原始 PDF 页图，请结合分析。"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBBB"}},
        ],
        "_agent_image_meta": {"file_id": "f1", "file_name": "财报.pdf", "pages": [3, 4]},
    }
    unread_img = {
        "role": "user",
        "content": [
            {"type": "text", "text": "以下是 pdf_reader 返回的原始 PDF 页图，请结合分析。"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,CCCC"}},
        ],
        "_agent_image_meta": {"file_id": "f1", "file_name": "财报.pdf", "pages": [5]},
    }
    messages = [
        {"role": "system", "content": "系统"},
        {"role": "user", "content": "核对第 3-5 页印章"},
        *_group(0, 50),
        consumed_img,
        *_group(1, 50),
        unread_img,
    ]
    before_tokens = estimate_tokens(messages)
    count = offload_consumed_images(messages)
    after_tokens = estimate_tokens(messages)

    assert count == 1
    assert after_tokens < before_tokens - 2500
    assert isinstance(messages[4]["content"], str)
    assert "file_id=f1" in messages[4]["content"] and "3-4" in messages[4]["content"]
    assert messages[-1] == unread_img


def test_observation_masking_uses_hysteresis_keeps_coordinates_and_exempts_protected_tools():
    table_payload = json.dumps({
        "file_id": "f1", "file_name": "合同.pdf", "table_index": 2,
        "table_name": "付款计划", "page_num": "8",
        "table_content": "|期次|金额|\n|---|---|\n" + "|1|100万|\n" * 300,
        "truncated": False,
    }, ensure_ascii=False)
    err_payload = json.dumps({"error": "未找到关键词 " + "详细说明" * 200}, ensure_ascii=False)
    calc_payload = json.dumps({"expression": "1+1", "result": "2", "note": "x" * 1200}, ensure_ascii=False)
    skill_payload = "Skill 正文" + "详细规范" * 300
    fresh_payload = json.dumps({
        "file_id": "f1", "file_name": "合同.pdf", "section_index": 5,
        "title": "违约责任", "content": "最新原文" * 400,
    }, ensure_ascii=False)

    messages = [
        {"role": "system", "content": "系统"},
        {"role": "user", "content": "核对付款计划"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c_skill", "function": {"name": "activate_skill", "arguments": '{"name":"document-research"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c_skill", "content": skill_payload, "_agent_skill_inline": "document-research"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c_table", "function": {"name": "read_table", "arguments": '{"file_id":"f1","table_index":2}'}},
            {"id": "c_err", "function": {"name": "search_context", "arguments": '{"file_ids":["f1"],"keywords":["不存在"]}'}},
            {"id": "c_calc", "function": {"name": "calculator", "arguments": '{"expression":"1+1"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c_table", "content": table_payload},
        {"role": "tool", "tool_call_id": "c_err", "content": err_payload},
        {"role": "tool", "tool_call_id": "c_calc", "content": calc_payload},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c_fresh", "function": {"name": "read_section", "arguments": '{"file_id":"f1","section_index":5}'}},
        ]},
        {"role": "tool", "tool_call_id": "c_fresh", "content": fresh_payload},
    ]

    # 未达到滞回触发线时，一条也不修改（保护 KV Cache）
    assert mask_old_observations(
        messages, keep_recent_groups=1, trigger_tokens=999_999, target_tokens=100,
    ) == 0

    before = estimate_tokens(messages)
    masked = mask_old_observations(
        messages, keep_recent_groups=1, trigger_tokens=100, target_tokens=100,
    )
    after = estimate_tokens(messages)

    assert masked == 1
    assert after < before
    # read_table 被折成带原生坐标的信封，且保留无损原文在 _agent_raw_content 供后续 L3 提取
    table_msg = messages[5]
    envelope = json.loads(table_msg["content"])
    assert envelope["masked"] is True
    assert envelope["file_id"] == "f1" and envelope["table_index"] == 2 and envelope["table_name"] == "付款计划"
    assert table_msg["_agent_raw_content"] == table_payload
    assert "100万" in serialize_for_summary([table_msg])
    # activate_skill / 报错 / calculator / 未消费的最新组全部豁免
    assert messages[3]["content"] == skill_payload
    assert messages[6]["content"] == err_payload
    assert messages[7]["content"] == calc_payload
    assert messages[9]["content"] == fresh_payload
    # 导出持久化模型状态时剥离 _agent_raw_content 且折叠内联 Skill 正文
    exported = remove_image_messages(messages)
    assert all(not any(k.startswith("_agent_") for k in msg) for msg in exported)
    assert json.loads(exported[3]["content"])["loaded_in_system_context"] is True


@pytest.mark.asyncio
async def test_anchored_incremental_ledger_places_memory_after_stable_skills_and_promotes_inline_skill():
    calls = []

    async def incremental_summarize(existing_ledger, delta_transcript, target_tokens):
        calls.append((existing_ledger, delta_transcript, target_tokens))
        return "## 1. 研究目标与文件范围\n- f1\n## 2. 已确认事实与证据索引\n- 保留旧值999与新值888"

    existing_mem = f"{MEMORY_MARKER}\n较早对话与工具证据台账（结构化增量记忆，需以当前原文证据核对）：\n## 2. 已确认事实与证据索引\n- 旧值999"
    messages = [
        {"role": "system", "content": "主系统指令"},
        {"role": "system", "content": "稳定 Skill A 正文"},
        {"role": "system", "content": existing_mem},
        {"role": "user", "content": "对比合同金额"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c_sk", "function": {"name": "activate_skill", "arguments": '{"name":"skill-b"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c_sk", "content": "Skill B 内联正文", "_agent_skill_inline": "skill-b"},
        *_group(1, 700),
        *_group(2, 700),
    ]
    window = ContextWindow(
        threshold_tokens=100,
        max_tokens=24000,
        recent_tool_rounds=1,
        summarize=incremental_summarize,
        enable_observation_masking=False,
        resolve_skill_message=lambda name: {"role": "system", "content": f"稳定 {name} 正文"},
    )
    try:
        async for _ in window.prepare(messages):
            pass
        assert window.task is not None
        await window.task
        event = window._apply_ready(messages)
        assert event and event["state"] == "completed"
        assert len(calls) == 1
        assert "旧值999" in calls[0][0]
        assert "EVIDENCE_1" in calls[0][1] and "旧值999" not in calls[0][1]
        # 布局验证：主系统 -> 稳定 Skill A -> 升格后的稳定 Skill B -> 动态 memory
        system_msgs = [m["content"] for m in messages if m["role"] == "system"]
        assert system_msgs[0] == "主系统指令"
        assert system_msgs[1] == "稳定 Skill A 正文"
        assert system_msgs[2] == "稳定 skill-b 正文"
        assert system_msgs[3].startswith(MEMORY_MARKER)
    finally:
        await window.close()


@pytest.mark.asyncio
async def test_force_compaction_batches_multiple_groups_in_one_pass_and_protects_last_group():
    calls = 0

    async def summarize(_existing, _delta, _budget):
        nonlocal calls
        calls += 1
        return "## 2. 已确认事实与证据索引\n- 已汇总前几组"

    messages = [
        {"role": "system", "content": "系统"},
        {"role": "user", "content": "汇总全部金额"},
        *_group(0, 700),
        *_group(1, 700),
        *_group(2, 700),
        *_group(3, 400),
    ]
    # 设上限让前 3 组必须一次性批量切掉才能满足预算，但最后一组 (call_3) 可以保住。
    window = ContextWindow(
        threshold_tokens=100,
        max_tokens=1500,
        recent_tool_rounds=4,
        summarize=summarize,
        enable_observation_masking=False,
    )
    try:
        events = [e async for e in window.prepare(messages, overhead_tokens=300)]
        assert any(e["state"] == "waiting" for e in events)
        assert estimate_tokens(messages) + 300 <= 1500
        # 一次性批量切分到位，只触发 1 次摘要请求而非 3 次串行阻塞
        assert calls == 1
        assert [m.get("tool_call_id") for m in messages if m.get("role") == "tool"] == ["call_3"]
    finally:
        await window.close()


def test_calibration_ratio_adjusts_request_budget_smoothly_within_bounds():
    async def noop(_text):
        return ""

    window = ContextWindow(threshold_tokens=18000, max_tokens=24000, recent_tool_rounds=4, summarize=noop)
    assert window.calibration_ratio == 1.0
    # 忽略过小估算或非法实测
    assert window.record_actual_usage(100, 500) == 1.0
    assert window.record_actual_usage(1000, None) == 1.0
    # 首次校准直接生效且钳制在 [0.75, 1.50]
    assert window.record_actual_usage(1000, 2000) == 1.5
    # 后续按 EMA 平滑收敛
    next_ratio = window.record_actual_usage(1000, 1000)
    assert 1.2 < next_ratio < 1.5
    messages = [{"role": "user", "content": "测试问题" * 50}]
    raw = estimate_tokens(messages)
    calibrated = window.estimate_request_tokens(messages, tool_schema_tokens=200, reserved_output_tokens=1000)
    assert calibrated == round((raw + 200) * next_ratio) + 1000


def test_mask_completed_turns_folds_old_turn_tools_and_keeps_final_answer():
    old_tool = json.dumps({
        "file_id": "f1", "file_name": "标书.pdf", "section_index": 1,
        "title": "资格要求", "content": "资质原文" * 500,
    }, ensure_ascii=False)
    messages = [
        {"role": "system", "content": "系统"},
        {"role": "user", "content": "第一轮问题"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "function": {"name": "read_section", "arguments": '{"file_id":"f1","section_index":1}'}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": old_tool},
        {"role": "assistant", "content": "第一轮最终回答：要求一级资质。"},
        {"role": "user", "content": "第二轮追问：工期多久？"},
    ]
    masked = mask_completed_turns(messages, target_tokens=100)
    assert masked == 1
    assert json.loads(messages[3]["content"])["masked"] is True
    assert messages[4]["content"] == "第一轮最终回答：要求一级资质。"


def test_strip_stale_reasoning_keeps_only_latest_active_tool_thought():
    messages = [
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": None, "reasoning_content": "第一轮旧思考", "tool_calls": [{"id": "c1", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "结果1"},
        {"role": "assistant", "content": None, "reasoning_content": "第二轮活跃思考", "tool_calls": [{"id": "c2", "function": {"name": "y", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "结果2"},
    ]
    stripped = strip_stale_reasoning(messages)
    assert stripped == 1
    assert "reasoning_content" not in messages[1]
    assert messages[3]["reasoning_content"] == "第二轮活跃思考"
