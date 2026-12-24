"""前端 401 锁屏全停轮询、请求超时、弹窗竞态与可见性休眠测试（Bug 56）。

覆盖：
1. 6 个目标 JS 文件的 node --check 语法检查；
2. Auth.lock() 幂等保护（并发 3 个 401 仅派发 1 次 auth:locked、仅聚焦 1 次密码框、停 30s 定时器），
   Auth.unlock() 派发 auth:unlocked 并重启 30s 检查，Auth.check() 防重入 + visibilitychange + 15s 超时；
3. createTimeoutSignal / API.request() 15s 超时中文提示、外部 signal 取消区分、
   兼容无 AbortSignal.timeout 老内核、绝不对 SSE 长流套用 15s 超时；
4. API.uploadFileAsync() 与 App._uploadFileWithXhr() 均设 120000ms 超时、区分超时与取消、
   超时后释放上传并发槽位并自动补位；
5. App.openAllQueueModal() 慢网（1s 延迟）快开快关 5 次零孤儿定时器、零残留请求、防重入；
6. 全站 6 路轮询锁屏 60s 新增后台请求严格为 0，锁屏强制关闭全部队列弹窗并取消在途请求，
   解锁仅恢复当前激活视图的轮询；
7. App 主轮询隐藏标签页 30s 暂停发包、切回立刻刷新恢复；切离文件处理页且空队列暂停、非空继续；
8. RuntimeMonitor / InvocationLogs / RuleConfig 的 inFlight 防重入与 InvocationLogs.request() 15s 超时恢复。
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
        timeout=20,
    )
    assert proc.returncode == 0, f"Node 执行失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_bug56_js_syntax_check():
    """6 个目标 JS 文件均须通过 node --check 语法检查。"""
    files = (
        "ui/js/auth.js",
        "ui/js/api.js",
        "ui/js/app.js",
        "ui/js/runtime-monitor.js",
        "ui/js/invocation-logs.js",
        "ui/js/ruleConfig.js",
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


def test_auth_lock_idempotent_check_reentry_visibility_and_timeout():
    """验证 Auth.lock() 幂等派发、Auth.unlock() 恢复、30s 检查防重入/隐藏暂停/15s 超时。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

function makeClock() {
  let now = 0;
  let seq = 0;
  const timeouts = new Map();
  const intervals = new Map();
  return {
    get now() { return now; },
    get activeIntervals() { return intervals.size; },
    setTimeout(fn, ms) {
      const id = ++seq;
      timeouts.set(id, { id, fn, due: now + Math.max(0, Number(ms) || 0) });
      return id;
    },
    clearTimeout(id) { timeouts.delete(id); },
    setInterval(fn, ms) {
      const id = ++seq;
      const step = Math.max(1, Number(ms) || 1);
      intervals.set(id, { id, fn, step, due: now + step });
      return id;
    },
    clearInterval(id) { intervals.delete(id); },
    async advance(ms) {
      const target = now + ms;
      while (true) {
        let next = null;
        let kind = null;
        for (const t of timeouts.values()) {
          if (t.due <= target && (!next || t.due < next.due || (t.due === next.due && t.id < next.id))) {
            next = t; kind = 'timeout';
          }
        }
        for (const iv of intervals.values()) {
          if (iv.due <= target && (!next || iv.due < next.due || (iv.due === next.due && iv.id < next.id))) {
            next = iv; kind = 'interval';
          }
        }
        if (!next) break;
        now = next.due;
        if (kind === 'timeout') {
          timeouts.delete(next.id);
          next.fn();
        } else {
          next.due = now + next.step;
          next.fn();
        }
        await new Promise(r => setImmediate(r));
      }
      now = target;
    },
  };
}

const clock = makeClock();
const winListeners = {};
const docListeners = {};
const events = [];
let focusCount = 0;
const bodyClasses = new Set();
const overlayClasses = new Set();

const win = {
  location: { pathname: '/ui/', href: 'http://localhost/ui/', origin: 'http://localhost' },
  addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  dispatchEvent(ev) {
    events.push(ev.type);
    (winListeners[ev.type] || []).forEach(fn => fn(ev));
  },
  fetch: null,
};

