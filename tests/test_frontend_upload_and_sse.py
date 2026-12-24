"""前端上传 3 并发池、Agent 后台流管控与标题轮询降频、日志 SSE 退避测试（Bug 54）。

通过 node --check 做语法校验，并在 Node.js vm 沙箱中加载真实的
ui/js/app.js、ui/js/agent.js、ui/js/log-viewer.js 验证核心行为。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0, f"Node 执行失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_frontend_js_syntax_check():
    """三个目标 JS 文件必须通过 node --check 语法检查。"""
    for rel in ("ui/js/app.js", "ui/js/agent.js", "ui/js/log-viewer.js"):
        proc = subprocess.run(
            ["node", "--check", rel],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"{rel} 语法检查失败:\n{proc.stderr}"


def test_app_upload_pool_concurrency_lock_type_and_cancel():
    """验证 MAX_CONCURRENT_UPLOADS=3、锁定 typeId、等待/上传中取消语义与补位。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

const xhrInstances = [];
let inFlight = 0;
let maxInFlight = 0;

class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v) { this.entries.push([k, v]); }
}

class FakeXHR {
  constructor() {
    this.method = '';
    this.url = '';
    this.headers = {};
    this.upload = {};
    this.status = 0;
    this.responseText = '';
    this.aborted = false;
    this.sent = false;
    this.finished = false;
    xhrInstances.push(this);
  }
  open(method, url) { this.method = method; this.url = url; }
  setRequestHeader(k, v) { this.headers[k] = v; }
  send(body) {
    this.sent = true;
    this.body = body;
    inFlight += 1;
    if (inFlight > maxInFlight) maxInFlight = inFlight;
  }
  _finishOnce(fn) {
    if (this.finished) return;
    this.finished = true;
    inFlight -= 1;
    fn();
  }
  resolveJson(status, payload) {
    this._finishOnce(() => {
      this.status = status;
      this.responseText = JSON.stringify(payload);
      if (this.onload) this.onload();
    });
  }
  failNetwork() {
    this._finishOnce(() => {
      if (this.onerror) this.onerror();
    });
  }
  abort() {
    this.aborted = true;
    this._finishOnce(() => {
      if (this.onabort) this.onabort();
    });
  }
}

let currentTypeId = 'type_a';
let idSeq = 0;
const toasts = [];
let loadFileListCalls = 0;
function makeDomNode(tagName = 'DIV') {
  const node = {
    tagName,
    className: '',
    textContent: '',
    _innerHTML: '',
    attrs: {},
    dataset: {},
    children: [],
    parentNode: null,
    style: {},
    classList: {
      contains(cls) { return node.className.split(/\s+/).includes(cls); },
    },
    get innerHTML() { return this._innerHTML; },
    set innerHTML(val) {
      this._innerHTML = String(val ?? '');
      if (this._innerHTML.includes('data-id=')) {
        const m = this._innerHTML.match(/data-id="([^"]*)"/);
        const cm = this._innerHTML.match(/class="([^"]*)"/);
        const child = makeDomNode('DIV');
        child._innerHTML = this._innerHTML;
        child.textContent = this._innerHTML.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
        if (m) {
          child.attrs['data-id'] = m[1];
          child.dataset.id = m[1];
        }
        if (cm) child.className = cm[1];
        this.children = [child];
        child.parentNode = this;
      } else {
        this.children = [];
      }
    },
    get firstElementChild() { return this.children[0] || null; },
    get nextElementSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'data-id') this.dataset.id = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, child);
      else this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    replaceChild(newChild, oldChild) {
      const idx = this.children.indexOf(oldChild);
      if (newChild.parentNode) newChild.parentNode.removeChild(newChild);
      newChild.parentNode = this;
      if (idx >= 0) this.children.splice(idx, 1, newChild);
      oldChild.parentNode = null;
      return oldChild;
    },
    querySelector(sel) {
      const m = sel.match(/^\[data-id="([^"]*)"\]$/);
      if (m) return this.children.find(c => c.attrs['data-id'] === m[1]) || null;
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener() {},
  };
  return node;
}

