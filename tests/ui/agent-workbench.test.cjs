// 覆盖研究工作台的异步边界，防止旧请求污染新研究或丢失文件选择。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

function setup() {
  const html = fs.readFileSync(path.join(__dirname, '../../xijuan_agent/ui/agent.html'), 'utf8');
  const script = fs.readFileSync(path.join(__dirname, '../../ui/js/agent.js'), 'utf8');
  const dom = new JSDOM(html, { url: 'http://localhost/agent', runScripts: 'outside-only', pretendToBeVisual: true });
  const w = dom.window;
  w.TextDecoder = TextDecoder;
  w.matchMedia = () => ({ matches: false, addEventListener() {} });
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new w.Event('close')); };
  w.eval(script.replace(/\}\)\(\);\s*$/, 'window.agentTest = { state, els, handleEvent, createAssistantMessage, renderReferences, renderAnswer, hydrateMermaidBlocks, formatDuration, tokenUsageSummary, submit, clearConversation, consumeStream, loadFiles, loadConversations, loadConversation, loadSkillCatalog, saveConversationTitle, watchConversationTitle, renderConversationList, addSelectedFiles, syncComposer, removeFile }; })();'));
  return { dom, w, ...w.agentTest };
}
const file = (id, name = `研究文档${id}.pdf`) => ({ file_id: id, file_name: name, create_time: '2026-11-17T10:00:00' });
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
function stream(events, split = false) {
  const encoded = new TextEncoder().encode(events.map(event => `data: ${JSON.stringify(event)}\r\n\r\n`).join(''));
  return new Response(new ReadableStream({ start(controller) {
    if (split) for (let i = 0; i < encoded.length; i += 7) controller.enqueue(encoded.slice(i, i + 7));
    else controller.enqueue(encoded);
    controller.close();
  } }), { headers: { 'Content-Type': 'text/event-stream' } });
}

test('无文档时发送会打开选择器并保留研究问题', async () => {
  const x = setup();
  try {
    let requests = 0;
    x.w.fetch = async () => { requests++; return Response.json({ items: [], total: 0 }); };
    x.els.question.value = '请核对收入数据';
    await x.submit({ preventDefault() {} });
    assert.equal(x.els['file-picker'].open, true);
    assert.equal(x.els.question.value, '请核对收入数据');
    assert.equal(x.state.hasStarted, false);
    assert.equal(requests, 1);
    await new Promise(resolve => setImmediate(resolve));
  } finally { x.dom.window.close(); }
});

test('SSE 分块解析保留中文、工具结果、历史和最终 Markdown', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a')];
    x.els.question.value = '比较两项指标';
    const requests = [];
    const history = [{ role: 'user', content: '比较两项指标' }, { role: 'assistant', content: '完整回答' }];
    x.w.fetch = async (url, options) => {
      requests.push({ url, ...options });
      return stream([
        { type: 'context_ready', files: [file('a')] },
        { type: 'context_window', estimated_request_tokens: 12000, max_tokens: 24000 },
        { type: 'tool_call_delta', round: 1, index: 0, name_delta: 'read_', arguments_delta: '{' },
        { type: 'tool_call_delta', round: 1, index: 0, name_delta: 'table', arguments_delta: '}' },
        { type: 'tool_call', round: 1, index: 0, tool_call_id: 'call-a', name: 'read_table', arguments: { file_id: 'a', table_index: 0 } },
        { type: 'tool_result', round: 1, tool_call_id: 'call-a', name: 'read_table', content: '{"value":12}' },
        { type: 'token', text: '## 数据核对\n\n**结论**：金额一致。\n\n| 指标 | 结果 |\n| --- | --- |\n| 收入 | 12 |' },
        { type: 'history_state', messages: history },
        { type: 'done', token_usage: {
          actual: { total_tokens: 100 }, estimated: { total_tokens: 90 },
          actual_calls: 1, estimated_calls: 1,
          actual_total_known_calls: 1, estimated_total_known_calls: 1,
        } },
      ], true);
    };
    await x.submit({ preventDefault() {} });
    assert.deepEqual(JSON.parse(requests[0].body).file_ids, ['a']);
    assert.equal(requests[0].headers['X-Requested-With'], 'XMLHttpRequest');
    assert.equal(x.els['chat-inner'].querySelectorAll('.tool-card').length, 1);
    assert.equal(x.els['chat-inner'].querySelector('.tool-state').textContent, '已完成');
    assert.equal(x.els['chat-inner'].querySelector('.tool-name').textContent, '表格精读');
    assert.equal(x.els['chat-inner'].querySelector('.tool-id').textContent, 'read_table');
    assert.equal(x.els['chat-inner'].querySelectorAll('.answer-text table td').length, 2);
    assert.match(x.els['chat-inner'].querySelector('.agent-token-usage').textContent, /共 100 实际 tokens（1 次调用） · 含 90 估算 tokens（1 次调用） · 耗时 /);
    assert.equal(x.els['context-usage'].textContent, '当前请求 · 约 50%');
    assert.equal(Object.hasOwn(JSON.parse(requests[0].body), 'history'), false);
    assert.equal(x.state.controller, null);
    assert.equal(x.els['export-chat'].disabled, false);
    x.els.question.value = '继续核对';
    await x.submit({ preventDefault() {} });
    assert.equal(Object.hasOwn(JSON.parse(requests[1].body), 'history'), false);
  } finally { x.dom.window.close(); }
});

test('历史写入失败时显示服务端的持久化错误，不降级为连接中断', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a')];
    x.els.question.value = '读取证据';
    x.w.fetch = async () => stream([
      { type: 'persistence_error', message: '研究记录未能完整保存，本轮已停止。' },
    ]);
    await x.submit({ preventDefault() {} });
    assert.match(x.els['chat-inner'].querySelector('.error-note').textContent, /研究记录未能完整保存/);
    assert.equal(x.els['conversation-status'].textContent, '记录保存失败');
  } finally { x.dom.window.close(); }
});

test('新会话 SSE 返回 ID 和标题，服务端完成持久化后更新最近对话', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a')]; x.els.question.value = '核对付款期限';
    x.w.fetch = async (url, options = {}) => {
      if (url === '/agent/stream') return stream([
        { type: 'conversation', conversation_id: 'conversation-1', title: '核对付款期限', title_generation_due: true },
        { type: 'conversation_title', conversation_id: 'conversation-1', title: '付款期限核对' },
        { type: 'token', text: '期限为 30 天。' },
        { type: 'history_state', messages: [{ role: 'user', content: '核对付款期限' }, { role: 'assistant', content: '期限为 30 天。' }] },
        { type: 'done' },
      ]);
      if (url === '/agent/conversations/conversation-1') return Response.json({ title: '付款期限核对', title_edited: false });
      return Response.json({ items: [{ conversation_id: 'conversation-1', title: '付款期限核对', updated_at: '2026-11-17T10:00:00' }], total: 1, page: 1, page_size: 30 });
    };

    await x.submit({ preventDefault() {} });
    assert.equal(x.state.conversationId, 'conversation-1');
    assert.equal(x.els['conversation-title'].textContent, '付款期限核对');
    assert.equal(x.state.transcript.length, 2);
    assert.equal(x.state.transcript[1].text, '期限为 30 天。');
  } finally { x.dom.window.close(); }
});