let fetchCalls = [];
let hangMode = true;
let authStatus = 200;
let authenticated = true;
win.fetch = (url, opts = {}) => {
  fetchCalls.push({ url: String(url), signal: opts.signal, at: clock.now });
  if (hangMode) {
    return new Promise((resolve, reject) => {
      if (opts.signal) {
        opts.signal.addEventListener('abort', () => {
          const err = opts.signal.reason || Object.assign(new Error('Aborted'), { name: 'AbortError' });
          reject(err);
        }, { once: true });
      }
    });
  }
  return Promise.resolve({
    ok: authStatus >= 200 && authStatus < 300,
    status: authStatus,
    json: async () => ({ data: { authenticated } }),
  });
};

const doc = {
  hidden: false,
  body: { classList: { add: c => bodyClasses.add(c), remove: c => bodyClasses.delete(c) } },
  getElementById(id) {
    if (id === 'settings-login-overlay') return { classList: { add: c => overlayClasses.add(c), remove: c => overlayClasses.delete(c) } };
    if (id === 'settings-password') return { focus: () => { focusCount += 1; } };
    return null;
  },
  querySelectorAll: () => [],
  addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  emitVisibility(hidden) {
    this.hidden = hidden;
    (docListeners.visibilitychange || []).forEach(fn => fn());
  },
};

class FakeCustomEvent { constructor(type) { this.type = type; } }

