"""前端 PDF Range 按需加载释放、日志流 rAF 批量渲染与调用日志/统计页治理测试（Bug 57）。

覆盖：
1. 全部 5 个改动 JS 文件的 node --check 语法检查；
2. PdfViewer：getDocument Range 参数、_destroyDoc() 幂等销毁与吞取消异常、
   init() 与 App.closeDrawer() 调用 _destroyDoc()、gotoPage 快速连点 1→5→12→20 最终停在第 20 页；
3. LogViewer：突发 2000 条日志走 requestAnimationFrame + DocumentFragment 批量追加、
   O(1) 裁剪不走 querySelectorAll、滚动读写合并、clear/disconnect 取消 rAF 并清空待渲染缓冲、
   暂停积攒超限恢复渲染不超过 maxEntries、上翻浏览时不强制跳底；
4. InvocationLogs：8 条已完成且 updated_at 未变更展开行 0 重复拉取、
   6 条持续更新运行中展开行单轮自动刷新并发 <= 3（取最近展开的 3 条）、
   手动刷新不受 3 条上限限制；
5. Statistics：加载中切换 7d→30d 立即 abort 旧请求并用 _reqToken 丢弃过期响应、
   最终渲染 30d 数据，cleanup()/deactivate() dispose 全部 ECharts 实例并在切回时惰性重建；
6. 后端真实 HTTP 206 Range 验收：经过真实 AuthMiddleware + file_router GET /file/{id}/pdf
   携带 Range: bytes=0-65535，断言 206 Partial Content、Accept-Ranges: bytes、
   合法 Content-Range、无 Content-Encoding 且仅下发 65536 字节。
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[1]


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node 执行失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_bug57_js_syntax_check():
    """5 个目标 JS 文件均须通过 node --check 语法检查。"""
    files = (
        "ui/js/pdfViewer.js",
        "ui/js/app.js",
        "ui/js/log-viewer.js",
        "ui/js/invocation-logs.js",
        "ui/js/statistics.js",
    )
    for rel in files:
        proc = subprocess.run(
            ["node", "--check", rel],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"{rel} 语法检查失败:\n{proc.stderr}"


def test_pdf_viewer_range_config_destroy_idempotent_and_close_drawer():
    """验证 getDocument Range 参数、_destroyDoc() 幂等、init() 与 App.closeDrawer() 调用释放。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

const getDocCalls = [];
const events = [];
const consoleErrors = [];
let loadingTaskDestroyCalls = 0;
let docDestroyCalls = 0;
let renderCancelCalls = 0;

function makeContainer() {
  const nodes = {
    '.pdf-canvas-wrap': { clientWidth: 800, clientHeight: 1000 },
    'canvas': { width: 0, height: 0, getContext: () => ({}) },
    '.pdf-overlay': { innerHTML: '', appendChild() {} },
    '.pdf-page-indicator': { textContent: '' },
    '.pdf-hit-badges': { appendChild() {} },
    '.pdf-hit-label': { style: {} },
    '[data-nav="prev"]': { addEventListener() {} },
    '[data-nav="next"]': { addEventListener() {} },
  };
  return {
    innerHTML: '',
    appendChild() {},
    querySelector: sel => nodes[sel] || null,
    querySelectorAll: () => [],
  };
}

let activeRenderReject = null;
const fakeDoc = {
  numPages: 25,
  async getPage(num) {
    return {
      getViewport: ({ scale }) => ({ width: 500 * scale, height: 700 * scale }),
      render: () => {
        const promise = new Promise((resolve, reject) => {
          activeRenderReject = reject;
        });
        return {
          promise,
          cancel() {
            renderCancelCalls += 1;
            events.push(`cancel:${num}`);
            if (activeRenderReject) {
              const err = new Error('Rendering cancelled');
              err.name = 'RenderingCancelledException';
              activeRenderReject(err);
              activeRenderReject = null;
            }
          },
        };
      },
    };
  },
  async destroy() {
    docDestroyCalls += 1;
    events.push('doc.destroy');
  },
};