const queueEl = makeDomNode('DIV');
const fileInputEl = { value: 'dirty.pdf' };

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise,
  CSS: { escape: v => String(v) },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  CustomEvent: class CustomEvent { constructor(type, opts) { this.type = type; this.detail = opts && opts.detail; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    createElement: tag => makeDomNode(String(tag || 'DIV').toUpperCase()),
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Toast: {
    info: msg => toasts.push(['info', msg]),
    error: msg => toasts.push(['error', msg]),
    success: msg => toasts.push(['success', msg]),
  },
  API: {
    baseUrl: '',
    getCurrentTypeId: () => currentTypeId,
    _formatError: d => (typeof d === 'string' ? d : ''),
    getProcessing: async () => [],
    getFileStatus: async () => ({ progress: 'complete' }),
  },
  TypeParams: {
    promptForUpload: async () => ({ params: { year: '2026' }, parser: 'mineru' }),
  },
  QueueProgress: { updateCard() {} },
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/app.js', 'utf8')
  + '\n;globalThis.__App = App; globalThis.__MAX = MAX_CONCURRENT_UPLOADS; globalThis.__Utils = Utils; globalThis.__Toast = Toast;',
  sandbox,
);

const App = sandbox.__App;
sandbox.__Utils.generateId = () => `tmp_${++idSeq}`;
sandbox.__Toast.info = msg => toasts.push(['info', msg]);
sandbox.__Toast.error = msg => toasts.push(['error', msg]);
sandbox.__Toast.success = msg => toasts.push(['success', msg]);
App.els = { queueContainer: queueEl, fileInput: fileInputEl, fileListBody: { querySelector: () => null } };
App.loadFileList = () => { loadFileListCalls += 1; };

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  const files = Array.from({ length: 8 }, (_, i) => ({ name: `doc_${i + 1}.pdf` }));
  await App.handleFiles(files);

  const initialStages = Array.from(App.state.queue.values()).map(item => item.stage);
  const initialWaitingHtml = queueEl.children.some(c => c.textContent.includes('等待上传'));
  const initialXhrCount = xhrInstances.length;
  const initialActive = App.activeUploads;

  // 排队期间切换文档类型
  currentTypeId = 'type_b';

  // restoreProcessingQueue 与 pollQueueStatus 不应误删 waiting_upload 卡片
  await App.restoreProcessingQueue();
  const afterRestoreSize = App.state.queue.size;
  let statusCalledForTemp = false;
  sandbox.API.getFileStatus = async id => {
    if (String(id).startsWith('tmp_')) statusCalledForTemp = true;
    return { progress: 'complete' };
  };
  await App.pollQueueStatus();
  const afterPollSize = App.state.queue.size;

  // 取消 1 个排队中任务（tmp_5）：不应调用 xhr.abort()
  const beforeCancelQueuedXhrs = xhrInstances.length;
  App.cancelUpload('tmp_5');
  const queuedRemoved = !App.state.queue.has('tmp_5');
  const anyAbortedAfterQueuedCancel = xhrInstances.some(x => x.aborted);
  const afterCancelQueuedXhrs = xhrInstances.length;

  // 取消 1 个上传中任务（tmp_1 / xhr[0]）：应调用 xhr.abort() 并立刻补位第 4 个（tmp_4）
  App.cancelUpload('tmp_1');
  await flush();
  const firstAborted = xhrInstances[0].aborted;
  const xhrsAfterActiveCancel = xhrInstances.length;
  const activeAfterCancel = App.activeUploads;
  const cancelProducedFailureToast = toasts.some(([lvl, msg]) => lvl === 'error' && String(msg).includes('上传已取消'));

  // 模拟 xhr[1] 失败，应触发 upload_failed 并补位第 5 个（tmp_6）
  xhrInstances[1].failNetwork();
  await flush();
  const tmp2Stage = App.state.queue.get('tmp_2')?.stage;
  const xhrsAfterFail = xhrInstances.length;

  // 逐个完成剩余在途请求
  while (xhrInstances.some(x => !x.finished)) {
    const idx = xhrInstances.findIndex(x => !x.finished);
    xhrInstances[idx].resolveJson(200, { data: { file_id: `real_${idx}` } });
    await flush();
  }

  const allUrlsLockedToTypeA = xhrInstances.every(x => x.url.includes('type_id=type_a'));
  const allHaveXrwHeader = xhrInstances.every(x => x.headers['X-Requested-With'] === 'XMLHttpRequest');

  // 重复入队保护：上传中/排队中的相同 retryId 不得重复发请求
  App.uploadFile({ name: 'dup.pdf' }, 'dup_1', 'type_a', {}, 'mineru');
  App.uploadFile({ name: 'dup.pdf' }, 'dup_1', 'type_a', {}, 'mineru');
  const dupXhrCount = xhrInstances.filter(x => x.url.includes('type_id=type_a')).length - 7;
  xhrInstances.at(-1).resolveJson(200, { data: { file_id: 'real_dup' } });
  await flush();
  // 等待 300ms loadFileList 防抖窗口落定
  await new Promise(r => setTimeout(r, 350));

  console.log(JSON.stringify({
    maxConst: sandbox.__MAX,
    initialStages,
    initialWaitingHtml,
    initialXhrCount,
    initialActive,
    afterRestoreSize,
    afterPollSize,
    statusCalledForTemp,
    queuedRemoved,
    anyAbortedAfterQueuedCancel,
    beforeCancelQueuedXhrs,
    afterCancelQueuedXhrs,
    firstAborted,
    xhrsAfterActiveCancel,
    activeAfterCancel,
    cancelProducedFailureToast,
    tmp2Stage,
    xhrsAfterFail,
    totalXhrsFor8Minus1Cancelled: xhrInstances.length - 1,
    maxInFlight,
    finalActive: App.activeUploads,
    finalQueueLen: App.uploadQueue.length,
    allUrlsLockedToTypeA,
    allHaveXrwHeader,
    dupXhrCount,
    loadFileListCalls,
  }));
})();
"""
    res = _run_node(script)
    assert res["maxConst"] == 3
    assert res["initialStages"][:3] == ["uploading", "uploading", "uploading"]
    assert res["initialStages"][3:] == ["waiting_upload"] * 5
    assert res["initialWaitingHtml"] is True
    assert res["initialXhrCount"] == 3
    assert res["initialActive"] == 3
    assert res["afterRestoreSize"] == 8
    assert res["afterPollSize"] == 8
    assert res["statusCalledForTemp"] is False
    assert res["queuedRemoved"] is True
    assert res["anyAbortedAfterQueuedCancel"] is False
    assert res["beforeCancelQueuedXhrs"] == res["afterCancelQueuedXhrs"] == 3
    assert res["firstAborted"] is True
    assert res["xhrsAfterActiveCancel"] == 4
    assert res["activeAfterCancel"] == 3
    assert res["cancelProducedFailureToast"] is False
    assert res["tmp2Stage"] == "upload_failed"
    assert res["xhrsAfterFail"] == 5
    assert res["totalXhrsFor8Minus1Cancelled"] == 7
    assert res["maxInFlight"] == 3
    assert res["finalActive"] == 0
    assert res["finalQueueLen"] == 0
    assert res["allUrlsLockedToTypeA"] is True
    assert res["allHaveXrwHeader"] is True
    assert res["dupXhrCount"] == 1
    assert res["loadFileListCalls"] >= 1


def test_agent_background_run_limit_and_title_poll_backoff():
    """验证 Agent 最多 2 条后台流拦截第 3 条，以及标题轮询 3s/10次上限与隐藏暂停。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