const sandbox = {
  console, URL, Headers, Promise, AbortController, DOMException, setImmediate,
  Request: class Request {},
  CustomEvent: FakeCustomEvent,
  setTimeout: clock.setTimeout.bind(clock),
  clearTimeout: clock.clearTimeout.bind(clock),
  setInterval: clock.setInterval.bind(clock),
  clearInterval: clock.clearInterval.bind(clock),
  window: win,
  document: doc,
  location: win.location,
  fetch: (...a) => win.fetch(...a),
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/auth.js', 'utf8') + '\n;globalThis.__Auth = Auth;', sandbox);
const Auth = sandbox.__Auth;

(async () => {
  // 1) 防重入 + 15s 超时释放 checkInFlight
  const p1 = Auth.check();
  const p2 = Auth.check(); // inFlight，应跳过
  const callsWhileHanging = fetchCalls.length;
  const inFlightDuringHang = Auth.checkInFlight;
  await clock.advance(14999);
  const abortedBefore15s = fetchCalls[0].signal.aborted;
  await clock.advance(1);
  await Promise.allSettled([p1, p2]);
  const abortedAt15s = fetchCalls[0].signal.aborted;
  const inFlightAfterTimeout = Auth.checkInFlight;

  // 2) 隐藏页暂停：30s 内零请求；切回可见立即检查 1 次并恢复定时器
  hangMode = false;
  fetchCalls = [];
  doc.emitVisibility(true);
  const intervalsWhenHidden = clock.activeIntervals;
  await clock.advance(60000);
  const callsWhileHidden = fetchCalls.length;
  doc.emitVisibility(false);
  await new Promise(r => setImmediate(r));
  const callsOnVisibleResume = fetchCalls.length;
  const intervalsWhenVisible = clock.activeIntervals;

  // 3) 并发 3 个 401 -> Auth.lock() 幂等：只派发 1 次 auth:locked、focus 1 次、停定时器
  authStatus = 401;
  events.length = 0;
  focusCount = 0;
  await Promise.all([
    sandbox.window.fetch('/file/list'),
    sandbox.window.fetch('/file/processing'),
    sandbox.window.fetch('/doctype/list'),
  ]);
  const lockedEventsCount = events.filter(e => e === 'auth:locked').length;
  const focusAfter3x401 = focusCount;
  const intervalsWhenLocked = clock.activeIntervals;
  fetchCalls = [];
  await clock.advance(60000);
  const callsDuringLock60s = fetchCalls.length;

  // 4) Auth.unlock() 派发 auth:unlocked 并重启 30s 定时器
  authStatus = 200;
  events.length = 0;
  Auth.unlock();
  const unlockedEventsCount = events.filter(e => e === 'auth:unlocked').length;
  const intervalsAfterUnlock = clock.activeIntervals;
  await clock.advance(30000);
  const callsAfterUnlock30s = fetchCalls.length;

  console.log(JSON.stringify({
    callsWhileHanging,
    inFlightDuringHang,
    abortedBefore15s,
    abortedAt15s,
    inFlightAfterTimeout,
    intervalsWhenHidden,
    callsWhileHidden,
    callsOnVisibleResume,
    intervalsWhenVisible,
    lockedEventsCount,
    focusAfter3x401,
    intervalsWhenLocked,
    callsDuringLock60s,
    unlockedEventsCount,
    intervalsAfterUnlock,
    callsAfterUnlock30s,
  }));
})();
"""
    res = _run_node(script)
    assert res["callsWhileHanging"] == 1
    assert res["inFlightDuringHang"] is True
    assert res["abortedBefore15s"] is False
    assert res["abortedAt15s"] is True
    assert res["inFlightAfterTimeout"] is False
    assert res["intervalsWhenHidden"] == 0
    assert res["callsWhileHidden"] == 0
    assert res["callsOnVisibleResume"] == 1
    assert res["intervalsWhenVisible"] == 1
    assert res["lockedEventsCount"] == 1
    assert res["focusAfter3x401"] == 1
    assert res["intervalsWhenLocked"] == 0
    assert res["callsDuringLock60s"] == 0
    assert res["unlockedEventsCount"] == 1
    assert res["intervalsAfterUnlock"] == 1
    assert res["callsAfterUnlock30s"] == 1


def test_api_timeout_signal_sse_exempt_and_xhr_timeout():
    """验证 API.request 15s 超时/外部取消/SSE 豁免，以及 XHR 上传 120s 超时与取消区分。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let now = 0;
let seq = 0;
const timers = new Map();
const fakeSetTimeout = (fn, ms) => {
  const id = ++seq;
  timers.set(id, { id, fn, due: now + Math.max(0, Number(ms) || 0) });
  return id;
};
const fakeClearTimeout = id => timers.delete(id);
async function advance(ms) {
  const target = now + ms;
  while (true) {
    let next = null;
    for (const t of timers.values()) {
      if (t.due <= target && (!next || t.due < next.due || (t.due === next.due && t.id < next.id))) next = t;
    }
    if (!next) break;
    timers.delete(next.id);
    now = next.due;
    next.fn();
    await new Promise(r => setImmediate(r));
  }
  now = target;
}

const fetchCalls = [];
const fetchMock = (url, opts = {}) => {
  fetchCalls.push({ url: String(url), hasSignal: Boolean(opts.signal), signal: opts.signal });
  return new Promise((resolve, reject) => {
    if (opts.signal) {
      if (opts.signal.aborted) {
        reject(opts.signal.reason || Object.assign(new Error('Aborted'), { name: 'AbortError' }));
        return;
      }
      opts.signal.addEventListener('abort', () => {
        reject(opts.signal.reason || Object.assign(new Error('Aborted'), { name: 'AbortError' }));
      }, { once: true });
    }
  });
};

const xhrs = [];
class FakeFormData { append() {} }
class FakeXHR {
  constructor() { this.upload = {}; this.timeout = 0; this.headers = {}; xhrs.push(this); }
  open(m, u) { this.method = m; this.url = u; }
  setRequestHeader(k, v) { this.headers[k] = v; }
  send() {}
  abort() { if (this.onabort) this.onabort(); }
  triggerTimeout() { if (this.ontimeout) this.ontimeout(); }
}

// 刻意不注入 AbortSignal.timeout，验证旧内核兼容
const sandbox = {
  console, Promise, AbortController, DOMException, URLSearchParams, setImmediate,
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  localStorage: { getItem: () => 'default', setItem() {} },
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  fetch: fetchMock,
  window: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/api.js', 'utf8') + '\n;globalThis.__API = API; globalThis.__CTS = createTimeoutSignal;',
  sandbox,
);
const API = sandbox.__API;

(async () => {
  // 1) 普通 JSON 请求 15s 超时并转成中文提示，且 cleanup 清零定时器
  let timeoutErr = null;
  const reqPromise = API.request('/file/processing').catch(err => { timeoutErr = err; });
  await advance(14999);
  const abortedAt14999 = fetchCalls[0].signal.aborted;
  await advance(1);
  await reqPromise;
  const timersAfterTimeout = timers.size;

  // 2) 外部主动取消不应被误报为超时
  const extCtrl = new AbortController();
  let abortErr = null;
  const extPromise = API.request('/file/list', { signal: extCtrl.signal }).catch(err => { abortErr = err; });
  extCtrl.abort(Object.assign(new Error('user cancelled'), { name: 'AbortError' }));
  await extPromise;
  const timersAfterAbort = timers.size;

  // 3) SSE 长流 URL 豁免 15s 默认超时
  const sseUrls = ['/agent/stream', '/log/stream', '/file/parse?mode=stream&type_id=a', '/analysis/run?stream=true'];
  const ssePromises = sseUrls.map(u => API.request(u).catch(() => {}));
  await advance(30000);
  const sseAnyAbortedAt30s = fetchCalls.slice(2).some(c => c.signal && c.signal.aborted);
  const timersDuringSse = timers.size;

  // 4) API.uploadFileAsync 设置 120000ms 超时并区分超时与取消
  let uploadTimeoutErr = null;
  const up1 = API.uploadFileAsync({ name: 'a.pdf' }, 't1').catch(err => { uploadTimeoutErr = err; });
  const xhr1Timeout = xhrs[0].timeout;
  xhrs[0].triggerTimeout();
  await up1;

  let uploadAbortErr = null;
  const up2 = API.uploadFileAsync({ name: 'b.pdf' }, 't1').catch(err => { uploadAbortErr = err; });
  xhrs[1].abort();
  await up2;

  console.log(JSON.stringify({
    requestTimeoutConst: API.REQUEST_TIMEOUT_MS,
    uploadTimeoutConst: API.UPLOAD_TIMEOUT_MS,
    abortedAt14999,
    timeoutMessage: timeoutErr && timeoutErr.message,
    timeoutName: timeoutErr && timeoutErr.name,
    timeoutFlag: Boolean(timeoutErr && timeoutErr.isTimeout),
    timersAfterTimeout,
    abortName: abortErr && abortErr.name,
    abortFlag: Boolean(abortErr && abortErr.isTimeout),
    timersAfterAbort,
    sseAnyAbortedAt30s,
    timersDuringSse,
    xhr1Timeout,
    uploadTimeoutMessage: uploadTimeoutErr && uploadTimeoutErr.message,
    uploadTimeoutFlag: Boolean(uploadTimeoutErr && uploadTimeoutErr.isTimeout),
    uploadAbortMessage: uploadAbortErr && uploadAbortErr.message,
    uploadAbortFlag: Boolean(uploadAbortErr && uploadAbortErr.isAbort),
    uploadAbortIsTimeout: Boolean(uploadAbortErr && uploadAbortErr.isTimeout),
  }));
})();
"""
    res = _run_node(script)
    assert res["requestTimeoutConst"] == 15000
    assert res["uploadTimeoutConst"] == 120000
    assert res["abortedAt14999"] is False
    assert res["timeoutMessage"] == "请求超时，请检查网络后重试"
    assert res["timeoutName"] == "TimeoutError"
    assert res["timeoutFlag"] is True
    assert res["timersAfterTimeout"] == 0
    assert res["abortName"] == "AbortError"
    assert res["abortFlag"] is False
    assert res["timersAfterAbort"] == 0
    assert res["sseAnyAbortedAt30s"] is False
    assert res["timersDuringSse"] == 0
    assert res["xhr1Timeout"] == 120000
    assert res["uploadTimeoutMessage"] == "上传超时，请检查网络后重试"
    assert res["uploadTimeoutFlag"] is True
    assert res["uploadAbortMessage"] == "上传已取消"
    assert res["uploadAbortFlag"] is True
    assert res["uploadAbortIsTimeout"] is False


def test_app_upload_xhr_timeout_releases_concurrency_slot():
    """App._uploadFileWithXhr 超时（120000ms）应标记失败、提示超时并立即释放槽位补位第 4 个。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

const xhrs = [];
const toasts = [];
let seq = 0;

class FakeFormData { append() {} }
class FakeXHR {
  constructor() { this.upload = {}; this.timeout = 0; this.headers = {}; xhrs.push(this); }
  open(m, u) { this.method = m; this.url = u; }
  setRequestHeader(k, v) { this.headers[k] = v; }
  send() {}
  triggerTimeout() { if (this.ontimeout) this.ontimeout(); }
  resolveOk(id) {
    this.status = 200;
    this.responseText = JSON.stringify({ data: { file_id: id } });
    if (this.onload) this.onload();
  }
}

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, Set,
  CSS: { escape: v => String(v) },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  CustomEvent: class CustomEvent { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    hidden: false,
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Toast: {
    info: m => toasts.push(['info', m]),
    error: m => toasts.push(['error', m]),
    success: m => toasts.push(['success', m]),
  },
  API: { baseUrl: '', UPLOAD_TIMEOUT_MS: 120000, getCurrentTypeId: () => 't1', _formatError: d => d || '' },
  QueueProgress: { updateCard() {} },
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8') + '\n' + fs.readFileSync('ui/js/app.js', 'utf8') + '\n;globalThis.__App = App; globalThis.__Utils = Utils; globalThis.__Toast = Toast;',
  sandbox,
);
const App = sandbox.__App;
sandbox.__Utils.generateId = () => `u_${++seq}`;
sandbox.__Toast.info = m => toasts.push(['info', m]);
sandbox.__Toast.error = m => toasts.push(['error', m]);
sandbox.__Toast.success = m => toasts.push(['success', m]);
App.els = { queueContainer: { querySelector: () => null }, fileInput: { value: '' } };
App.renderQueue = () => {};
App.scheduleLoadFileList = () => {};

(async () => {
  for (let i = 1; i <= 4; i++) App.uploadFile({ name: `doc_${i}.pdf` });
  const initialCount = xhrs.length;
  const firstTimeout = xhrs[0].timeout;
  xhrs[0].triggerTimeout();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  const afterTimeoutCount = xhrs.length;
  const u1 = App.state.queue.get('u_1');
  const timeoutToast = toasts.find(([lvl, m]) => lvl === 'error' && m.includes('上传超时'));
  // 完成其余 3 个，槽位归零
  xhrs[1].resolveOk('r2');
  xhrs[2].resolveOk('r3');
  xhrs[3].resolveOk('r4');
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  App.stopPolling();

  console.log(JSON.stringify({
    initialCount,
    firstTimeout,
    afterTimeoutCount,
    u1Stage: u1 && u1.stage,
    u1Error: u1 && u1.error,
    hasTimeoutToast: Boolean(timeoutToast),
    finalActive: App.activeUploads,
  }));
})();
"""
    res = _run_node(script)
    assert res["initialCount"] == 3
    assert res["firstTimeout"] == 120000
    assert res["afterTimeoutCount"] == 4
    assert res["u1Stage"] == "upload_failed"
    assert res["u1Error"] == "上传超时，请检查网络后重试"
    assert res["hasTimeoutToast"] is True
    assert res["finalActive"] == 0


def test_all_queue_modal_rapid_open_close_no_orphan_timer():
    """慢网（1s 延迟）下快开快关全部队列弹窗 5 次，断言零孤儿定时器、零残留请求与防重入。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let now = 0;
let seq = 0;
const intervals = new Map();
const timeouts = new Map();
const fakeSetTimeout = (fn, ms) => {
  const id = ++seq;
  timeouts.set(id, { id, fn, due: now + Math.max(0, Number(ms) || 0) });
  return id;
};
const fakeClearTimeout = id => timeouts.delete(id);
const fakeSetInterval = (fn, ms) => {
  const id = ++seq;
  const step = Math.max(1, Number(ms) || 1);
  intervals.set(id, { id, fn, step, due: now + step });
  return id;
};
const fakeClearInterval = id => intervals.delete(id);
async function advance(ms) {
  const target = now + ms;
  while (true) {
    let next = null;
    let kind = null;
    for (const t of timeouts.values()) {
      if (t.due <= target && (!next || t.due < next.due || (t.due === next.due && t.id < next.id))) {
        next = t; kind = 'timeout';
      }
    }
    for (const iv of intervals.values()) {
      if (iv.due <= target && (!next || iv.due < next.due || (iv.due === next.due && iv.id < next.id))) {
        next = iv; kind = 'interval';
      }
    }
    if (!next) break;
    now = next.due;
    if (kind === 'timeout') {
      timeouts.delete(next.id);
      next.fn();
    } else {
      next.due = now + next.step;
      next.fn();
    }
    await new Promise(r => setImmediate(r));
  }
  now = target;
}

const overlay = { classList: { _s: new Set(), add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); }, contains(c) { return this._s.has(c); } } };
const list = { innerHTML: 'INIT', addEventListener() {} };