test('历史对话可恢复问答和引用，并通过标题编辑接口固定手动标题', async () => {
  const x = setup();
  try {
    x.w.fetch = async (url, options = {}) => {
      if (url.startsWith('/agent/conversations/conversation-2') && options.method === 'PATCH') {
        assert.deepEqual(JSON.parse(options.body), { title: '供应商付款期限' });
        return Response.json({ conversation_id: 'conversation-2', title: '供应商付款期限', title_edited: true });
      }
      if (url.startsWith('/agent/conversations/conversation-2')) return Response.json({
        conversation_id: 'conversation-2', title: '提取付款期限', title_edited: false,
        files: [file('a')], history: [
          { event_id: 1, turn_id: 'turn-1', type: 'message', payload: { role: 'user', text: '提取付款期限', files: [{ file_id: 'a', file_name: '研究文档a.pdf' }] } },
          { event_id: 2, turn_id: 'turn-1', type: 'token', payload: { text: '付款期限为 30 天。' } },
          { event_id: 3, turn_id: 'turn-1', type: 'context_window', payload: { estimated_tokens: 220, estimated_request_tokens: 250, max_tokens: 1000 } },
          { event_id: 4, turn_id: 'turn-1', type: 'done', payload: {} },
        ],
      });
      return Response.json({ items: [{ conversation_id: 'conversation-2', title: '供应商付款期限', updated_at: '2026-11-17T10:00:00' }], total: 1, page: 1, page_size: 30 });
    };

    await x.loadConversation('conversation-2');
    assert.equal(x.state.transcript.length, 2);
    assert.equal(x.state.conversationFiles[0].file_id, 'a');
    assert.equal(x.els['chat-inner'].querySelectorAll('.message').length, 2);
    assert.equal(x.els['context-meter'].getAttribute('aria-valuenow'), '25');
    assert.equal(x.els['context-meter'].hidden, false);
    assert.match(x.els['context-usage'].textContent, /最近请求/);
    x.els['edit-title'].click();
    assert.equal(x.els['title-input'].classList.contains('hidden'), false);
    x.els['title-input'].value = '供应商付款期限';
    await x.saveConversationTitle();
    assert.equal(x.els['conversation-title'].textContent, '供应商付款期限');
    assert.equal(x.els['edit-title'].disabled, false);
  } finally { x.dom.window.close(); }
});

test('时间线按 event_id 回放 Skill、工具、文件快照、思考和附件页图', async () => {
  const x = setup();
  try {
    const attachmentUrl = '/agent/conversations/timeline-1/attachments/17';
    x.w.fetch = async url => {
      if (url === '/agent/conversations/timeline-1') return Response.json({
        conversation_id: 'timeline-1', title: '付款条款核对', title_edited: false,
        files: [file('a', '付款协议.pdf')],
        history: [
          { event_id: 1, turn_id: 'turn-1', type: 'message', created_at: '2026-12-01T10:00:00', payload: {
            role: 'user', text: '核对付款期限', files: [{ file_id: 'a', file_name: '付款协议.pdf' }],
          } },
          { event_id: 2, turn_id: 'turn-1', type: 'thinking', payload: { round: 1, text: '先检查付款条款。' } },
          { event_id: 3, turn_id: 'turn-1', type: 'skill_activated', payload: { skill: {
            name: 'document-research', description: '选择文档检索方式', body: '先搜索后引用',
            allowed_tools: ['search_bm25'], content_hash: 'skill-hash',
          } } },
          { event_id: 4, turn_id: 'turn-1', type: 'tool_call', payload: {
            round: 1, tool_call_id: 'call-1', name: 'search_bm25',
            arguments: { file_ids: ['a'], query_text: '付款期限' },
          } },
          { event_id: 5, turn_id: 'turn-1', type: 'tool_result', payload: {
            round: 1, tool_call_id: 'call-1', name: 'search_bm25', content: '[{"page_num":4}]',
            images: [{ file_id: 'a', file_name: '付款协议.pdf', page: 4, mime_type: 'image/jpeg', attachment_id: 17, url: attachmentUrl }],
          } },
          { event_id: 6, turn_id: 'turn-1', type: 'context_window', payload: {
            estimated_tokens: 200, estimated_request_tokens: 250, max_tokens: 1000,
          } },
          { event_id: 7, turn_id: 'turn-1', type: 'token', payload: { text: '付款期限为 30 日。' } },
          { event_id: 8, turn_id: 'turn-1', type: 'done', created_at: '2026-12-01T10:01:24', payload: { duration_ms: 84000, token_usage: {
            actual: { prompt_tokens: 40, completion_tokens: 4, total_tokens: 44 }, estimated: { total_tokens: 0 },
            actual_calls: 2, estimated_calls: 0,
            actual_total_known_calls: 2, estimated_total_known_calls: 0,
          } } },
          { event_id: 9, turn_id: 'turn-1', type: 'model_state', payload: {
            messages: [{ role: 'assistant', content: 'must stay server-side' }], enabled_skills: [],
          } },
        ].reverse(),
      });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.loadConversation('timeline-1');
    const chat = x.els['chat-inner'];
    assert.equal(chat.querySelectorAll('.message').length, 2);
    assert.match(chat.querySelector('.message.user').textContent, /核对付款期限/);
    assert.match(chat.querySelector('.message-file-refs').textContent, /付款协议\.pdf/);
    assert.match(chat.querySelector('.thinking-body').textContent, /检查付款条款/);
    assert.match(chat.querySelector('.skill-activation').textContent, /document-research/);
    assert.equal(chat.querySelector('.tool-name').textContent, '关键词检索');
    assert.equal(chat.querySelector('.tool-id').textContent, 'search_bm25');
    assert.equal(chat.querySelector('.page-figure img').getAttribute('src'), attachmentUrl);
    assert.doesNotMatch(chat.textContent, /must stay server-side/);
    assert.match(chat.querySelector('.answer-text').textContent, /付款期限为 30 日/);
    assert.equal(chat.querySelector('.agent-token-usage').textContent, '共 44 tokens（输入 40 · 输出 4 · 2 次调用） · 耗时 1 min 24 s');
    assert.equal(x.els['context-usage'].textContent, '最近请求 · 约 25%');
    assert.equal(x.els['conversation-status'].textContent, '研究完成');
  } finally { x.dom.window.close(); }
});

test('后续轮次未结束时，历史状态不沿用之前轮次的完成状态', async () => {
  const x = setup();
  try {
    x.w.fetch = async url => {
      if (url === '/agent/conversations/multi-turn') return Response.json({
        conversation_id: 'multi-turn', title: '多轮研究', title_edited: false, files: [],
        history: [
          { event_id: 1, turn_id: 'turn-1', type: 'message', payload: { role: 'user', text: '第一轮问题', files: [] } },
          { event_id: 2, turn_id: 'turn-1', type: 'token', payload: { text: '第一轮回答' } },
          { event_id: 3, turn_id: 'turn-1', type: 'done', payload: {} },
          { event_id: 4, turn_id: 'turn-2', type: 'message', payload: { role: 'user', text: '第二轮问题', files: [] } },
          { event_id: 5, turn_id: 'turn-2', type: 'token', payload: { text: '尚未完成的回答' } },
        ],
      });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };
    await x.loadConversation('multi-turn');
    assert.equal(x.els['conversation-status'].textContent, '研究未完成');
    assert.equal([...x.els['chat-inner'].querySelectorAll('.research-status')].at(-1).dataset.phase, 'done');
  } finally { x.dom.window.close(); }
});

test('Skills 目录从服务端动态载入名称和描述', async () => {
  const x = setup();
  try {
    const calls = [];
    x.w.fetch = async url => {
      calls.push(url);
      return Response.json([{ name: 'document-research', description: '按需选择文档检索工具并读取证据。' }]);
    };
    await x.loadSkillCatalog();
    assert.deepEqual(calls, ['/agent/skills']);
    assert.equal(x.els['skill-catalog'].querySelector('.skill-catalog-name').textContent, 'document-research');
    assert.match(x.els['skill-catalog'].textContent, /按需选择文档检索工具/);
  } finally { x.dom.window.close(); }
});

test('导出引用文档列表时会移除文件名中的图片 data URL', () => {
  const x = setup();
  try {
    let parts;
    x.w.Blob = class { constructor(value) { parts = value; } };
    x.w.URL.createObjectURL = () => 'blob:agent-export';
    x.w.URL.revokeObjectURL = () => {};
    x.state.conversationFiles = [file('sensitive', 'data:image/png;base64,VEVTVFNFQ1JFVA==.pdf')];
    x.state.transcript = [{ role: 'user', text: '读取文件' }];
    x.els['export-chat'].disabled = false;
    x.els['export-chat'].click();
    const exported = parts.join('');
    assert.doesNotMatch(exported, /data:image\/png;base64,VEVTVFNFQ1JFVA==/);
    assert.match(exported, /\[image data hidden\]/);
  } finally { x.dom.window.close(); }
});

test('切回尚未完成的对话时恢复流式回答并继续接收 token', async () => {
  const x = setup();
  try {
    const streamStarted = deferred();
    let streamController;
    const liveResponse = new Response(new ReadableStream({ start(controller) {
      streamController = controller;
      streamStarted.resolve();
    } }), { headers: { 'Content-Type': 'text/event-stream' } });
    const emit = event => streamController.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`));
    x.state.conversations = [{ conversation_id: 'history-1', title: '历史对话', updated_at: '2026-11-17T10:00:00' }];
    x.renderConversationList();
    x.state.conversationFiles = [file('a')]; x.els.question.value = '正在研究的问题';
    let runningConversationDetailRequests = 0;
    x.w.fetch = async url => {
      if (url === '/agent/stream') return liveResponse;
      if (url === '/agent/conversations/history-1') return Response.json({
        conversation_id: 'history-1', title: '历史对话', messages: [{ role: 'user', text: '历史问题' }],
        file_ids: [], files: [], context_usage: null,
      });
      if (url === '/agent/conversations/running-1') {
        runningConversationDetailRequests++;
        return Response.json({
          conversation_id: 'running-1', title: '正在研究的问题',
          messages: [{ role: 'user', text: '正在研究的问题' }], file_ids: ['a'], files: [file('a')],
        });
      }
      if (url.startsWith('/agent/conversations?')) return Response.json({ items: [
        { conversation_id: 'running-1', title: '正在研究的问题', updated_at: '2026-11-17T10:01:00' },
        { conversation_id: 'history-1', title: '历史对话', updated_at: '2026-11-17T10:00:00' },
      ], total: 2, page: 1, page_size: 30 });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    const request = x.submit({ preventDefault() {} });
    const run = x.state.currentRun;
    await streamStarted.promise;
    emit({ type: 'conversation', conversation_id: 'running-1', title: '正在研究的问题', title_generation_due: false });
    emit({ type: 'token', text: '第一段回答。' });
    await new Promise(resolve => setImmediate(resolve));
    const historyButton = x.els['conversation-list'].querySelector('[data-conversation-id="history-1"]');
    assert.equal(historyButton.disabled, false);
    historyButton.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(run.detached, true);
    assert.equal(x.state.conversationId, 'history-1');
    assert.equal(x.els['conversation-title'].textContent, '历史对话');
    assert.equal(x.els['context-usage'].textContent, '暂无记录');
    assert.equal(x.els['context-meter'].hidden, true);

    emit({ type: 'token', text: '后台继续生成。' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(run.view.answer.textContent, '第一段回答。后台继续生成。');
    assert.doesNotMatch(x.els['chat-inner'].textContent, /后台继续生成/);

    x.els['conversation-list'].querySelector('[data-conversation-id="running-1"]').click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(x.state.conversationId, 'running-1');
    assert.equal(run.detached, false);
    assert.equal(x.els['chat-inner'].querySelector('.answer-text').textContent, '第一段回答。后台继续生成。');
    assert.equal(runningConversationDetailRequests, 0);

    emit({ type: 'token', text: '切回后仍在流式输出。' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(x.els['chat-inner'].querySelector('.answer-text').textContent, '第一段回答。后台继续生成。切回后仍在流式输出。');
    emit({ type: 'done' });
    streamController.close();
    await request;
    assert.deepEqual(Array.from(x.state.transcript, item => item.text), ['正在研究的问题', '第一段回答。后台继续生成。切回后仍在流式输出。']);
    assert.equal(x.state.backgroundRuns.has('running-1'), false);
  } finally { x.dom.window.close(); }
});

test('后台回答在历史详情加载期间结束时不抢回当前对话', async () => {
  const x = setup();
  try {
    const streamStarted = deferred();
    const historyDetail = deferred();
    let streamController;
    const liveResponse = new Response(new ReadableStream({ start(controller) {
      streamController = controller;
      streamStarted.resolve();
    } }), { headers: { 'Content-Type': 'text/event-stream' } });
    const emit = event => streamController.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`));
    x.state.conversations = [{ conversation_id: 'history-1', title: '历史对话', updated_at: '2026-11-17T10:00:00' }];
    x.renderConversationList();
    x.state.conversationFiles = [file('a')]; x.els.question.value = '后台问题';
    x.w.fetch = async url => {
      if (url === '/agent/stream') return liveResponse;
      if (url === '/agent/conversations/history-1') return historyDetail.promise;
      if (url.startsWith('/agent/conversations?')) return Response.json({ items: [
        { conversation_id: 'running-1', title: '后台问题', updated_at: '2026-11-17T10:01:00' },
        { conversation_id: 'history-1', title: '历史对话', updated_at: '2026-11-17T10:00:00' },
      ], total: 2, page: 1, page_size: 30 });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    const request = x.submit({ preventDefault() {} });
    await streamStarted.promise;
    emit({ type: 'conversation', conversation_id: 'running-1', title: '后台问题' });
    emit({ type: 'token', text: '部分答案' });
    await new Promise(resolve => setImmediate(resolve));
    const loading = x.loadConversation('history-1');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(x.state.conversationLoadTarget, 'history-1');
    assert.equal(x.state.conversationDetailLoading, true);

    emit({ type: 'done' });
    streamController.close();
    await request;
    assert.equal(x.state.conversationLoadTarget, 'history-1');
    assert.equal(x.state.conversationId, 'running-1');
    assert.equal(x.state.conversationDetailLoading, true);

    historyDetail.resolve(Response.json({
      conversation_id: 'history-1', title: '历史对话',
      messages: [{ role: 'user', text: '历史问题' }], file_ids: [], files: [],
    }));
    await loading;
    assert.equal(x.state.conversationId, 'history-1');
    assert.equal(x.els['conversation-title'].textContent, '历史对话');
  } finally { x.dom.window.close(); }
});