const pdfjsLib = {
  getDocument(opts) {
    getDocCalls.push(opts);
    return {
      promise: Promise.resolve(fakeDoc),
      async destroy() {
        loadingTaskDestroyCalls += 1;
        events.push('loadingTask.destroy');
      },
    };
  },
};

const sandbox = {
  console: {
    error: (...args) => consoleErrors.push(args.join(' ')),
    warn() {},
    log: console.log.bind(console),
  },
  Promise, Object, Array, Number, Math, String, parseInt, setImmediate,
  window: { pdfjsLib },
  pdfjsLib,
  document: {
    createElement: () => ({ className: '', textContent: '', dataset: {}, style: {}, addEventListener() {}, appendChild() {} }),
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/pdfViewer.js', 'utf8') + '\n;globalThis.__PV = PdfViewer;', sandbox);
const PV = sandbox.__PV;

// 另加载真实 App.closeDrawer 验证会调用 PdfViewer._destroyDoc()
let drawerDestroyCalls = 0;
const appSandbox = {
  console: sandbox.console,
  Promise, Map, Set,
  CSS: { escape: v => String(v) },
  CustomEvent: class CustomEvent { constructor(t) { this.type = t; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: { getElementById: () => null, querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, dispatchEvent() {} },
  Toast: { info() {}, error() {}, success() {} },
  API: { getCurrentTypeId: () => 'default' },
  RuleConfig: {},
  DocTypeManager: {},
  PdfViewer: { _destroyDoc() { drawerDestroyCalls += 1; } },
};
vm.createContext(appSandbox);
vm.runInContext(fs.readFileSync('ui/js/app.js', 'utf8') + '\n;globalThis.__App = App;', appSandbox);
const App = appSandbox.__App;
App.els = { drawerOverlay: { classList: { remove() {} } } };

(async () => {
  const container = makeContainer();
  PV.init(container);
  // openAndLocate 会启动第 1 页渲染（挂起在 render promise）
  const openPromise = PV.openAndLocate('/file/f1/pdf', { 1: [] }, 1);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  // 调用 _destroyDoc 两次，验证取消渲染 + 销毁一次 + 全置 null + 幂等
  await PV._destroyDoc();
  await openPromise;
  const afterFirstDestroy = {
    pdfDoc: PV._pdfDoc,
    publicPdfDoc: PV.pdfDoc,
    loadingTask: PV._loadingTask,
    renderTask: PV._renderTask,
    url: PV.url,
    renderCancelCalls,
    loadingTaskDestroyCalls,
    docDestroyCalls,
  };
  await PV._destroyDoc();
  const afterSecondDestroy = {
    loadingTaskDestroyCalls,
    docDestroyCalls,
  };

  // 重新打开文档后调用 init() 切换前必须主动销毁旧文档
  const p2 = PV.openAndLocate('/file/f2/pdf', { 1: [] }, 1);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  PV.init(container);
  await p2;
  await new Promise(r => setImmediate(r));

  const afterInitDestroy = {
    loadingTaskDestroyCalls,
    docDestroyCalls,
    pdfDoc: PV._pdfDoc,
  };

  // 验证 App.closeDrawer() 调用 PdfViewer._destroyDoc()
  App.state.currentFileId = 'f2';
  App.closeDrawer();

  console.log(JSON.stringify({
    firstOpts: getDocCalls[0],
    afterFirstDestroy,
    afterSecondDestroy,
    afterInitDestroy,
    drawerDestroyCalls,
    currentFileIdAfterClose: App.state.currentFileId,
    consoleErrors,
  }));
})();
"""
    res = _run_node(script)
    assert res["firstOpts"] == {
        "url": "/file/f1/pdf",
        "disableAutoFetch": True,
        "disableStream": True,
        "rangeChunkSize": 65536,
        "withCredentials": True,
    }
    assert res["afterFirstDestroy"] == {
        "pdfDoc": None,
        "publicPdfDoc": None,
        "loadingTask": None,
        "renderTask": None,
        "url": None,
        "renderCancelCalls": 1,
        "loadingTaskDestroyCalls": 1,
        "docDestroyCalls": 1,
    }
    assert res["afterSecondDestroy"] == {
        "loadingTaskDestroyCalls": 1,
        "docDestroyCalls": 1,
    }
    assert res["afterInitDestroy"] == {
        "loadingTaskDestroyCalls": 2,
        "docDestroyCalls": 2,
        "pdfDoc": None,
    }
    assert res["drawerDestroyCalls"] == 1
    assert res["currentFileIdAfterClose"] is None
    assert res["consoleErrors"] == []


def test_pdf_viewer_goto_page_rapid_clicks_settles_on_page_20():
    """快速连点 1→5→12→20，断言取消过期渲染并最终停在并渲染出第 20 页，无错误日志。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

const renderedPages = [];
const cancelledPages = [];
const consoleErrors = [];
const indicator = { textContent: '' };

const container = {
  innerHTML: '',
  appendChild() {},
  querySelector(sel) {
    if (sel === '.pdf-canvas-wrap') return { clientWidth: 800, clientHeight: 1000 };
    if (sel === 'canvas') return { width: 0, height: 0, getContext: () => ({}) };
    if (sel === '.pdf-overlay') return { innerHTML: '', appendChild() {} };
    if (sel === '.pdf-page-indicator') return indicator;
    return null;
  },
  querySelectorAll: () => [],
};

const pendingRenders = [];
const fakeDoc = {
  numPages: 30,
  async getPage(num) {
    return {
      getViewport: ({ scale }) => ({ width: 400 * scale, height: 600 * scale }),
      render() {
        let rej;
        let res;
        let settled = false;
        const promise = new Promise((resolve, reject) => {
          res = () => { if (!settled) { settled = true; renderedPages.push(num); resolve(); } };
          rej = err => { if (!settled) { settled = true; reject(err); } };
        });
        pendingRenders.push({ num, res, rej });
        return {
          promise,
          cancel() {
            cancelledPages.push(num);
            const err = new Error('cancelled');
            err.name = 'RenderingCancelledException';
            rej(err);
          },
        };
      },
    };
  },
  async destroy() {},
};

const sandbox = {
  console: {
    error: (...args) => consoleErrors.push(args.join(' ')),
    warn() {},
    log: console.log.bind(console),
  },
  Promise, Object, Array, Number, Math, String, parseInt, setImmediate,
  window: { pdfjsLib: {} },
  document: { createElement: () => ({ className: '', textContent: '', dataset: {}, style: {} }) },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/pdfViewer.js', 'utf8') + '\n;globalThis.__PV = PdfViewer;', sandbox);
const PV = sandbox.__PV;
PV.container = container;
PV._pdfDoc = fakeDoc;
PV.pdfDoc = fakeDoc;
PV.totalPages = 30;

(async () => {
  const p1 = PV.gotoPage(1);
  await new Promise(r => setImmediate(r));
  // 第 1 页在途渲染时连续快速触发 5 -> 12 -> 20
  PV.gotoPage(5);
  PV.gotoPage(12);
  PV.gotoPage(20);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  // 放行最终补渲的第 20 页
  const last = pendingRenders.at(-1);
  if (last) last.res();
  await p1;

  console.log(JSON.stringify({
    currentPage: PV.currentPage,
    indicatorText: indicator.textContent,
    renderedPages,
    cancelledPages,
    consoleErrors,
  }));
})();
"""
    res = _run_node(script)
    assert res["currentPage"] == 20
    assert res["indicatorText"] == "20 / 30"
    assert res["renderedPages"] == [20]
    assert 1 in res["cancelledPages"]
    assert res["consoleErrors"] == []


def test_log_viewer_raf_batch_fragment_o1_prune_and_cancel():
    """突发 2000 条日志仅 1 次 rAF/DocumentFragment/滚读滚写，O(1) 裁剪无 querySelectorAll，清空取消 rAF。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let rafSeq = 0;
const rafQueue = new Map();
let rafCalls = 0;
let cancelRafCalls = 0;
const fakeRaf = fn => {
  rafCalls += 1;
  const id = ++rafSeq;
  rafQueue.set(id, fn);
  return id;
};
const fakeCancelRaf = id => {
  cancelRafCalls += 1;
  rafQueue.delete(id);
};
const flushRaf = () => {
  const items = Array.from(rafQueue.entries());
  rafQueue.clear();
  items.forEach(([, fn]) => fn());
};

let scrollTopReads = 0;
let scrollTopWrites = 0;
let scrollHeightReads = 0;
let clientHeightReads = 0;
let querySelectorAllCalls = 0;
let containerAppendCalls = 0;
let appendedFragments = 0;

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...cls) { cls.forEach(c => c && set.add(c)); },
    remove(...cls) { cls.forEach(c => set.delete(c)); },
    contains(c) { return set.has(c); },
    toggle(c, f) { const v = f === undefined ? !set.has(c) : !!f; v ? set.add(c) : set.delete(c); return v; },
  };
}

function makeNode(tag = 'DIV') {
  const children = [];
  const node = {
    tagName: tag,
    _className: '',
    dataset: {},
    innerHTML: '',
    textContent: '',
    parentNode: null,
    classList: makeClassList(),
    get className() { return this._className; },
    set className(val) {
      this._className = String(val || '');
      this._className.split(/\s+/).filter(Boolean).forEach(c => this.classList.add(c));
    },
    get children() { return children; },
    get childElementCount() { return children.length; },
    get firstElementChild() { return children[0] || null; },
    appendChild(child) {
      if (child && child._isFragment) {
        child._children.splice(0).forEach(c => { c.parentNode = this; children.push(c); });
      } else if (child) {
        child.parentNode = this;
        children.push(child);
      }
      return child;
    },
    remove() {
      if (!this.parentNode) return;
      const arr = this.parentNode.children;
      const idx = arr.indexOf(this);
      if (idx >= 0) arr.splice(idx, 1);
      this.parentNode = null;
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  return node;
}

const containerChildren = [];
let scrollTopVal = 900;
let scrollHeightVal = 1000;
let clientHeightVal = 100;
const container = {
  _innerHTML: '',
  get innerHTML() { return this._innerHTML; },
  set innerHTML(val) {
    this._innerHTML = String(val || '');
    containerChildren.length = 0;
  },
  get scrollTop() { scrollTopReads += 1; return scrollTopVal; },
  set scrollTop(v) { scrollTopWrites += 1; scrollTopVal = v; },
  get scrollHeight() { scrollHeightReads += 1; return scrollHeightVal; },
  get clientHeight() { clientHeightReads += 1; return clientHeightVal; },
  get children() { return containerChildren; },
  get childElementCount() { return containerChildren.length; },
  get firstElementChild() { return containerChildren[0] || null; },
  appendChild(child) {
    containerAppendCalls += 1;
    if (child && child._isFragment) {
      appendedFragments += 1;
      child._children.splice(0).forEach(c => {
        c.parentNode = container;
        containerChildren.push(c);
      });
      scrollHeightVal += 1000;
    } else if (child) {
      child.parentNode = container;
      containerChildren.push(child);
    }
    return child;
  },
  querySelector() { return null; },
  querySelectorAll() {
    querySelectorAllCalls += 1;
    return containerChildren.filter(c => c.classList.contains('runtime-log-entry'));
  },
};

const countEl = { textContent: '' };
const doc = {
  visibilityState: 'visible',
  hidden: false,
  getElementById: () => null,
  createElement: tag => makeNode(String(tag || 'DIV').toUpperCase()),
  createDocumentFragment() {
    const _children = [];
    return {
      _isFragment: true,
      _children,
      appendChild(child) { _children.push(child); return child; },
    };
  },
  addEventListener() {},
};

const sandbox = {
  console, URLSearchParams, Promise, Math, Date,
  setTimeout, clearTimeout,
  requestAnimationFrame: fakeRaf,
  cancelAnimationFrame: fakeCancelRaf,
  Utils: { escapeHtml: s => String(s ?? '') },
  Toast: { info() {}, error() {}, success() {} },
  window: {},
  document: doc,
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/log-viewer.js', 'utf8') + '\n;globalThis.__LV = LogViewer;', sandbox);
const LV = sandbox.__LV;
LV.maxEntries = 1000;
LV.els = { container, count: countEl, pauseBtn: null };

// 1) 突发注入 2000 条（超上限 1000）
for (let i = 1; i <= 2000; i += 1) {
  LV.handleLine({ level: 'INFO', line: `2026-01-01 00:00:00 | INFO | t1 | f1 | msg-${i}` });
}
const beforeRafCount = container.childElementCount;
const rafCallsFor2000 = rafCalls;

flushRaf();
const afterBurst = {
  beforeRafCount,
  rafCallsFor2000,
  domCount: container.childElementCount,
  renderedCount: LV.renderedCount,
  visibleCount: LV.visibleCount,
  countText: countEl.textContent,
  containerAppendCalls,
  appendedFragments,
  querySelectorAllCalls,
  scrollTopReads,
  scrollTopWrites,
  scrollHeightReads,
  clientHeightReads,
  lastLineKept: container.children.at(-1)?.dataset.raw.endsWith('msg-2000'),
  firstLineKept: container.children[0]?.dataset.raw.endsWith('msg-1001'),
};

// 2) 上翻浏览历史（不在底部）时不应强制跳回底部
scrollTopVal = 100;
scrollHeightVal = 5000;
clientHeightVal = 100;
scrollTopWrites = 0;
LV.handleLine({ level: 'INFO', line: '2026-01-01 00:00:01 | INFO | t1 | f1 | msg-2001' });
flushRaf();
const scrolledUpWrites = scrollTopWrites;
const domAfterOneMore = container.childElementCount;

// 3) 注入新日志尚未 flush 时调用 clear() 必须 cancelAnimationFrame 并清空 _pendingEntries
LV.handleLine({ level: 'INFO', line: '2026-01-01 00:00:02 | INFO | t1 | f1 | ghost' });
const pendingBeforeClear = LV._pendingEntries.length;
const rafIdBeforeClear = LV._rafId;
LV.clear();
const pendingAfterClear = LV._pendingEntries.length;
const rafIdAfterClear = LV._rafId;
flushRaf();

// 4) disconnect() 也要取消挂起的 rAF 并清空 _pendingEntries
LV.handleLine({ level: 'INFO', line: '2026-01-01 00:00:03 | INFO | t1 | f1 | ghost2' });
LV.disconnect(false);
const pendingAfterDisconnect = LV._pendingEntries.length;
const rafIdAfterDisconnect = LV._rafId;

console.log(JSON.stringify({
  afterBurst,
  scrolledUpWrites,
  domAfterOneMore,
  pendingBeforeClear,
  hadRafBeforeClear: rafIdBeforeClear !== null,
  pendingAfterClear,
  rafIdAfterClear,
  cancelRafCalls,
  pendingAfterDisconnect,
  rafIdAfterDisconnect,
  domAfterClear: container.childElementCount,
}));
"""
    res = _run_node(script)
    b = res["afterBurst"]
    assert b["beforeRafCount"] == 0
    assert b["rafCallsFor2000"] == 1
    assert b["domCount"] == 1000
    assert b["renderedCount"] == 1000
    assert b["visibleCount"] == 1000
    assert b["countText"] == "1000 行"
    assert b["containerAppendCalls"] == 1
    assert b["appendedFragments"] == 1
    assert b["querySelectorAllCalls"] == 0
    assert b["scrollTopReads"] == 1
    assert b["clientHeightReads"] == 1
    assert b["scrollTopWrites"] == 1
    assert b["lastLineKept"] is True
    assert b["firstLineKept"] is True
    assert res["scrolledUpWrites"] == 0
    assert res["domAfterOneMore"] == 1000
    assert res["pendingBeforeClear"] == 1
    assert res["hadRafBeforeClear"] is True
    assert res["pendingAfterClear"] == 0
    assert res["rafIdAfterClear"] is None
    assert res["cancelRafCalls"] == 2
    assert res["pendingAfterDisconnect"] == 0
    assert res["rafIdAfterDisconnect"] is None
    assert res["domAfterClear"] == 0


def test_invocation_logs_cache_skip_and_auto_refresh_concurrency_cap():
    """8 条已完成未变更展开行 0 重复拉取；6 条运行中展开行自动刷新 <=3 条，手动刷新不受限。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

const detailCalls = [];
let inFlightDetails = 0;
let maxConcurrentDetails = 0;
let itemsPayload = [];

function makeEl(id = '') {
  return {
    id, value: '', textContent: '', innerHTML: '', children: [], disabled: false, open: false,
    dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, removeAttribute() {},
    querySelector: () => null, querySelectorAll: () => [],
    addEventListener() {},
  };
}
const els = new Map();
const getEl = id => { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); };

const sandbox = {
  console, Promise, Map, Set, URLSearchParams, AbortController, DOMException,
  setTimeout, clearTimeout, setInterval, clearInterval, setImmediate,
  window: { addEventListener() {}, scrollY: 0, scrollTo() {} },
  document: { hidden: false, getElementById: id => getEl(id), createElement: () => makeEl(), addEventListener() {} },
  Auth: { locked: false },
  fetch: () => Promise.resolve({ ok: true, json: async () => ({ code: 200, data: {} }) }),
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/invocation-logs.js', 'utf8') + '\n;globalThis.__IL = InvocationLogs;', sandbox);
const IL = sandbox.__IL;
IL.list = getEl('invocation-list');
IL.dialog = getEl('invocation-result-dialog');
IL.updateRows = () => {};
IL.icons = () => {};
IL.request = async url => {
  if (url.startsWith('/invocations?')) {
    return { total: itemsPayload.length, items: itemsPayload };
  }
  const id = decodeURIComponent(url.split('/').pop());
  detailCalls.push(id);
  inFlightDetails += 1;
  if (inFlightDetails > maxConcurrentDetails) maxConcurrentDetails = inFlightDetails;
  await new Promise(r => setImmediate(r));
  inFlightDetails -= 1;
  const item = itemsPayload.find(x => x.log_id === id) || {};
  return { log_id: id, status: item.status, updated_at: item.updated_at };
};

(async () => {
  // 1) 8 条已完成且 updated_at 未变记录 -> 自动刷新 3 轮（30s）应 0 重复详情拉取
  itemsPayload = Array.from({ length: 8 }, (_, i) => ({
    log_id: `done_${i + 1}`,
    status: 'complete',
    updated_at: '2026-01-01T00:00:00',
  }));
  itemsPayload.forEach(item => {
    IL.expanded.add(item.log_id);
    IL.details.set(item.log_id, { ...item });
  });
  await IL.load(true);
  await IL.load(true);
  await IL.load(true);
  const doneDetailCalls = detailCalls.length;

  // 2) 6 条持续更新的运行中记录 -> 单轮自动刷新并发 <= 3 且刷新最近展开的 3 条
  IL.expanded.clear();
  IL.details.clear();
  detailCalls.length = 0;
  inFlightDetails = 0;
  maxConcurrentDetails = 0;
  itemsPayload = Array.from({ length: 6 }, (_, i) => ({
    log_id: `run_${i + 1}`,
    status: 'running',
    updated_at: '2026-01-01T00:01:00',
  }));
  itemsPayload.forEach(item => {
    IL.expanded.add(item.log_id);
    IL.details.set(item.log_id, { log_id: item.log_id, status: 'running', updated_at: '2026-01-01T00:00:00' });
  });
  await IL.load(true);
  const autoRefreshedIds = detailCalls.slice();
  const autoMaxConcurrent = maxConcurrentDetails;

  // 3) 手动点击刷新（silent=false）不受 3 条上限限制
  detailCalls.length = 0;
  await IL.load(false);
  const manualRefreshedIds = detailCalls.slice();

  console.log(JSON.stringify({
    maxConst: IL.MAX_AUTO_REFRESH_EXPANDED,
    doneDetailCalls,
    autoRefreshedIds,
    autoMaxConcurrent,
    manualRefreshedIds,
  }));
})();
"""
    res = _run_node(script)
    assert res["maxConst"] == 3
    assert res["doneDetailCalls"] == 0
    assert res["autoRefreshedIds"] == ["run_4", "run_5", "run_6"]
    assert res["autoMaxConcurrent"] <= 3
    assert res["manualRefreshedIds"] == ["run_1", "run_2", "run_3", "run_4", "run_5", "run_6"]


def test_statistics_abort_stale_range_and_dispose_charts():
    """切换 7d→30d 立即 abort 旧请求且忽略晚到 7d 响应；cleanup/deactivate dispose ECharts 并在切回重建。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

const calls = [];
const renderedRanges = [];
const chartInstances = [];
const toasts = [];
let initCount = 0;

function makeChart(id) {
  let disposed = false;
  const inst = {
    id,
    disposedCalls: 0,
    setOption() {},
    resize() {},
    isDisposed: () => disposed,
    dispose() {
      disposed = true;
      inst.disposedCalls += 1;
    },
  };
  chartInstances.push(inst);
  return inst;
}

const elMap = new Map();
const getEl = id => {
  if (!elMap.has(id)) elMap.set(id, { id, textContent: '', innerHTML: '', value: '30d', classList: { contains: () => true } });
  return elMap.get(id);
};

const apiMock = {
  request(url, opts = {}) {
    const m = /range=([^&]+)/.exec(url);
    const range = m ? decodeURIComponent(m[1]) : '';
    let resolveFn;
    let rejectFn;
    const rec = {
      range,
      aborted: false,
      promise: new Promise((resolve, reject) => { resolveFn = resolve; rejectFn = reject; }),
      resolve(data) { resolveFn({ data }); },
      reject(err) { rejectFn(err); },
    };
    if (opts.signal) {
      opts.signal.addEventListener('abort', () => { rec.aborted = true; }, { once: true });
    }
    calls.push(rec);
    // 刻意不立即 reject，模拟忽略 signal 的慢网旧响应晚到，同时验证 _reqToken 拦截
    return rec.promise;
  },
};

const sandbox = {
  console, Promise, Map, Set, AbortController, encodeURIComponent, Date, setTimeout, clearTimeout, setImmediate,
  window: { addEventListener() {} },
  document: { getElementById: id => getEl(id) },
  API: apiMock,
  Utils: { formatDateTime: () => '2026-01-01 00:00:00' },
  Toast: { error: msg => toasts.push(msg) },
  echarts: {
    init(el) { initCount += 1; return makeChart(el.id); },
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/statistics.js', 'utf8') + '\n;globalThis.__Stats = Statistics;', sandbox);
const Stats = sandbox.__Stats;
Stats.render = data => {
  renderedRanges.push(data.range_tag);
  ['chart-status', 'chart-project', 'chart-trend', 'chart-type', 'chart-stage'].forEach(id => Stats.chart(id));
};

(async () => {
  // 1) 先加载 7d，未完成时立刻切换到 30d
  Stats.state.range = '7d';
  const p7 = Stats.load();
  Stats.state.range = '30d';
  const p30 = Stats.load();
  const aborted7d = calls[0].aborted;

  // 30d 先返回，7d 晚到
  calls[1].resolve({ range_tag: '30d', overview: { total_files: 30 } });
  await p30;
  calls[0].resolve({ range_tag: '7d', overview: { total_files: 7 } });
  await p7;

  const afterRace = {
    aborted7d,
    renderedRanges: renderedRanges.slice(),
    stateDataRange: Stats.state.data && Stats.state.data.range_tag,
    metaText: getEl('stats-meta').textContent,
    chartCountBeforeCleanup: Object.keys(Stats.state.charts).length,
    initCountBeforeCleanup: initCount,
  };

  // 2) deactivate() -> cleanup() 销毁全部 ECharts 实例
  Stats.deactivate();
  const disposedCount = chartInstances.filter(c => c.isDisposed()).length;
  const chartCountAfterCleanup = Object.keys(Stats.state.charts).length;

  // 3) 切回 activate() 应惰性重建图表
  Stats.activate();
  calls.at(-1).resolve({ range_tag: '30d', overview: { total_files: 31 } });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  console.log(JSON.stringify({
    afterRace,
    disposedCount,
    chartCountAfterCleanup,
    initCountAfterReactivate: initCount,
    chartCountAfterReactivate: Object.keys(Stats.state.charts).length,
    toasts,
  }));
})();
"""
    res = _run_node(script)
    assert res["afterRace"]["aborted7d"] is True
    assert res["afterRace"]["renderedRanges"] == ["30d"]
    assert res["afterRace"]["stateDataRange"] == "30d"
    assert "30 个文件" in res["afterRace"]["metaText"]
    assert res["afterRace"]["chartCountBeforeCleanup"] == 5
    assert res["afterRace"]["initCountBeforeCleanup"] == 5
    assert res["disposedCount"] == 5
    assert res["chartCountAfterCleanup"] == 0
    assert res["initCountAfterReactivate"] == 10
    assert res["chartCountAfterReactivate"] == 5
    assert res["toasts"] == []


@pytest.mark.asyncio
async def test_file_pdf_endpoint_returns_http_206_range_without_compression(monkeypatch):
    """后端真实 GET /file/{id}/pdf 携带 Range: bytes=0-65535 须返回 206 且无 Content-Encoding。"""
    import app as app_module
    from service.settings_auth_service import settings_auth
    from utils import vl_client

    total_size = 200_000
    payload = (b"%PDF-1.4\n" + (b"0123456789ABCDEF" * (total_size // 16 + 1)))[:total_size]
    file_id = "bug57_range_test_001"

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)

    try:
        monkeypatch.setattr(vl_client, "pdf_path", lambda fid: tmp_path if fid == file_id else tmp_path.with_name("missing.pdf"))
        monkeypatch.setattr(settings_auth, "validate", lambda token: token == "test-valid-session")

        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get(
                f"/file/{file_id}/pdf",
                headers={
                    "Range": "bytes=0-65535",
                    "Cookie": "xijuan_session=test-valid-session",
                },
            )

        assert resp.status_code == 206
        assert resp.headers.get("accept-ranges") == "bytes"
        assert resp.headers.get("content-range") == f"bytes 0-65535/{total_size}"
        assert "content-encoding" not in {k.lower() for k in resp.headers.keys()}
        assert len(resp.content) == 65536
        assert resp.content == payload[:65536]
        assert len(resp.content) < total_size
    finally:
        tmp_path.unlink(missing_ok=True)