let apiCalls = 0;
const apiMock = {
  getCurrentTypeId: () => 'default',
  // 模拟慢网 1s，且刻意忽略 signal，验证仅靠 token + open 标志也能彻底防竞态
  getProcessing() {
    apiCalls += 1;
    return new Promise(resolve => {
      fakeSetTimeout(() => resolve([{ file_id: 'f1', file_name: 'stale.pdf', progress: 'parsing', type_id: 'default' }]), 1000);
    });
  },
};

const sandbox = {
  console, Promise, AbortController, Map, Set, setImmediate,
  setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout,
  setInterval: fakeSetInterval, clearInterval: fakeClearInterval,
  CustomEvent: class CustomEvent { constructor(t) { this.type = t; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    hidden: false,
    getElementById: id => id === 'allqueue-modal-overlay' ? overlay : (id === 'allqueue-list' ? list : null),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Toast: { info() {}, error() {}, success() {} },
  API: apiMock,
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8') + '\n' + fs.readFileSync('ui/js/app.js', 'utf8') + '\n;globalThis.__App = App;',
  sandbox,
);
const App = sandbox.__App;

(async () => {
  // 连续快速打开/关闭 5 次（每次间隔 50ms，均早于 1s 响应）
  const pendingOpens = [];
  for (let i = 0; i < 5; i++) {
    pendingOpens.push(App.openAllQueueModal());
    await advance(50);
    App.closeAllQueueModal();
    await advance(50);
  }
  const callsDuringRapid5 = apiCalls;
  await advance(15000);
  await Promise.allSettled(pendingOpens);
  const callsAfter15s = apiCalls;
  const orphanIntervals = intervals.size;
  const listAfterStale = list.innerHTML;
  const modalOpen = App.allQueueModalOpen;
  const inFlightAfter = App.allQueueInFlight;

  console.log(JSON.stringify({
    callsDuringRapid5,
    callsAfter15s,
    orphanIntervals,
    listAfterStale,
    modalOpen,
    inFlightAfter,
  }));
})();
"""
    res = _run_node(script)
    assert res["callsDuringRapid5"] == 1  # inFlight 防重入拦截了后续并发重复请求
    assert res["callsAfter15s"] == 1
    assert res["orphanIntervals"] == 0
    assert res["listAfterStale"] == "INIT"
    assert res["modalOpen"] is False
    assert res["inFlightAfter"] is False


def test_full_lock_silences_all_six_pollers_and_visibility_and_view_rules():
    """锁屏 60s 内全站 6 路轮询新增请求严格=0；解锁仅恢复当前视图；隐藏页与空队列切离暂停。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let now = 0;
let seq = 0;
const intervals = new Map();
const timeouts = new Map();
const fakeSetTimeout = (fn, ms) => {
  const id = ++seq;
  timeouts.set(id, { id, fn, due: now + Math.max(0, Number(ms) || 0) });
  return id;
};
const fakeClearTimeout = id => timeouts.delete(id);
const fakeSetInterval = (fn, ms) => {
  const id = ++seq;
  const step = Math.max(1, Number(ms) || 1);
  intervals.set(id, { id, fn, step, due: now + step });
  return id;
};
const fakeClearInterval = id => intervals.delete(id);
async function advance(ms) {
  const target = now + ms;
  while (true) {
    let next = null;
    let kind = null;
    for (const t of timeouts.values()) {
      if (t.due <= target && (!next || t.due < next.due || (t.due === next.due && t.id < next.id))) {
        next = t; kind = 'timeout';
      }
    }
    for (const iv of intervals.values()) {
      if (iv.due <= target && (!next || iv.due < next.due || (iv.due === next.due && iv.id < next.id))) {
        next = iv; kind = 'interval';
      }
    }
    if (!next) break;
    now = next.due;
    if (kind === 'timeout') {
      timeouts.delete(next.id);
      next.fn();
    } else {
      next.due = now + next.step;
      next.fn();
    }
    await new Promise(r => setImmediate(r));
  }
  now = target;
}

const winListeners = {};
const docListeners = {};
const requests = [];
let invHangMode = false;

const makeEl = (id = '') => {
  const classes = new Set(id === 'page-file-processing' ? ['page-container', 'active'] : ['page-container']);
  return {
    id, value: '', textContent: '', innerHTML: '', children: [], disabled: false, open: false,
    dataset: {}, style: {},
    classList: {
      add: (...a) => a.forEach(x => classes.add(x)),
      remove: (...a) => a.forEach(x => classes.delete(x)),
      toggle: (c, f) => { const v = f === undefined ? !classes.has(c) : !!f; v ? classes.add(c) : classes.delete(c); return v; },
      contains: c => classes.has(c),
    },
    addEventListener() {}, removeEventListener() {},
    setAttribute() {}, removeAttribute() {}, getAttribute: () => '',
    querySelector: () => null, querySelectorAll: () => [],
    focus() {}, close() { this.open = false; },
  };
};
const els = new Map();
const getEl = id => { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); };

const win = {
  location: { pathname: '/ui/', href: 'http://localhost/ui/', origin: 'http://localhost', search: '' },
  addEventListener(t, fn) { (winListeners[t] = winListeners[t] || []).push(fn); },
  removeEventListener(t, fn) {
    if (!winListeners[t]) return;
    winListeners[t] = winListeners[t].filter(x => x !== fn);
  },
  dispatchEvent(ev) {
    (winListeners[ev.type] || []).slice().forEach(fn => fn(ev));
  },
  scrollTo() {},
  fetch: (url, opts = {}) => {
    const u = String(url);
    requests.push({ url: u, at: now });
    if (invHangMode && u.startsWith('/invocations')) {
      return new Promise((resolve, reject) => {
        if (opts.signal) {
          opts.signal.addEventListener('abort', () => {
            reject(opts.signal.reason || Object.assign(new Error('Aborted'), { name: 'AbortError' }));
          }, { once: true });
        }
      });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => {
        if (u.startsWith('/auth/session')) return { data: { authenticated: true } };
        if (u.startsWith('/invocations')) return { code: 200, data: { total: 0, items: [] } };
        if (u.startsWith('/runtime/concurrency')) return { data: { pools: [], summary: {}, events: [], history: { points: [] } } };
        if (u.startsWith('/file/list')) return { data: { items: [], total: 0, page: 1, total_pages: 1 } };
        if (u.includes('config_version')) return { data: { count: 1, max_updated_at: '2026-01-01' } };
        return { data: [] };
      },
    });
  },
};