test('标题异步生成晚于回答时会轮询详情并更新当前标题', async () => {
  const x = setup();
  try {
    let detailCalls = 0;
    x.state.conversationId = 'conversation-title';
    x.w.setTimeout = callback => { queueMicrotask(callback); return 1; };
    x.w.fetch = async url => {
      if (url === '/agent/conversations/conversation-title') {
        detailCalls++;
        return Response.json({ title: detailCalls < 2 ? '首问生成的规则标题' : '付款期限核对', title_edited: false });
      }
      return Response.json({ items: [{ conversation_id: 'conversation-title', title: '付款期限核对' }], total: 1, page: 1, page_size: 30 });
    };

    await x.watchConversationTitle({ conversationId: 'conversation-title' }, '首问生成的规则标题');
    assert.equal(detailCalls, 2);
    assert.equal(x.els['conversation-title'].textContent, '付款期限核对');
  } finally { x.dom.window.close(); }
});

test('开启新研究会丢弃尚未返回的历史详情', async () => {
  const x = setup();
  try {
    const pending = deferred();
    x.w.fetch = async () => pending.promise;
    const loading = x.loadConversation('conversation-old');
    assert.equal(x.state.conversationDetailLoading, true);
    x.els.question.value = '新问题';
    x.state.conversationFiles = [file('a')];
    x.syncComposer();
    assert.equal(x.els['send-button'].disabled, true);

    x.clearConversation();
    pending.resolve(Response.json({
      conversation_id: 'conversation-old', title: '旧对话',
      messages: [{ role: 'user', text: '旧问题' }], file_ids: [], files: [],
    }));
    await loading;

    assert.equal(x.state.conversationId, null);
    assert.equal(x.state.conversationDetailLoading, false);
    assert.equal(x.els['conversation-title'].textContent, '文档研究');
    assert.equal(x.els['chat-inner'].querySelectorAll('.message').length, 0);
  } finally { x.dom.window.close(); }
});

test('流提前结束会明确提示不完整，而不是维持永久执行状态', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a')]; x.els.question.value = '核对';
    x.w.fetch = async () => stream([{ type: 'token', text: '部分回答' }]);
    await x.submit({ preventDefault() {} });
    assert.match(x.els['chat-inner'].querySelector('.error-note').textContent, /连接提前结束/);
    assert.equal(x.state.controller, null);
    assert.equal(x.els['chat-inner'].querySelector('.answer-text').textContent, '部分回答');
    assert.equal(x.els['chat-inner'].querySelector('.research-status').dataset.phase, 'done');
  } finally { x.dom.window.close(); }
});

test('停止研究会保留部分回答并恢复输入状态', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a')]; x.els.question.value = '阅读';
    x.w.fetch = (url, options) => new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new x.w.DOMException('停止', 'AbortError'))));
    const request = x.submit({ preventDefault() {} });
    const run = x.state.currentRun;
    x.handleEvent(run, { type: 'token', text: '已经找到的依据' });
    x.els['stop-button'].click(); await request;
    assert.equal(x.state.controller, null);
    assert.equal(run.view.answer.textContent, '已经找到的依据');
    assert.equal(x.els['conversation-status'].textContent, '已停止');
    assert.equal(run.view.progress.dataset.phase, 'done');
  } finally { x.dom.window.close(); }
});