function makeClassList(initial = []) {
  const s = new Set(initial);
  return {
    add(...a) { a.forEach(x => s.add(x)); },
    remove(...a) { a.forEach(x => s.delete(x)); },
    toggle(c, force) {
      if (force === undefined) {
        if (s.has(c)) { s.delete(c); return false; }
        s.add(c); return true;
      }
      if (force) s.add(c); else s.delete(c);
      return !!force;
    },
    contains(c) { return s.has(c); },
  };
}

function makeEl(id = '') {
  const listeners = {};
  const children = [];
  return {
    id,
    tagName: 'DIV',
    value: '',
    textContent: '',
    innerHTML: '',
    disabled: false,
    hidden: false,
    open: false,
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 100,
    dataset: {},
    style: { setProperty() {} },
    classList: makeClassList(),
    parentNode: null,
    get firstChild() { return children[0] || null; },
    get children() { return children; },
    addEventListener(type, fn) {
      listeners[type] = listeners[type] || [];
      listeners[type].push(fn);
    },
    dispatch(type, ev = {}) {
      (listeners[type] || []).forEach(fn => fn({ preventDefault() {}, target: this, ...ev }));
    },
    setAttribute() {},
    removeAttribute() {},
    getAttribute() { return ''; },
    append(...nodes) {
      for (const n of nodes) {
        if (n && n._isFragment) {
          this.append(...n.children.splice(0));
        } else if (n) {
          if (n.parentNode && Array.isArray(n.parentNode.children)) {
            const idx = n.parentNode.children.indexOf(n);
            if (idx >= 0) n.parentNode.children.splice(idx, 1);
          }
          n.parentNode = this;
          children.push(n);
        }
      }
    },
    insertBefore(node) { this.append(node); },
    replaceChildren(...nodes) { children.length = 0; this.append(...nodes); },
    remove() {
      if (this.parentNode && this.parentNode.children) {
        const i = this.parentNode.children.indexOf(this);
        if (i >= 0) this.parentNode.children.splice(i, 1);
      }
      this.parentNode = null;
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() {},
    select() {},
    closest() { return null; },
    contains() { return false; },
    getBoundingClientRect() { return { left: 0, right: 100, top: 0, bottom: 40, width: 100, height: 40 }; },
    getClientRects() { return []; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    requestSubmit() { this.dispatch('submit'); },
  };
}

const elMap = new Map();
const getEl = id => {
  if (!elMap.has(id)) {
    const el = makeEl(id);
    if (id === 'welcome-add-files') {
      const span = makeEl('welcome-add-files-span');
      el.querySelector = sel => (sel === 'span' ? span : null);
    }
    elMap.set(id, el);
  }
  return elMap.get(id);
};

// 假定时器（仅拦截 agent.js 的标题轮询与 toast，避免 setInterval 噪音）
let now = 0;
let timerSeq = 0;
const timers = new Map();
function fakeSetTimeout(fn, ms) {
  const id = ++timerSeq;
  timers.set(id, { id, fn, delay: Number(ms) || 0, due: now + (Number(ms) || 0) });
  return id;
}
function fakeClearTimeout(id) {
  timers.delete(id);
}
async function advanceTime(ms) {
  const target = now + ms;
  while (true) {
    let next = null;
    for (const t of timers.values()) {
      if (t.due <= target && (!next || t.due < next.due || (t.due === next.due && t.id < next.id))) {
        next = t;
      }
    }
    if (!next) break;
    timers.delete(next.id);
    now = next.due;
    next.fn();
    await new Promise(r => setImmediate(r));
  }
  now = target;
}

const docListeners = {};
const bodyEl = makeEl('body');
const docObj = {
  body: bodyEl,
  visibilityState: 'visible',
  hidden: false,
  activeElement: null,
  fullscreenElement: null,
  getElementById: id => getEl(id),
  createElement: () => makeEl(),
  createTextNode: text => ({ textContent: text }),
  createDocumentFragment: () => {
    const frag = {
      _isFragment: true,
      children: [],
      append(...nodes) {
        for (const n of nodes) {
          if (!n) continue;
          if (n.parentNode && Array.isArray(n.parentNode.children)) {
            const idx = n.parentNode.children.indexOf(n);
            if (idx >= 0) n.parentNode.children.splice(idx, 1);
          }
          n.parentNode = frag;
          frag.children.push(n);
        }
      },
    };
    return frag;
  },
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener(type, fn) {
    docListeners[type] = docListeners[type] || [];
    docListeners[type].push(fn);
  },
  emitVisibility(vis) {
    this.visibilityState = vis;
    this.hidden = (vis === 'hidden');
    (docListeners.visibilitychange || []).forEach(fn => fn());
  },
};

function makeSseStream() {
  const enc = new TextEncoder();
  let controllerRef = null;
  let closed = false;
  const queue = [];
  const waiters = [];
  return {
    push(eventObj) {
      const chunk = enc.encode(`data: ${JSON.stringify(eventObj)}\n\n`);
      if (waiters.length) waiters.shift()({ value: chunk, done: false });
      else queue.push(chunk);
    },
    close() {
      if (closed) return;
      closed = true;
      while (waiters.length) waiters.shift()({ value: undefined, done: true });
    },
    getReader() {
      return {
        read() {
          if (queue.length) return Promise.resolve({ value: queue.shift(), done: false });
          if (closed) return Promise.resolve({ value: undefined, done: true });
          return new Promise(resolve => waiters.push(resolve));
        },
        cancel() { closed = true; return Promise.resolve(); },
        releaseLock() {},
      };
    },
  };
}

const streamCalls = [];
const detailPollTimes = [];
const detailPollDelays = [];
const streams = [];
let conversationsData = [
  { conversation_id: 'c1', title: '对话1', updated_at: '2026-01-01T00:00:00Z' },
  { conversation_id: 'c2', title: '对话2', updated_at: '2026-01-01T00:00:00Z' },
  { conversation_id: 'c3', title: '对话3', updated_at: '2026-01-01T00:00:00Z' },
];

const fakeFetch = async (url, opts = {}) => {
  if (url === '/agent/stream') {
    const body = JSON.parse(opts.body || '{}');
    const stream = makeSseStream();
    streamCalls.push({ body, signal: opts.signal, stream });
    streams.push(stream);
    if (opts.signal) {
      opts.signal.addEventListener('abort', () => stream.close());
    }
    return { ok: true, status: 200, body: stream };
  }
  if (url.startsWith('/agent/conversations?')) {
    return { ok: true, status: 200, json: async () => ({ items: conversationsData, total: conversationsData.length }) };
  }
  if (url === '/agent/conversations/c1' || url === '/agent/conversations/c2' || url === '/agent/conversations/c3') {
    const cid = url.split('/').pop();
    return { ok: true, status: 200, json: async () => ({ conversation_id: cid, title: cid, files: [{ file_id: 'f1', file_name: 'a.pdf' }], history: [] }) };
  }
  if (url === '/agent/conversations/c_watch') {
    detailPollTimes.push(now);
    return { ok: true, status: 200, json: async () => ({ conversation_id: 'c_watch', title: '默认标题', title_edited: false }) };
  }
  if (url === '/agent/skills') {
    return { ok: true, status: 200, json: async () => ({ items: [] }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

const winObj = {
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener() {},
  fetch: undefined, // 跳过启动时自动 loadConversations
};

const sandbox = {
  console, Promise, TextEncoder, TextDecoder, AbortController, URLSearchParams, Map, Set, Date,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: () => 1,
  clearInterval() {},
  requestAnimationFrame: fn => fn(),
  queueMicrotask: fn => Promise.resolve().then(fn),
  window: winObj,
  document: docObj,
  fetch: fakeFetch,
  navigator: {},
};
vm.createContext(sandbox);
const agentSource = fs.readFileSync('ui/js/agent.js', 'utf8');
vm.runInContext(agentSource, sandbox);

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  // 先加载对话列表（通过点 load-more-conversations）
  getEl('load-more-conversations').dispatch('click');
  await flush();
  await flush();

  // 找到 c1/c2/c3 按钮
  const convButtons = () => getEl('conversation-list').children.filter(c => c.dataset && c.dataset.conversationId);
  const clickConv = async cid => {
    const btn = convButtons().find(b => b.dataset.conversationId === cid);
    btn.dispatch('click');
    await flush();
    await flush();
  };

  // 1) 在 c1 启动第 1 条流
  await clickConv('c1');
  getEl('question').value = 'q1';
  getEl('composer').dispatch('submit');
  await flush();
  streamCalls[0].stream.push({ type: 'conversation', conversation_id: 'c1', title: '对话1', title_generation_due: false });
  await flush();

  // 切到 c2（c1 转后台，bg=1），启动第 2 条流
  await clickConv('c2');
  getEl('question').value = 'q2';
  getEl('composer').dispatch('submit');
  await flush();
  streamCalls[1].stream.push({ type: 'conversation', conversation_id: 'c2', title: '对话2', title_generation_due: false });
  await flush();

  // 切到 c3（c2 转后台，bg=2），尝试启动第 3 条流 -> 应被拦截
  await clickConv('c3');
  getEl('question').value = 'q3';
  getEl('composer').dispatch('submit');
  await flush();
  const callsAfter3rdAttempt = streamCalls.length;
  const blockedToast = getEl('toast').textContent;
  const draftPreserved = getEl('question').value;

  // 2) 完成 c1 后台流 -> 释放配额 -> 在 c3 发起第 3 条流成功，同时触发标题轮询
  streamCalls[0].stream.push({ type: 'done', token_usage: null });
  streamCalls[0].stream.close();
  await flush();
  await flush();
  await clickConv('c3'); // 确保回到 c3
  getEl('question').value = 'q3_retry';
  getEl('composer').dispatch('submit');
  await flush();
  const callsAfterRelease = streamCalls.length;

  // 触发 c_watch 标题轮询
  streamCalls[2].stream.push({ type: 'conversation', conversation_id: 'c_watch', title: '默认标题', title_generation_due: true });
  await flush();
  await flush();
  const firstPollCount = detailPollTimes.length; // 立即第 1 次

  // 1000ms 时不应触发第 2 次（旧行为是 1000ms）
  await advanceTime(1000);
  const pollCountAt1s = detailPollTimes.length;

  // 满 3000ms 触发第 2 次
  await advanceTime(2000);
  const pollCountAt3s = detailPollTimes.length;

  // 切后台隐藏 15s：必须暂停，不得增加请求
  docObj.emitVisibility('hidden');
  await advanceTime(15000);
  const pollCountWhileHidden = detailPollTimes.length;

  // 切回可见：应立即恢复一次检查
  docObj.emitVisibility('visible');
  await flush();
  await flush();
  const pollCountOnResume = detailPollTimes.length;

  // 推进足够长时间（60s）：最多 10 次后停轮
  await advanceTime(60000);
  const totalPollCount = detailPollTimes.length;

  // 结束剩余流，避免悬空
  streamCalls.forEach(c => c.stream.close());

  console.log(JSON.stringify({
    callsAfter3rdAttempt,
    blockedToast,
    draftPreserved,
    callsAfterRelease,
    firstPollCount,
    pollCountAt1s,
    pollCountAt3s,
    pollCountWhileHidden,
    pollCountOnResume,
    totalPollCount,
  }));
})();
"""
    res = _run_node(script)
    assert res["callsAfter3rdAttempt"] == 2
    assert res["blockedToast"] == "当前已有 2 个后台对话在生成中，请等待完成或停止其中一个后再发起"
    assert res["draftPreserved"] == "q3"
    assert res["callsAfterRelease"] == 3
    assert res["firstPollCount"] == 1
    assert res["pollCountAt1s"] == 1
    assert res["pollCountAt3s"] == 2
    assert res["pollCountWhileHidden"] == 2
    assert res["pollCountOnResume"] == 3
    assert res["totalPollCount"] == 10


def test_agent_pending_background_run_without_id_counts_toward_limit():
    """未收到 conversation_id 就切走的流也必须计入 MAX_BACKGROUND_RUNS=2。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

function makeClassList() {
  const s = new Set();
  return { add(...a){a.forEach(x=>s.add(x));}, remove(...a){a.forEach(x=>s.delete(x));}, toggle(c,f){const v=f===undefined?!s.has(c):!!f; v?s.add(c):s.delete(c); return v;}, contains(c){return s.has(c);} };
}
function makeEl(id='') {
  const listeners = {}; const children = [];
  return {
    id, tagName:'DIV', value:'', textContent:'', innerHTML:'', disabled:false, hidden:false, open:false,
    scrollTop:0, scrollHeight:0, clientHeight:100, dataset:{}, style:{setProperty(){}}, classList:makeClassList(), parentNode:null,
    get firstChild(){return children[0]||null;}, get children(){return children;},
    addEventListener(t,f){(listeners[t]=listeners[t]||[]).push(f);},
    dispatch(t,e={}){(listeners[t]||[]).forEach(f=>f({preventDefault(){},target:this,...e}));},
    setAttribute(){}, removeAttribute(){}, getAttribute(){return '';},
    append(...ns){ns.forEach(n=>{if(n&&n._isFragment){this.append(...n.children.splice(0));}else if(n){if(n.parentNode&&Array.isArray(n.parentNode.children)){const i=n.parentNode.children.indexOf(n);if(i>=0)n.parentNode.children.splice(i,1);}n.parentNode=this;children.push(n);}});},
    insertBefore(n){this.append(n);},
    replaceChildren(...ns){children.length=0;this.append(...ns);},
    remove(){if(this.parentNode&&Array.isArray(this.parentNode.children)){const i=this.parentNode.children.indexOf(this);if(i>=0)this.parentNode.children.splice(i,1);}this.parentNode=null;}, querySelector(){return null;}, querySelectorAll(){return [];},
    focus(){}, select(){}, closest(){return null;}, contains(){return false;},
    getBoundingClientRect(){return {left:0,right:100,top:0,bottom:40,width:100,height:40};}, getClientRects(){return [];},
    showModal(){this.open=true;}, close(){this.open=false;},
  };
}
const elMap = new Map();
const getEl = id => {
  if (!elMap.has(id)) {
    const el = makeEl(id);
    if (id === 'welcome-add-files') {
      const span = makeEl('welcome-add-files-span');
      el.querySelector = sel => (sel === 'span' ? span : null);
    }
    elMap.set(id, el);
  }
  return elMap.get(id);
};
const streams = [];
const fetchMock = async (url, opts={}) => {
  if (url === '/agent/stream') {
    const waiters = [];
    const s = { getReader: () => ({ read: () => new Promise(r => waiters.push(r)), cancel: async () => {}, releaseLock() {} }), close: () => waiters.forEach(w => w({ done: true })) };
    streams.push(s);
    return { ok: true, status: 200, body: s };
  }
  if (url.startsWith('/agent/conversations?')) {
    return { ok: true, status: 200, json: async () => ({ items: [{conversation_id:'c1',title:'1'},{conversation_id:'c2',title:'2'},{conversation_id:'c3',title:'3'}], total: 3 }) };
  }
  if (url.startsWith('/agent/files?')) {
    return { ok: true, status: 200, json: async () => ({ items: [{ file_id: 'f1', file_name: 'a.pdf' }], total: 1 }) };
  }
  const cid = url.split('/').pop();
  return { ok: true, status: 200, json: async () => ({ conversation_id: cid, title: cid, files: [{ file_id: 'f1', file_name: 'a.pdf' }], history: [] }) };
};
const sandbox = {
  console, Promise, TextEncoder, TextDecoder, AbortController, URLSearchParams, Map, Set, Date,
  setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
  requestAnimationFrame: fn => fn(),
  queueMicrotask: fn => Promise.resolve().then(fn),
  window: { setTimeout: () => 1, clearTimeout() {}, localStorage: { getItem: () => null, setItem() {} }, matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener() {} },
  document: {
    body: makeEl('body'), visibilityState: 'visible', hidden: false, getElementById: getEl,
    createElement: () => makeEl(), createTextNode: t => ({ textContent: t }),
    createDocumentFragment: () => {
      const frag = {
        _isFragment: true, children: [],
        append(...ns) { ns.forEach(n => { if (!n) return; if (n.parentNode && Array.isArray(n.parentNode.children)) { const i = n.parentNode.children.indexOf(n); if (i >= 0) n.parentNode.children.splice(i, 1); } n.parentNode = frag; frag.children.push(n); }); },
      };
      return frag;
    },
    querySelector: () => null, querySelectorAll: () => [], addEventListener() {},
  },
  fetch: fetchMock, navigator: {},
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/agent.js', 'utf8'), sandbox);
const flush = () => new Promise(r => setImmediate(r));
(async () => {
  getEl('load-more-conversations').dispatch('click'); await flush(); await flush();
  const clickConv = async cid => { getEl('conversation-list').children.find(b => b.dataset?.conversationId === cid).dispatch('click'); await flush(); await flush(); };
  // 1) 在 conversationId === null 的新会话中选文档并发出 q1，不推 conversation 事件直接切到 c2（触发 tempBackgroundKey）
  getEl('attach-files').dispatch('click'); await flush(); await flush();
  const checkbox = getEl('file-list').children[0].children[0];
  checkbox.checked = true;
  checkbox.dispatch('change');
  getEl('add-picker').dispatch('click'); await flush();
  getEl('question').value = 'q1'; getEl('composer').dispatch('submit'); await flush();
  // 2) 切到 c2（q1 无 conversation_id 也计入后台 1），发起 q2，不推事件切到 c3（bg=2）
  await clickConv('c2'); getEl('question').value = 'q2'; getEl('composer').dispatch('submit'); await flush();
  // 3) 切到 c3 尝试发起 q3 -> 应被拦截
  await clickConv('c3'); getEl('question').value = 'q3'; getEl('composer').dispatch('submit'); await flush();
  console.log(JSON.stringify({ streamCount: streams.length, toast: getEl('toast').textContent }));
})();
"""
    res = _run_node(script)
    assert res["streamCount"] == 2
    assert res["toast"] == "当前已有 2 个后台对话在生成中，请等待完成或停止其中一个后再发起"


def test_log_viewer_visibility_disconnect_exponential_backoff_and_auth():
    """验证日志查看器隐藏 30s 断开、切回重连、指数退避+抖动、10 次上限与 auth_required 停重连。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let now = 0;
let timerSeq = 0;
const timers = new Map();
const recordedDelays = [];

function fakeSetTimeout(fn, ms) {
  const id = ++timerSeq;
  const delay = Number(ms) || 0;
  recordedDelays.push(delay);
  timers.set(id, { id, fn, delay, due: now + delay });
  return id;
}
function fakeClearTimeout(id) {
  timers.delete(id);
}
function advance(ms) {
  const target = now + ms;
  while (true) {
    let next = null;
    for (const t of timers.values()) {
      if (t.due <= target && (!next || t.due < next.due || (t.due === next.due && t.id < next.id))) {
        next = t;
      }
    }
    if (!next) break;
    timers.delete(next.id);
    now = next.due;
    next.fn();
  }
  now = target;
}

const sources = [];
class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.closed = false;
    this.listeners = {};
    this.onerror = null;
    sources.push(this);
  }
  addEventListener(type, fn) {
    this.listeners[type] = this.listeners[type] || [];
    this.listeners[type].push(fn);
  }
  emit(type, data = {}) {
    (this.listeners[type] || []).forEach(fn => fn({ data: JSON.stringify(data) }));
  }
  triggerError() {
    if (this.onerror) this.onerror();
  }
  close() {
    this.closed = true;
  }
}

function makeEl(id = '') {
  const listeners = {};
  const children = [];
  return {
    id, value: '', textContent: '', innerHTML: '', className: '', title: '', dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatch(t, ev = {}) { (listeners[t] || []).forEach(fn => fn({ target: this, preventDefault() {}, ...ev })); },
    setAttribute(k, v) { this[k] = v; },
    removeAttribute(k) { delete this[k]; },
    appendChild(node) { children.push(node); this._lastChild = node; },
    querySelector(sel) {
      if (sel === '.runtime-log-reconnect-prompt') return children.find(c => c.className === 'runtime-log-reconnect-prompt') || null;
      return null;
    },
    querySelectorAll() { return []; },
    remove() {},
    _children: children,
  };
}

const els = {
  'runtime-log-file': makeEl('runtime-log-file'),
  'runtime-log-level': makeEl('runtime-log-level'),
  'runtime-log-tail': Object.assign(makeEl('runtime-log-tail'), { value: '200' }),
  'runtime-log-connect': makeEl('runtime-log-connect'),
  'runtime-log-pause': makeEl('runtime-log-pause'),
  'runtime-log-clear': makeEl('runtime-log-clear'),
  'runtime-log-copy': makeEl('runtime-log-copy'),
  'runtime-log-refresh': makeEl('runtime-log-refresh'),
  'runtime-log-status': makeEl('runtime-log-status'),
  'runtime-log-current-file': makeEl('runtime-log-current-file'),
  'runtime-log-count': makeEl('runtime-log-count'),
  'runtime-log-filters': makeEl('runtime-log-filters'),
  'runtime-log-container': makeEl('runtime-log-container'),
};

const docListeners = {};
const docObj = {
  visibilityState: 'visible',
  hidden: false,
  getElementById: id => els[id] || null,
  createElement: () => makeEl(),
  addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
  emitVisibility(vis) {
    this.visibilityState = vis;
    this.hidden = (vis === 'hidden');
    (docListeners.visibilitychange || []).forEach(fn => fn());
  },
};

let authLocked = 0;
let randomVal = 0.5;
const sandbox = {
  console, URLSearchParams, Promise,
  Math: Object.assign(Object.create(Math), { random: () => randomVal }),
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  EventSource: FakeEventSource,
  Auth: { lock: () => { authLocked += 1; } },
  Toast: { error() {}, info() {}, success() {} },
  Utils: { escapeHtml: s => String(s ?? '') },
  window: {},
  document: docObj,
  fetch: async () => ({ ok: true, json: async () => ({ code: 200, data: { items: [], current: 'app.log' } }) }),
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/log-viewer.js', 'utf8') + '\n;globalThis.__LV = LogViewer;',
  sandbox,
);
const LV = sandbox.__LV;
LV.init();

(async () => {
  // 1) 激活并快速重连：不得出现双连接
  LV.active = true;
  LV.connect();
  const s1 = sources[0];
  LV.connect();
  const s2 = sources[1];
  const s1ClosedOnRapidReconnect = s1.closed;

  // 2) 隐藏 29.999s 不断开，满 30s 主动断开；切回可见立即重连补拉尾部
  docObj.emitVisibility('hidden');
  advance(29999);
  const closedBefore30s = s2.closed;
  advance(1);
  const closedAt30s = s2.closed;
  const sourceAfterHiddenDisconnect = LV.source;
  docObj.emitVisibility('visible');
  const reconnectedCountAfterVisible = sources.length;
  const visibleReconnectUrl = sources[2].url;

  // 3) 固定 random=0.5 验证精确退避基值 1000->2000->4000->8000->16000->30000（共 10 次重连）
  recordedDelays.length = 0;
  const retryDelays = [];
  for (let i = 0; i < 10; i++) {
    const cur = sources.at(-1);
    cur.triggerError();
    const closedOnErr = cur.closed;
    if (!closedOnErr) throw new Error('onerror 未主动关闭 EventSource');
    const delay = recordedDelays.at(-1);
    retryDelays.push(delay);
    advance(delay);
  }
  // 第 10 次重连也失败 -> 超上限，不再调度新 timer
  const timersBeforeLimit = timers.size;
  const sourcesAtLimit = sources.length;
  sources.at(-1).triggerError();
  const timersAfterLimit = timers.size;
  advance(60000);
  const sourcesAfterWait = sources.length;
  const limitStatusText = els['runtime-log-status'].textContent;
  const hasReconnectPrompt = !!els['runtime-log-container'].querySelector('.runtime-log-reconnect-prompt');

  // 点击重连提示按钮 -> 重置计数并立即建连
  els['runtime-log-container'].dispatch('click', {
    target: { closest: sel => (sel === '[data-log-action="reconnect"]' ? {} : null) },
  });
  const sourcesAfterManualClick = sources.length;
  const attemptsAfterManualClick = LV.reconnectAttempts;

  // 4) 抖动范围 ±20%（random=0 -> 0.8x, random=1 -> 1.2x）
  randomVal = 0;
  const jitterMin1s = LV.computeReconnectDelay(0);
  randomVal = 1;
  const jitterMax1s = LV.computeReconnectDelay(0);

  // 5) auth_required 立即停止重连（不消耗重试次数）
  LV.reconnectAttempts = 3;
  const authSource = sources.at(-1);
  authSource.emit('auth_required');
  const authSourceClosed = authSource.closed;
  const authTimers = timers.size;
  const attemptsAfterAuth = LV.reconnectAttempts;
  advance(60000);
  const sourcesAfterAuthWait = sources.length;

  console.log(JSON.stringify({
    s1ClosedOnRapidReconnect,
    closedBefore30s,
    closedAt30s,
    sourceAfterHiddenDisconnect,
    reconnectedCountAfterVisible,
    visibleReconnectUrl,
    retryDelays,
    timersBeforeLimit,
    sourcesAtLimit,
    timersAfterLimit,
    sourcesAfterWait,
    limitStatusText,
    hasReconnectPrompt,
    sourcesAfterManualClick,
    attemptsAfterManualClick,
    jitterMin1s,
    jitterMax1s,
    authLocked,
    authSourceClosed,
    authTimers,
    attemptsAfterAuth,
    sourcesAfterAuthWait,
  }));
})();
"""
    res = _run_node(script)
    assert res["s1ClosedOnRapidReconnect"] is True
    assert res["closedBefore30s"] is False
    assert res["closedAt30s"] is True
    assert res["sourceAfterHiddenDisconnect"] is None
    assert res["reconnectedCountAfterVisible"] == 3
    assert "tail=200" in res["visibleReconnectUrl"]
    assert res["retryDelays"] == [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000, 30000, 30000]
    assert res["timersBeforeLimit"] == 0
    assert res["timersAfterLimit"] == 0
    assert res["sourcesAtLimit"] == res["sourcesAfterWait"] == 13
    assert res["limitStatusText"] == "连接已断开，点击重连"
    assert res["hasReconnectPrompt"] is True
    assert res["sourcesAfterManualClick"] == 14
    assert res["attemptsAfterManualClick"] == 0
    assert res["jitterMin1s"] == 800
    assert res["jitterMax1s"] == 1200
    assert res["authLocked"] == 1
    assert res["authSourceClosed"] is True
    assert res["authTimers"] == 0
    assert res["attemptsAfterAuth"] == 0
    assert res["sourcesAfterAuthWait"] == 14