const doc = {
  hidden: false,
  body: makeEl('body'),
  hasFocus: () => true,
  getElementById: id => getEl(id),
  createElement: tag => makeEl(tag),
  querySelector: sel => sel === '.page-container.active' ? getEl('page-file-processing') : null,
  querySelectorAll: () => [],
  addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
  removeEventListener(t, fn) {
    if (!docListeners[t]) return;
    docListeners[t] = docListeners[t].filter(x => x !== fn);
  },
  dispatchEvent() {},
  emitVisibility(hidden) {
    this.hidden = hidden;
    (docListeners.visibilitychange || []).slice().forEach(fn => fn());
  },
};

class FakeCustomEvent { constructor(t, o) { this.type = t; this.detail = o && o.detail; } }

const sandbox = {
  console, URL, Headers, Promise, AbortController, DOMException, URLSearchParams, Map, Set, setImmediate,
  Request: class Request {},
  CustomEvent: FakeCustomEvent,
  localStorage: { getItem: () => 'default', setItem() {} },
  setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout,
  setInterval: fakeSetInterval, clearInterval: fakeClearInterval,
  window: win, document: doc, location: win.location,
  fetch: (...a) => win.fetch(...a),
  Toast: { info() {}, error() {}, success() {} },
  SettingsManager: { activate() {}, deactivate() {} },
  DocTypeManager: {},
  TypeParams: {},
  QueueProgress: { updateCard() {} },
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

for (const rel of [
  'ui/js/auth.js',
  'ui/js/utils.js',
  'ui/js/api.js',
  'ui/js/runtime-monitor.js',
  'ui/js/invocation-logs.js',
  'ui/js/ruleConfig.js',
  'ui/js/app.js',
]) {
  vm.runInContext(fs.readFileSync(rel, 'utf8'), sandbox);
}
vm.runInContext(
  'globalThis.__Auth = Auth; globalThis.__API = API; globalThis.__App = App; globalThis.__RM = window.RuntimeMonitor; globalThis.__IL = InvocationLogs; globalThis.__RC = RuleConfig;',
  sandbox,
);
const { __Auth: Auth, __App: App, __RM: RM, __IL: IL, __RC: RC } = sandbox;

(async () => {
  // 1) 同时激活全部 6 路轮询（auth + app 主轮询 + allQueue 弹窗 + runtime-monitor + invocation-logs + ruleConfig）
  App.els = {
    fileListBody: { children: [], innerHTML: '', querySelector: () => null, querySelectorAll: () => [] },
    pagination: { innerHTML: '' },
    selectAll: { checked: false, indeterminate: false },
    batchDeleteBtn: { disabled: true },
  };
  vm.runInContext('Toast.info = () => {}; Toast.error = () => {}; Toast.success = () => {};', sandbox);
  App.state.currentView = 'file-processing';
  App.startPolling();
  await App.openAllQueueModal();
  RM.activate();
  IL.activate();
  RC.activate();
  await advance(100);
  const requestsBeforeLock = requests.length;
  const timersBeforeLock = intervals.size + timeouts.size;

  // 2) 触发锁屏 -> 全部停止 + 关闭全部队列弹窗；观察 60s 新增请求严格为 0
  requests.length = 0;
  Auth.lock();
  const modalClosedOnLock = !App.allQueueModalOpen && !getEl('allqueue-modal-overlay').classList.contains('active');
  await advance(60000);
  const requestsDuringLock60s = requests.length;
  const intervalsDuringLock = intervals.size;
  const timeoutsDuringLock = timeouts.size;

  // 3) 锁屏期间切离 runtime-monitor / invocation-logs / ruleConfig 到 settings，解锁后仅允许 auth 定时器恢复
  RM.deactivate();
  IL.deactivate();
  RC.deactivate();
  App.state.currentView = 'settings';
  App.state.queue.clear();
  requests.length = 0;
  Auth.unlock();
  await advance(15000);
  const nonAuthRequestsOnSettings = requests.filter(r => !r.url.startsWith('/auth/session')).map(r => r.url);

  // 4) 切回 file-processing 页：隐藏标签页 30s 零发包，切回可见立刻刷新 1 次并恢复
  App.state.currentView = 'file-processing';
  doc.emitVisibility(true);
  requests.length = 0;
  await advance(30000);
  const requestsWhileTabHidden30s = requests.length;
  doc.emitVisibility(false);
  await new Promise(r => setImmediate(r));
  const processingOnResume = requests.filter(r => r.url.startsWith('/file/processing')).length;

  // 5) 切离 file-processing 页：空队列应暂停；非空队列应保持轮询
  App.switchPage('settings', { history: 'none' });
  requests.length = 0;
  await advance(10000);
  const processingWhenAwayEmpty = requests.filter(r => r.url.startsWith('/file/processing')).length;

  App.state.queue.set('f_active', { fileName: 'a.pdf', stage: 'parsing', progress: 20, typeId: 'default' });
  App._ensureQueuePollingActive();
  requests.length = 0;
  await advance(6000);
  const processingWhenAwayNonEmpty = requests.filter(r => r.url.startsWith('/file/processing')).length;
  App.stopPolling();

  // 6) InvocationLogs 15s 超时 + inFlight 防重入与恢复
  invHangMode = true;
  IL.activate();
  const invReqCount1 = requests.filter(r => r.url.startsWith('/invocations')).length;
  await IL.load(true); // 应被 inFlight 拦截
  const invReqCountReentry = requests.filter(r => r.url.startsWith('/invocations')).length;
  const invInFlightHanging = IL.inFlight;
  await advance(15000); // 15s 超时中止并解锁
  const invInFlightAfterTimeout = IL.inFlight;
  invHangMode = false;
  await advance(10000); // 下一轮正常恢复刷新
  const invReqCountRecovered = requests.filter(r => r.url.startsWith('/invocations')).length;
  IL.deactivate();
  Auth.stopPolling();

  console.log(JSON.stringify({
    requestsBeforeLock,
    timersBeforeLock,
    modalClosedOnLock,
    requestsDuringLock60s,
    intervalsDuringLock,
    timeoutsDuringLock,
    nonAuthRequestsOnSettings,
    requestsWhileTabHidden30s,
    processingOnResume,
    processingWhenAwayEmpty,
    processingWhenAwayNonEmpty,
    invReqCount1,
    invReqCountReentry,
    invInFlightHanging,
    invInFlightAfterTimeout,
    invReqCountRecovered,
  }));
})();
"""
    res = _run_node(script)
    assert res["requestsBeforeLock"] >= 4
    assert res["timersBeforeLock"] >= 6
    assert res["modalClosedOnLock"] is True
    assert res["requestsDuringLock60s"] == 0
    assert res["intervalsDuringLock"] == 0
    assert res["timeoutsDuringLock"] == 0
    assert res["nonAuthRequestsOnSettings"] == []
    assert res["requestsWhileTabHidden30s"] == 0
    assert res["processingOnResume"] >= 1
    assert res["processingWhenAwayEmpty"] == 0
    assert res["processingWhenAwayNonEmpty"] >= 1
    assert res["invReqCountReentry"] == res["invReqCount1"]
    assert res["invInFlightHanging"] is True
    assert res["invInFlightAfterTimeout"] is False
    assert res["invReqCountRecovered"] > res["invReqCount1"]