test('清空后晚到的旧请求不能关闭新请求或写入旧历史', async () => {
  const x = setup();
  try {
    const old = deferred(), current = deferred();
    const requests = [];
    x.w.fetch = (_url, options = {}) => { requests.push(options); return old.promise; };
    x.state.conversationFiles = [file('old')]; x.els.question.value = '旧问题';
    const first = x.submit({ preventDefault() {} });
    const oldRun = x.state.currentRun;
    x.clearConversation();
    x.w.fetch = (_url, options = {}) => { requests.push(options); return current.promise; };
    x.state.conversationFiles = [file('new')]; x.els.question.value = '新问题';
    const second = x.submit({ preventDefault() {} }); const controller = x.state.controller;
    x.handleEvent(oldRun, { type: 'history_state', messages: [{ role: 'assistant', content: '不应写入' }] });
    old.resolve(stream([{ type: 'done' }])); await first;
    assert.equal(x.state.controller, controller);
    assert.equal(requests.every(options => !options.body || !Object.hasOwn(JSON.parse(options.body), 'history')), true);
    assert.equal(x.els['chat-inner'].querySelectorAll('.message').length, 2);
    current.resolve(stream([{ type: 'token', text: '新回答' }, { type: 'done' }])); await second;
    assert.equal(x.els['chat-inner'].querySelector('.answer-text').textContent, '新回答');
  } finally { x.dom.window.close(); }
});

test('文件搜索的慢旧响应不会覆盖新的结果', async () => {
  const x = setup();
  try {
    const old = deferred(), current = deferred(); let count = 0;
    x.w.fetch = () => count++ ? current.promise : old.promise;
    x.els['file-search'].value = '旧关键词'; const first = x.loadFiles();
    x.els['file-search'].value = '新关键词'; const second = x.loadFiles();
    current.resolve(Response.json({ items: [file('new')], total: 1 })); await second;
    old.resolve(Response.json({ items: [file('old')], total: 1 })); await first;
    assert.match(x.els['file-list'].textContent, /研究文档new/);
    assert.doesNotMatch(x.els['file-list'].textContent, /研究文档old/);
    assert.equal(x.state.pickerLoading, false);
  } finally { x.dom.window.close(); }
});

test('跨搜索选择的文档都能加入研究，开始对话后不移除历史依赖', async () => {
  const x = setup();
  try {
    x.w.fetch = async () => Response.json({ items: [file('a')], total: 1 });
    await x.loadFiles();
    const first = x.els['file-list'].querySelector('input'); first.checked = true; first.dispatchEvent(new x.w.Event('change'));
    x.w.fetch = async () => Response.json({ items: [file('b')], total: 1 });
    x.els['file-search'].value = 'b'; await x.loadFiles();
    const second = x.els['file-list'].querySelector('input'); second.checked = true; second.dispatchEvent(new x.w.Event('change'));
    x.addSelectedFiles();
    assert.deepEqual(Array.from(x.state.conversationFiles, f => f.file_id), ['a', 'b']);
    x.removeFile('a'); assert.equal(x.state.conversationFiles.length, 1);
    x.state.hasStarted = true; x.removeFile('b'); assert.equal(x.state.conversationFiles.length, 1);
  } finally { x.dom.window.close(); }
});

test('达到 20 份时禁选额外文件，取消选择后恢复', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = Array.from({ length: 19 }, (_, i) => file(`existing-${i}`));
    x.w.fetch = async () => Response.json({ items: [file('a'), file('b')], total: 2 }); await x.loadFiles();
    const [a, b] = x.els['file-list'].querySelectorAll('input');
    a.checked = true; a.dispatchEvent(new x.w.Event('change')); assert.equal(b.disabled, true);
    a.checked = false; a.dispatchEvent(new x.w.Event('change')); assert.equal(b.disabled, false);
  } finally { x.dom.window.close(); }
});

test('答案格式化把 HTML 当文本处理，代码中的 Markdown 不误解析', () => {
  const x = setup();
  try {
    const output = x.renderAnswer('# 研究结论\n\n<script>alert(1)</script>\n\n<img src=x onerror=alert(1)>\n\n`**原样保留**`\n\n- **有依据**\n- 第二项');
    const holder = x.w.document.createElement('div'); holder.innerHTML = output;
    assert.equal(holder.querySelectorAll('script,img').length, 0);
    assert.equal(holder.querySelector('code').textContent, '**原样保留**');
    assert.equal(holder.querySelectorAll('li').length, 2);
    assert.equal(holder.querySelector('h2').textContent, '研究结论');
  } finally { x.dom.window.close(); }
});

test('表格里的转义和代码竖线不会丢失数值，列数异常时保留原文', () => {
  const x = setup();
  try {
    const holder = x.w.document.createElement('div');
    holder.innerHTML = x.renderAnswer('| 指标 | 数值 |\n| --- | --- |\n| A\\|B | 12 |\n| `C|D` | 34 |');
    assert.deepEqual([...holder.querySelectorAll('td')].map(cell => cell.textContent), ['A|B', '12', 'C|D', '34']);
    const malformed = '| 指标 | 数值 |\n| --- | --- |\n| 多出 | 一列 | 56 |';
    holder.innerHTML = x.renderAnswer(malformed);
    assert.equal(holder.querySelectorAll('table').length, 0);
    assert.equal(holder.textContent, malformed);
  } finally { x.dom.window.close(); }
});

test('第二个工具直接返回错误时，仍按 delta 的调用 ID 关联正确证据', () => {
  const x = setup();
  try {
    const run = { view: x.createAssistantMessage(), toolCards: new Map() };
    x.handleEvent(run, { type: 'tool_call_delta', round: 1, index: 0, id: 'first', name_delta: 'read_table' });
    x.handleEvent(run, { type: 'tool_call_delta', round: 1, index: 1, id: 'second', name_delta: 'read_section' });
    x.handleEvent(run, { type: 'tool_call', round: 1, index: 0, tool_call_id: 'first', name: 'read_table', arguments: {} });
    x.handleEvent(run, { type: 'tool_result', round: 1, tool_call_id: 'first', content: '{"value":12}' });
    x.handleEvent(run, { type: 'tool_result', round: 1, tool_call_id: 'second', content: '{"error":"invalid arguments"}' });
    const cards = [...run.view.evidence.querySelectorAll('.tool-card')];
    assert.equal(cards.length, 2);
    assert.equal(cards[0].querySelector('.tool-state').textContent, '已完成');
    assert.equal(cards[1].querySelector('.tool-state').textContent, '未完成');
    assert.match(cards[1].textContent, /invalid arguments/);
  } finally { x.dom.window.close(); }
});

test('HTTP 409 rejection rolls back optimistic messages and restores the original draft', async () => {
  const x = setup();
  try {
    const selectedFiles = [file('a', 'research.pdf')];
    const previousTranscript = [
      { role: 'user', text: 'prior question', files: [{ file_id: 'a', file_name: 'research.pdf' }] },
      { role: 'assistant', text: 'prior answer' },
    ];
    const errorMessage = 'This conversation is already processing another request.';
    x.w.fetch = async (url) => {
      if (url === '/agent/conversations/conversation-1') return Response.json({
        conversation_id: 'conversation-1', title: 'Existing conversation', title_edited: false, files: selectedFiles,
        history: [
          { event_id: 1, turn_id: 'turn-1', type: 'message', payload: { role: 'user', text: 'prior question', files: selectedFiles } },
          { event_id: 2, turn_id: 'turn-1', type: 'token', payload: { text: 'prior answer' } },
          { event_id: 3, turn_id: 'turn-1', type: 'done', payload: {} },
        ],
      });
      if (url === '/agent/stream') return Response.json({ detail: errorMessage }, { status: 409 });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.loadConversation('conversation-1');
    const messageCount = x.els['chat-inner'].querySelectorAll('.message').length;
    const draft = '  follow-up question  ';
    x.els.question.value = draft;
    await x.submit({ preventDefault() {} });

    assert.deepEqual(JSON.parse(JSON.stringify(x.state.transcript)), previousTranscript);
    assert.equal(x.els['chat-inner'].querySelectorAll('.message').length, messageCount);
    assert.equal(x.els.question.value, draft);
    assert.deepEqual(x.state.conversationFiles, selectedFiles);
    assert.equal(x.state.conversationId, 'conversation-1');
    assert.equal(x.els['conversation-title'].textContent, 'Existing conversation');
    assert.equal(x.els.toast.textContent, errorMessage);
    assert.equal(x.els.toast.classList.contains('hidden'), false);
    assert.equal(x.els['conversation-status'].textContent, '\u8bf7\u6c42\u5931\u8d25');
    assert.equal(x.state.controller, null);
  } finally { x.dom.window.close(); }
});

test('cancelled event reopens with stopped status', async () => {
  const x = setup();
  try {
    x.w.fetch = async (url) => {
      if (url === '/agent/conversations/conversation-cancelled') return Response.json({
        conversation_id: 'conversation-cancelled', title: 'Cancelled research', title_edited: false, files: [],
        history: [
          { event_id: 1, turn_id: 'turn-cancelled', type: 'message', payload: { role: 'user', text: 'question', files: [] } },
          { event_id: 2, turn_id: 'turn-cancelled', type: 'token', payload: { text: 'partial answer' } },
          { event_id: 3, turn_id: 'turn-cancelled', type: 'cancelled', payload: { message: 'Research stopped' } },
        ],
      });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.loadConversation('conversation-cancelled');

    assert.equal(x.els['conversation-status'].textContent, '\u5df2\u505c\u6b62');
  } finally { x.dom.window.close(); }
});

test('cancelled event records the partial answer with a stopped outcome', async () => {
  const x = setup();
  try {
    x.w.fetch = async (url) => {
      if (url === '/agent/conversations/conversation-cancelled') return Response.json({
        conversation_id: 'conversation-cancelled', title: 'Cancelled research', title_edited: false, files: [],
        history: [
          { event_id: 1, turn_id: 'turn-cancelled', type: 'message', payload: { role: 'user', text: 'question', files: [] } },
          { event_id: 2, turn_id: 'turn-cancelled', type: 'token', payload: { text: 'partial answer' } },
          { event_id: 3, turn_id: 'turn-cancelled', type: 'cancelled', payload: { message: 'Research stopped' } },
        ],
      });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.loadConversation('conversation-cancelled');

    assert.deepEqual(JSON.parse(JSON.stringify(x.state.transcript)), [
      { role: 'user', text: 'question', files: [] },
      { role: 'assistant', text: 'partial answer', outcome: '\u7814\u7a76\u5df2\u505c\u6b62' },
    ]);
  } finally { x.dom.window.close(); }
});

test('流式生成过程中实时渲染 Markdown 且半截表格不闪烁', async () => {
  const x = setup();
  try {
    const streamStarted = deferred();
    let streamController;
    const liveResponse = new Response(new ReadableStream({ start(controller) {
      streamController = controller;
      streamStarted.resolve();
    } }), { headers: { 'Content-Type': 'text/event-stream' } });
    const emit = event => streamController.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`));
    x.state.conversationFiles = [file('a')];
    x.els.question.value = '汇总关键数据';
    x.w.fetch = async url => {
      if (url === '/agent/stream') return liveResponse;
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    const request = x.submit({ preventDefault() {} });
    await streamStarted.promise;

    emit({ type: 'token', text: '## 核心结论\n\n**总额**：100 万元。\n- 第一项' });
    await new Promise(resolve => setImmediate(resolve));
    const answer = x.els['chat-inner'].querySelector('.answer-text');
    assert.equal(answer.classList.contains('rendered'), true);
    assert.equal(answer.querySelector('h3').textContent, '核心结论');
    assert.equal(answer.querySelector('strong').textContent, '总额');
    assert.equal(answer.querySelectorAll('li').length, 1);
    assert.equal(x.els['chat-inner'].querySelectorAll('.answer-actions').length, 0);

    emit({ type: 'token', text: '\n\n| 指标 | 2024 | 2025 |\n| --- |' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(answer.querySelectorAll('pre').length, 0);

    emit({ type: 'token', text: ' --- | --- |\n| 收入 | 100' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(answer.querySelectorAll('pre').length, 0);
    assert.equal(answer.querySelectorAll('table thead th').length, 3);
    assert.deepEqual([...answer.querySelectorAll('table tbody td')].map(cell => cell.textContent), ['收入', '100', '']);

    emit({ type: 'token', text: ' | 120 |' });
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual([...answer.querySelectorAll('table tbody td')].map(cell => cell.textContent), ['收入', '100', '120']);

    emit({ type: 'done' });
    streamController.close();
    await request;
    assert.equal(x.els['chat-inner'].querySelectorAll('.answer-actions').length, 1);
    assert.deepEqual([...answer.querySelectorAll('table tbody td')].map(cell => cell.textContent), ['收入', '100', '120']);
  } finally { x.dom.window.close(); }
});

test('未终态历史轮次在回放结束后仍渲染已保存的 Markdown 正文', async () => {
  const x = setup();
  try {
    x.w.fetch = async url => {
      if (url === '/agent/conversations/conversation-incomplete') return Response.json({
        conversation_id: 'conversation-incomplete', title: '未完成对话', title_edited: false, files: [],
        history: [
          { event_id: 1, turn_id: 'turn-1', type: 'message', payload: { role: 'user', text: '查看摘要', files: [] } },
          { event_id: 2, turn_id: 'turn-1', type: 'token', payload: { text: '**已生成部分**内容' } },
        ],
      });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.loadConversation('conversation-incomplete');

    const answer = x.els['chat-inner'].querySelector('.answer-text');
    assert.equal(answer.classList.contains('rendered'), true);
    assert.equal(answer.querySelector('strong').textContent, '已生成部分');
    assert.equal(answer.textContent, '已生成部分内容');
  } finally { x.dom.window.close(); }
});

test('研究过程默认折叠且出错时自动展开，工具调用前旁白归档到思考过程不破坏首标题', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a', 'Deepseek.pdf')];
    x.els.question.value = '总结文档内容';
    x.w.fetch = async url => {
      if (url === '/agent/stream') return stream([
        { type: 'token', round: 1, text: '我会先激活文档研究技能，再阅读该文档的结构和内容。' },
        { type: 'tool_call_delta', round: 1, index: 0, id: 'call-skill', name_delta: 'activate_skill', arguments_delta: '{"name":"document-research"}' },
        { type: 'tool_call', round: 1, index: 0, tool_call_id: 'call-skill', name: 'activate_skill', arguments: { name: 'document-research' } },
        { type: 'skill_activated', skill: { name: 'document-research', description: '文档研究', allowed_tools: ['list_sections'] } },
        { type: 'tool_result', round: 1, tool_call_id: 'call-skill', name: 'activate_skill', content: '{"activated":"document-research"}' },
        { type: 'token', round: 2, text: '## 一、文档范围说明\n\n正文内容。\n\n---\n\n## 二、结论' },
        { type: 'done' },
      ]);
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.submit({ preventDefault() {} });
    const evidence = x.els['chat-inner'].querySelector('.research-evidence');
    const thinking = x.els['chat-inner'].querySelector('.thinking-body');
    const answer = x.els['chat-inner'].querySelector('.answer-text');
    assert.equal(evidence.open, false);
    assert.equal(evidence.querySelector('.tool-name').textContent, '激活技能');
    assert.equal(evidence.querySelector('.tool-id').textContent, 'activate_skill');
    assert.equal(evidence.querySelector('.skill-activation-tools').textContent, '已启用工具：章节目录');
    assert.match(thinking.textContent, /我会先激活文档研究技能/);
    assert.doesNotMatch(answer.textContent, /我会先激活文档研究技能/);
    assert.deepEqual([...answer.querySelectorAll('h3')].map(node => node.textContent), ['一、文档范围说明', '二、结论']);
    assert.equal(answer.querySelectorAll('hr').length, 1);
    assert.equal(x.state.transcript.at(-1).text, '## 一、文档范围说明\n\n正文内容。\n\n---\n\n## 二、结论');

    x.els.question.value = '触发错误展开研究过程';
    x.w.fetch = async url => {
      if (url === '/agent/stream') return stream([
        { type: 'error', message: '模型超时' },
      ]);
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };
    await x.submit({ preventDefault() {} });
    const evidences = x.els['chat-inner'].querySelectorAll('.research-evidence');
    assert.equal(evidences[1].open, true);
  } finally { x.dom.window.close(); }
});

test('Markdown 水平分隔线渲染为 hr，不影响表格分隔线与代码块', () => {
  const x = setup();
  try {
    const holder = x.w.document.createElement('div');
    holder.innerHTML = x.renderAnswer('第一段\n\n---\n\n***\n\n___\n\n```\n---\n```\n\n| 列 | 值 |\n| --- | --- |\n| A | 1 |');
    assert.equal(holder.querySelectorAll('hr').length, 3);
    assert.equal(holder.querySelector('pre code').textContent, '---');
    assert.equal(holder.querySelectorAll('table tbody td').length, 2);
  } finally { x.dom.window.close(); }
});

test('Token 用量与耗时格式化支持输入输出明细及 s / min / h 单位', () => {
  const x = setup();
  try {
    assert.equal(x.formatDuration(650), '0.7 s');
    assert.equal(x.formatDuration(4200), '4.2 s');
    assert.equal(x.formatDuration(18400), '18 s');
    assert.equal(x.formatDuration(60000), '1 min');
    assert.equal(x.formatDuration(84000), '1 min 24 s');
    assert.equal(x.formatDuration(3600000), '1 h');
    assert.equal(x.formatDuration(3912000), '1 h 5 min 12 s');

    assert.equal(
      x.tokenUsageSummary({
        actual: { prompt_tokens: 295120, completion_tokens: 11904, total_tokens: 307024 },
        estimated: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
        actual_calls: 9, estimated_calls: 0,
        actual_total_known_calls: 9, estimated_total_known_calls: 0,
      }, 84000),
      '共 307,024 tokens（输入 295,120 · 输出 11,904 · 9 次调用） · 耗时 1 min 24 s',
    );
    assert.equal(
      x.tokenUsageSummary({
        actual: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
        estimated: { prompt_tokens: 1000, completion_tokens: 200, total_tokens: 1200 },
        actual_calls: 0, estimated_calls: 2,
        actual_total_known_calls: 0, estimated_total_known_calls: 2,
      }, 4500),
      '约 1,200 估算 tokens（输入 1,000 · 输出 200 · 2 次调用） · 耗时 4.5 s',
    );
  } finally { x.dom.window.close(); }
});

test('围栏代码块渲染右上角复制按钮，点击复制原始代码并展示已复制反馈', async () => {
  const x = setup();
  try {
    let copiedText = null;
    Object.defineProperty(x.w.navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async text => { copiedText = text; } },
    });
    const view = x.createAssistantMessage();
    view.answer.innerHTML = x.renderAnswer('说明文字\n\n```json\n{"key": "<div>value</div>"}\n```\n\n结尾');
    const codeBlock = view.answer.querySelector('.code-block');
    assert.ok(codeBlock);
    const copyButton = codeBlock.querySelector('.code-copy-button');
    assert.ok(copyButton);
    assert.equal(codeBlock.querySelector('pre code').textContent, '{"key": "<div>value</div>"}');

    copyButton.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(copiedText, '{"key": "<div>value</div>"}');
    assert.equal(copyButton.dataset.copied, 'true');
    assert.match(copyButton.textContent, /已复制/);
    assert.equal(x.els.toast.textContent, '代码已复制');
  } finally { x.dom.window.close(); }
});

test('问题完成后自动加载推荐追问，点击可直接追问并移除旧推荐', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a', '采购合同.pdf')];
    x.els.question.value = '核对付款条款';
    const calls = [];
    let streamCount = 0;
    x.w.fetch = async (url, options = {}) => {
      calls.push({ url, method: options.method || 'GET', headers: options.headers || {}, body: options.body || null });
      if (url === '/agent/stream') {
        streamCount += 1;
        if (streamCount === 1) {
          return stream([
            { type: 'conversation', conversation_id: 'conv-sug', title: '核对付款条款', title_generation_due: false },
            { type: 'token', text: '付款期限为 30 日。' },
            { type: 'done', turn_id: 'turn-1' },
          ]);
        }
        return stream([
          { type: 'conversation', conversation_id: 'conv-sug', title: '核对付款条款', title_generation_due: false },
          { type: 'token', text: '违约金上限为合同总额的 10%。' },
          { type: 'done', turn_id: 'turn-2' },
        ]);
      }
      if (url === '/agent/conversations/conv-sug/suggestions') {
        const body = JSON.parse(options.body || '{}');
        if (body.turn_id === 'turn-1') {
          return Response.json({ turn_id: 'turn-1', questions: ['违约金是否存在上限约定？', '查看违约条款原始页图'] });
        }
        return Response.json({ turn_id: 'turn-2', questions: ['是否约定免责条款？'] });
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.submit({ preventDefault() {} });
    await new Promise(resolve => setImmediate(resolve));

    const sugCall = calls.find(c => c.url === '/agent/conversations/conv-sug/suggestions');
    assert.ok(sugCall);
    assert.equal(sugCall.method, 'POST');
    assert.equal(sugCall.headers['X-Requested-With'], 'XMLHttpRequest');
    assert.deepEqual(JSON.parse(sugCall.body), { turn_id: 'turn-1' });

    const items = [...x.els['chat-inner'].querySelectorAll('.follow-up-item')];
    assert.deepEqual(items.map(btn => btn.dataset.question), ['违约金是否存在上限约定？', '查看违约条款原始页图']);
    assert.equal(items[0].disabled, false);

    // 点击推荐问题直接发起下一轮追问
    items[0].click();
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));

    const streamCalls = calls.filter(c => c.url === '/agent/stream');
    assert.equal(streamCalls.length, 2);
    assert.equal(JSON.parse(streamCalls[1].body).question, '违约金是否存在上限约定？');
    // 旧推荐区已移除，仅保留新一轮推荐
    const sections = x.els['chat-inner'].querySelectorAll('.follow-up-section');
    assert.equal(sections.length, 1);
    assert.deepEqual([...sections[0].querySelectorAll('.follow-up-item')].map(btn => btn.dataset.question), ['是否约定免责条款？']);
  } finally { x.dom.window.close(); }
});

test('清空对话时取消在途推荐追问请求，且 409 回滚会恢复原推荐区', async () => {
  const x = setup();
  try {
    const pendingSuggestions = deferred();
    let aborted = false;
    x.state.conversationFiles = [file('a')];
    x.els.question.value = '首问';
    x.w.fetch = async (url, options = {}) => {
      if (url === '/agent/stream') {
        return stream([
          { type: 'conversation', conversation_id: 'conv-abort', title: '首问', title_generation_due: false },
          { type: 'token', text: '回答内容。' },
          { type: 'done', turn_id: 'turn-1' },
        ]);
      }
      if (url === '/agent/conversations/conv-abort/suggestions') {
        options.signal?.addEventListener('abort', () => { aborted = true; });
        return pendingSuggestions.promise;
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.submit({ preventDefault() {} });
    assert.equal(x.els['chat-inner'].querySelectorAll('.follow-up-section.is-loading').length, 1);
    x.clearConversation();
    assert.equal(aborted, true);
    pendingSuggestions.resolve(Response.json({ turn_id: 'turn-1', questions: ['迟到的推荐'] }));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(x.els['chat-inner'].querySelectorAll('.follow-up-section').length, 0);

    // 409 预检失败回滚时恢复原本显示的推荐区
    x.w.fetch = async url => {
      if (url === '/agent/conversations/conv-409') {
        return Response.json({
          conversation_id: 'conv-409', title: '已存在对话', title_edited: false, files: [file('a')],
          history: [
            { event_id: 1, turn_id: 'turn-1', type: 'message', payload: { role: 'user', text: '问题1', files: [file('a')] } },
            { event_id: 2, turn_id: 'turn-1', type: 'token', payload: { text: '回答1' } },
            { event_id: 3, turn_id: 'turn-1', type: 'done', payload: { turn_id: 'turn-1' } },
            { event_id: 4, turn_id: 'turn-1', type: 'suggested_questions', payload: { questions: ['继续核对A？'] } },
          ],
        });
      }
      if (url === '/agent/stream') return Response.json({ detail: '并发冲突' }, { status: 409 });
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };
    await x.loadConversation('conv-409');
    const section = x.els['chat-inner'].querySelector('.follow-up-section');
    assert.ok(section);
    x.els.question.value = '手动追问';
    await x.submit({ preventDefault() {} });
    assert.equal(section.classList.contains('hidden'), false);
    assert.equal(x.els['chat-inner'].querySelectorAll('.follow-up-item').length, 1);
  } finally { x.dom.window.close(); }
});

test('历史对话回放仅在最新完成轮次展示已持久化的推荐追问', async () => {
  const x = setup();
  try {
    x.w.fetch = async url => {
      if (url === '/agent/conversations/conv-history') {
        return Response.json({
          conversation_id: 'conv-history', title: '多轮历史', title_edited: false, files: [file('a')],
          history: [
            { event_id: 1, turn_id: 'turn-1', type: 'message', payload: { role: 'user', text: '第一问', files: [file('a')] } },
            { event_id: 2, turn_id: 'turn-1', type: 'token', payload: { text: '第一答' } },
            { event_id: 3, turn_id: 'turn-1', type: 'done', payload: { turn_id: 'turn-1' } },
            { event_id: 4, turn_id: 'turn-1', type: 'suggested_questions', payload: { questions: ['旧轮推荐应隐藏'] } },
            { event_id: 5, turn_id: 'turn-2', type: 'message', payload: { role: 'user', text: '第二问', files: [file('a')] } },
            { event_id: 6, turn_id: 'turn-2', type: 'token', payload: { text: '第二答' } },
            { event_id: 7, turn_id: 'turn-2', type: 'done', payload: { turn_id: 'turn-2' } },
            { event_id: 8, turn_id: 'turn-2', type: 'suggested_questions', payload: { questions: ['最新推荐A', '最新推荐B'] } },
          ],
        });
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    await x.loadConversation('conv-history');
    const sections = x.els['chat-inner'].querySelectorAll('.follow-up-section');
    assert.equal(sections.length, 1);
    assert.deepEqual([...sections[0].querySelectorAll('.follow-up-item')].map(btn => btn.dataset.question), ['最新推荐A', '最新推荐B']);
    assert.equal(sections[0].querySelector('.follow-up-item').disabled, false);
    assert.doesNotMatch(x.els['chat-inner'].textContent, /旧轮推荐应隐藏/);
  } finally { x.dom.window.close(); }
});

test('Mermaid 围栏流式防闪烁、严格安全渲染、缓存复用与源码切换/复制/放大/全屏/下载 SVG', async () => {
  const x = setup();
  try {
    let initConfig = null;
    let renderCalls = 0;
    x.w.mermaid = {
      initialize(cfg) { initConfig = cfg; },
      async render(id, code) {
        renderCalls += 1;
        return {
          svg: `<svg id="${id}" width="100%" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 320">`
            + `<style>#${id} &gt; g { fill: #eaf1e9; }</style>`
            + `<g class="edgePaths"><path d="M10,10 L100,100" /></g>`
            + `<g class="edgeLabels"><g class="edgeLabel"><foreignObject width="60" height="24"><div xmlns="http://www.w3.org/1999/xhtml"><span class="edgeLabel"><p>通过<br>复核&nbsp;OK</p></span></div></foreignObject></g></g>`
            + `<g class="nodes"><g class="node"><rect width="120" height="48"></rect><foreignObject width="110" height="40"><div xmlns="http://www.w3.org/1999/xhtml"><span class="nodeLabel"><p>${code.split('\n')[0]}<br>节点说明</p></span></div></foreignObject></g></g>`
            + `</svg>`,
        };
      },
    };
    let copiedText = null;
    Object.defineProperty(x.w.navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async text => { copiedText = text; } },
    });
    let downloadedBlobParts = null;
    x.w.Blob = class { constructor(parts) { downloadedBlobParts = parts; } };
    x.w.URL.createObjectURL = () => 'blob:mermaid-svg';
    x.w.URL.revokeObjectURL = () => {};

    let fullscreenElement = null;
    let requestFullscreenCalls = 0;
    let exitFullscreenCalls = 0;
    Object.defineProperty(x.w.document, 'fullscreenEnabled', { configurable: true, get: () => true });
    Object.defineProperty(x.w.document, 'fullscreenElement', { configurable: true, get: () => fullscreenElement });
    x.els['mermaid-preview-dialog'].requestFullscreen = async () => {
      requestFullscreenCalls += 1;
      fullscreenElement = x.els['mermaid-preview-dialog'];
      x.w.document.dispatchEvent(new x.w.Event('fullscreenchange'));
    };
    x.w.document.exitFullscreen = async () => {
      exitFullscreenCalls += 1;
      fullscreenElement = null;
      x.w.document.dispatchEvent(new x.w.Event('fullscreenchange'));
    };

    const assertValidDownloadedSvg = svgFile => {
      assert.match(svgFile, /^<\?xml version="1\.0" encoding="UTF-8"\?>/);
      assert.match(svgFile, /xmlns="http:\/\/www\.w3\.org\/2000\/svg"/);
      assert.doesNotMatch(svgFile, /<br\s*>/i);
      assert.doesNotMatch(svgFile, /&nbsp;/);
      assert.match(svgFile, /foreignObject p \{ margin: 0; line-height: 1\.45; \}/);
      const xmlDoc = new x.w.DOMParser().parseFromString(svgFile, 'image/svg+xml');
      assert.equal(xmlDoc.querySelector('parsererror'), null);
      assert.equal(xmlDoc.querySelectorAll('.node').length, 1);
      assert.equal(xmlDoc.querySelectorAll('foreignObject').length, 2);
      assert.equal(xmlDoc.documentElement.getAttribute('width'), '600');
      assert.equal(xmlDoc.documentElement.getAttribute('height'), '320');
    };

    const streamStarted = deferred();
    let streamController;
    const liveResponse = new Response(new ReadableStream({ start(controller) {
      streamController = controller;
      streamStarted.resolve();
    } }), { headers: { 'Content-Type': 'text/event-stream' } });
    const emit = event => streamController.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`));
    x.state.conversationFiles = [file('a')];
    x.els.question.value = '画出审批流程图';
    x.w.fetch = async url => {
      if (url === '/agent/stream') return liveResponse;
      return Response.json({ items: [], total: 0, page: 1, page_size: 30 });
    };

    const request = x.submit({ preventDefault() {} });
    await streamStarted.promise;

    // 1. 未闭合的 mermaid 围栏流式期间按普通代码块展示，不触发渲染
    emit({ type: 'token', text: '审批流程如下：\n\n```mermaid\nflowchart TD\nA["提交"] --> B["审批"]' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(renderCalls, 0);
    assert.equal(x.els['chat-inner'].querySelectorAll('.mermaid-block').length, 0);
    assert.equal(x.els['chat-inner'].querySelectorAll('.code-block').length, 1);

    // 2. 围栏闭合后触发严格模式渲染
    emit({ type: 'token', text: '\n```\n' });
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(renderCalls, 1);
    assert.equal(initConfig.securityLevel, 'strict');
    assert.equal(initConfig.startOnLoad, false);
    assert.equal(initConfig.suppressErrorRendering, true);

    // 3. 后续追加正文时命中 SVG 缓存，不再重复调用 mermaid.render()
    emit({ type: 'token', text: '\n补充说明：需要两级复核。' });
    emit({ type: 'done' });
    streamController.close();
    await request;
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(renderCalls, 1);

    const block = x.els['chat-inner'].querySelector('.mermaid-block');
    assert.ok(block);
    assert.equal(block.dataset.state, 'ready');
    assert.equal(block.dataset.view, 'diagram');
    assert.ok(block.querySelector('[data-mermaid-stage] svg'));

    // 4. 切换查看源码 / 查看图表
    const toggleBtn = block.querySelector('[data-mermaid-action="toggle"]');
    toggleBtn.click();
    assert.equal(block.dataset.view, 'source');
    assert.equal(toggleBtn.getAttribute('aria-pressed'), 'true');
    assert.match(toggleBtn.textContent, /图表/);
    toggleBtn.click();
    assert.equal(block.dataset.view, 'diagram');
    assert.equal(toggleBtn.getAttribute('aria-pressed'), 'false');

    // 5. 复制 Mermaid 源码
    const copyBtn = block.querySelector('[data-mermaid-action="copy"]');
    copyBtn.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(copiedText, 'flowchart TD\nA["提交"] --> B["审批"]');
    assert.equal(copyBtn.dataset.copied, 'true');

    // 6. 点击放大预览、缩放控制、全屏切换与从预览弹窗下载 SVG
    block.querySelector('[data-mermaid-action="zoom"]').click();
    const previewDialog = x.els['mermaid-preview-dialog'];
    const fullscreenBtn = x.els['mermaid-preview-fullscreen'];
    assert.equal(previewDialog.open, true);
    assert.equal(fullscreenBtn.getAttribute('aria-pressed'), 'false');
    assert.equal(previewDialog.classList.contains('is-fullscreen'), false);
    assert.equal(x.els['mermaid-zoom-reset'].textContent, '100%');
    x.els['mermaid-zoom-in'].click();
    assert.equal(x.els['mermaid-zoom-reset'].textContent, '125%');
    assert.equal(x.els['mermaid-preview-canvas'].querySelector('svg').style.width, '750px');

    // 从缩放后的预览弹窗下载，仍应输出合法 XML 且按 viewBox 重置导出尺寸
    downloadedBlobParts = null;
    x.els['mermaid-preview-download'].click();
    assert.ok(downloadedBlobParts);
    assertValidDownloadedSvg(downloadedBlobParts.join(''));

    // 进入全屏并验证原生 fullscreenchange 同步
    fullscreenBtn.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requestFullscreenCalls, 1);
    assert.equal(previewDialog.classList.contains('is-fullscreen'), true);
    assert.equal(previewDialog.dataset.fullscreen, 'true');
    assert.equal(fullscreenBtn.getAttribute('aria-pressed'), 'true');
    assert.match(fullscreenBtn.textContent, /退出全屏/);

    // 模拟浏览器按 Esc 退出原生全屏时同步按钮状态
    fullscreenElement = null;
    x.w.document.dispatchEvent(new x.w.Event('fullscreenchange'));
    assert.equal(previewDialog.classList.contains('is-fullscreen'), false);
    assert.equal(fullscreenBtn.getAttribute('aria-pressed'), 'false');
    assert.match(fullscreenBtn.textContent, /全屏/);

    // CSS 降级全屏模式下触发 cancel 事件时优先退出全屏且保持弹窗打开
    x.els['mermaid-preview-dialog'].requestFullscreen = async () => { throw new Error('fullscreen blocked'); };
    fullscreenBtn.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(previewDialog.classList.contains('is-fullscreen'), true);
    previewDialog.dispatchEvent(new x.w.Event('cancel', { cancelable: true }));
    assert.equal(previewDialog.open, true);
    assert.equal(previewDialog.classList.contains('is-fullscreen'), false);
    assert.equal(fullscreenBtn.getAttribute('aria-pressed'), 'false');

    // 重新全屏后直接关闭弹窗，再次打开应重置为非全屏
    x.els['mermaid-preview-dialog'].requestFullscreen = async () => {
      fullscreenElement = previewDialog;
      x.w.document.dispatchEvent(new x.w.Event('fullscreenchange'));
    };
    fullscreenBtn.click();
    await new Promise(resolve => setImmediate(resolve));
    x.els['mermaid-zoom-out'].click();
    assert.equal(x.els['mermaid-zoom-reset'].textContent, '100%');
    x.els['close-mermaid-preview'].click();
    await new Promise(resolve => setTimeout(resolve, 220));
    assert.equal(previewDialog.open, false);
    assert.ok(exitFullscreenCalls >= 1);

    block.querySelector('[data-mermaid-action="zoom"]').click();
    assert.equal(previewDialog.open, true);
    assert.equal(previewDialog.classList.contains('is-fullscreen'), false);
    assert.equal(fullscreenBtn.getAttribute('aria-pressed'), 'false');
    x.els['close-mermaid-preview'].click();

    // 7. 从卡片按钮下载 SVG 并校验证书级 XML 合法性
    downloadedBlobParts = null;
    block.querySelector('[data-mermaid-action="download"]').click();
    assert.ok(downloadedBlobParts);
    assertValidDownloadedSvg(downloadedBlobParts.join(''));
    assert.equal(x.els.toast.textContent, 'SVG 图表已下载');
  } finally { x.dom.window.close(); }
});

test('Mermaid 语法解析失败时优雅降级为源码展示并保留复制功能', async () => {
  const x = setup();
  try {
    x.w.mermaid = {
      initialize() {},
      async render() { throw new Error('Syntax error in text'); },
    };
    const view = x.createAssistantMessage();
    view.answer.innerHTML = x.renderAnswer('```mermaid\ninvalid syntax --->\n```');
    x.hydrateMermaidBlocks(view.answer);
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));

    const block = view.answer.querySelector('.mermaid-block');
    assert.ok(block);
    assert.equal(block.dataset.state, 'error');
    assert.equal(block.dataset.view, 'source');
    assert.equal(block.querySelector('.mermaid-error').classList.contains('hidden'), false);
    assert.equal(block.querySelector('[data-mermaid-action="toggle"]').disabled, true);
    assert.equal(block.querySelector('[data-mermaid-action="zoom"]').disabled, true);
    assert.equal(block.querySelector('[data-mermaid-action="download"]').disabled, true);
    assert.equal(block.querySelector('[data-mermaid-action="copy"]').disabled, false);
    assert.equal(block.querySelector('.mermaid-source pre code').textContent, 'invalid syntax --->');

    // 确认样式表显式覆盖全局 svg 18px 尺寸、清除节点内 p 的外边距，并支持预览弹窗全屏样式
    const css = fs.readFileSync(path.join(__dirname, '../../ui/css/agent.css'), 'utf8');
    assert.match(css, /\.mermaid-stage\s*>\s*svg\s*\{[^}]*width:\s*100%/);
    assert.match(css, /\.mermaid-stage\s+svg\s+p[^{]*\{[^}]*margin:\s*0/);
    assert.match(css, /\.mermaid-preview-dialog\.is-fullscreen[^{]*\{[^}]*width:\s*100vw[^}]*height:\s*100dvh/);
  } finally { x.dom.window.close(); }
});

test('工作台思考开关默认关闭不传 reasoning_effort，开启后可切换四档并随请求发送', async () => {
  const x = setup();
  try {
    x.state.conversationFiles = [file('a')];
    const bodies = [];
    x.w.fetch = async (url, options) => {
      if (url === '/agent/stream') {
        bodies.push(JSON.parse(options.body));
        return stream([{ type: 'token', text: '收到' }, { type: 'done' }]);
      }
      return Response.json({ items: [], total: 0 });
    };

    // 1. 默认未设定：仅显示“思考”按钮（不高亮），滑块收起，不传 reasoning_effort
    assert.equal(x.state.thinkingEnabled, false);
    assert.equal(x.els['thinking-control'].dataset.active, 'false');
    assert.equal(x.els['thinking-slider-panel'].hidden, true);
    x.els.question.value = '默认问题';
    await x.submit({ preventDefault() {} });
    assert.equal(Object.hasOwn(bodies[0], 'reasoning_effort'), false);

    // 2. 点击「思考」展开滑块，选择「高」档：“思考”高亮并传入 reasoning_effort = high
    x.els['thinking-toggle'].click();
    assert.equal(x.els['thinking-slider-panel'].hidden, false);
    x.els['thinking-control'].querySelector('[data-level="high"]').click();
    assert.equal(x.state.thinkingEnabled, true);
    assert.equal(x.state.thinkingLevel, 'high');
    assert.equal(x.els['thinking-control'].dataset.active, 'true');
    assert.equal(x.els['thinking-slider-panel'].style.getPropertyValue('--seg-pos'), '3');

    // 点击外部区域：滑块收起消失，但“思考”保持高亮（因当前为高）
    x.els.question.dispatchEvent(new x.w.Event('pointerdown', { bubbles: true }));
    assert.equal(x.els['thinking-slider-panel'].hidden, true);
    assert.equal(x.els['thinking-control'].dataset.active, 'true');

    x.els.question.value = '高强度思考问题';
    await x.submit({ preventDefault() {} });
    assert.equal(bodies[1].reasoning_effort, 'high');

    // 3. 再次点击「思考」展开并设为「关」（none）：“思考”不高亮，但发请求传入 reasoning_effort = none
    x.els['thinking-toggle'].click();
    assert.equal(x.els['thinking-slider-panel'].hidden, false);
    x.els['thinking-control'].querySelector('[data-level="none"]').click();
    assert.equal(x.state.thinkingLevel, 'none');
    assert.equal(x.els['thinking-control'].dataset.active, 'false');
    assert.equal(x.els['thinking-slider-panel'].style.getPropertyValue('--seg-pos'), '0');

    // 点击外部收起后提问
    x.els.question.dispatchEvent(new x.w.Event('pointerdown', { bubbles: true }));
    assert.equal(x.els['thinking-slider-panel'].hidden, true);
    x.els.question.value = '关闭思考问题';
    await x.submit({ preventDefault() {} });
    assert.equal(bodies[2].reasoning_effort, 'none');
  } finally { x.dom.window.close(); }
});
