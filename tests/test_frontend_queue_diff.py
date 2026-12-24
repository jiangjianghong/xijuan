"""前端队列增量 Diff 渲染与 QueueProgress 全局缓存测试（Bug 55）。

覆盖：
1. ui/js/app.js 与 ui/js/queueProgress.js 的 node --check 语法检查；
2. QueueProgress 按 SVG path d 全局 Map 缓存（上限 64 LRU）与 < 0.001 跳过写入；
3. renderQueue() 增量 DOM diff（永不整容器覆写 innerHTML、保留节点身份、按需 insertBefore、
   结构变化允许替换、局部 lucide.createIcons({ root })、批量入队仅 1 次 renderQueue、
   50 文件场景 getPointAtLength <= 500、委托取消等待/上传中任务）；
4. pollQueueStatus() dirty 标记（30 个无变化文件连续 3 轮 0 次 renderQueue / 0 次 DOM 写；
   2 个变化仅 1 次 renderQueue 且仅写 2 张卡）；
5. scheduleLoadFileList(300) 防抖合并（20 次完成仅 1 次请求）与主动翻页/筛选立即取消待决定时器；
6. 出队终态查询有界并发池（MAX_DEQUEUE_STATUS_CONCURRENCY = 4）。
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


def test_queue_diff_js_syntax_check():
    """目标 JS 文件必须通过 node --check 语法检查。"""
    for rel in ("ui/js/app.js", "ui/js/queueProgress.js"):
        proc = subprocess.run(
            ["node", "--check", rel],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"{rel} 语法检查失败:\n{proc.stderr}"


def test_queue_progress_global_d_cache_epsilon_and_lru_cap():
    """同尺寸 path d 全局仅采样 1 次，进度差 < 0.001 跳过写入，上限 64 条 LRU 淘汰。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let pointCalls = 0;
let setAttrCalls = 0;
let labelWrites = 0;

function makeClassList() {
  const s = new Set();
  return {
    add(c) { s.add(c); },
    remove(c) { s.delete(c); },
    contains(c) { return s.has(c); },
  };
}

function makeCard(dStr) {
  let pathD = '';
  let labelText = '';
  const guide = {
    getAttribute: k => (k === 'd' ? dStr : null),
    getTotalLength: () => 400,
    getPointAtLength: pos => {
      pointCalls += 1;
      return { x: pos * 0.5, y: pos * 0.25 };
    },
  };
  const progressPath = {
    setAttribute(k, v) {
      if (k === 'd') {
        setAttrCalls += 1;
        pathD = v;
      }
    },
    getAttribute: k => (k === 'd' ? pathD : null),
  };
  const percentLabel = {
    get textContent() { return labelText; },
    set textContent(v) { labelWrites += 1; labelText = v; },
  };
  return {
    classList: makeClassList(),
    querySelector(sel) {
      if (sel === '[data-upload-progress-path]') return progressPath;
      if (sel === '[data-upload-progress-guide]') return guide;
      if (sel === '[data-upload-percent]') return percentLabel;
      return null;
    },
    getPathD: () => pathD,
    getLabel: () => labelText,
    setGuideD: nextD => { dStr = nextD; },
  };
}

const sandbox = { console, Map, WeakMap, Set, Array, Number, Math };
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/queueProgress.js', 'utf8') + '\n;globalThis.__QP = QueueProgress;',
  sandbox,
);
const QP = sandbox.__QP;
const sameD = 'M133 2 H246 A18 18 0 0 1 264 20 V88 A18 18 0 0 1 246 106 H20 A18 18 0 0 1 2 88 V20 A18 18 0 0 1 20 2 H133';

// 1) 50 张同尺寸卡片只采样 1 次（401 个点）
for (let i = 0; i < 50; i++) {
  const card = makeCard(sameD);
  QP.updateCard(card, 35);
}
const pointsAfter50Cards = pointCalls;

// 2) 单节点进度差值 < 0.001（即 < 0.1%）跳过写入，累积 >= 0.001 才写入；0 与 100 边界必写
const single = makeCard(sameD);
setAttrCalls = 0;
labelWrites = 0;
QP.updateCard(single, 50.0);
const writesAfterFirst = setAttrCalls;
QP.updateCard(single, 50.04); // diff = 0.0004 < 0.001
QP.updateCard(single, 50.08); // 相对上次写入 50.0 的 diff = 0.0008 < 0.001
const writesAfterMicro = setAttrCalls;
QP.updateCard(single, 50.12); // diff = 0.0012 >= 0.001 -> 应写入
const writesAfterCumulative = setAttrCalls;
QP.updateCard(single, 99.96);
const before100 = setAttrCalls;
QP.updateCard(single, 100); // 精确 100% 边界不得跳过
const writesAt100 = setAttrCalls - before100;
QP.updateCard(single, 0.04);
const before0 = setAttrCalls;
QP.updateCard(single, 0); // 精确 0% 边界不得跳过
const writesAt0 = setAttrCalls - before0;

// 不确定态重复调用跳过写入
const indCard = makeCard(sameD);
setAttrCalls = 0;
QP.updateCard(indCard, null);
QP.updateCard(indCard, null);
const indeterminateWrites = setAttrCalls;

// 3) 同一卡片尺寸变化（guide d 改变）重新采样并更新
const resizePointsBefore = pointCalls;
single.setGuideD('M10 10 H200 V90 H10 Z');
QP.updateCard(single, 50);
const resizeSampled = pointCalls - resizePointsBefore;

// 4) 验证 64 条缓存上限与 LRU 淘汰
const beforeCap = pointCalls;
for (let i = 0; i < 65; i++) {
  QP.updateCard(makeCard(`M0 0 H${100 + i} V50 H0 Z`), 20);
}
const after65Distinct = pointCalls - beforeCap;
// 最老的 i=0 已被淘汰，重采 401 点；最新的 i=64 仍在缓存，不重采
const beforeRecheckHot = pointCalls;
QP.updateCard(makeCard('M0 0 H164 V50 H0 Z'), 40);
const hotRecheckPoints = pointCalls - beforeRecheckHot;
const beforeRecheckEvicted = pointCalls;
QP.updateCard(makeCard('M0 0 H100 V50 H0 Z'), 40);
const evictedRecheckPoints = pointCalls - beforeRecheckEvicted;

console.log(JSON.stringify({
  pointsAfter50Cards,
  writesAfterFirst,
  writesAfterMicro,
  writesAfterCumulative,
  writesAt100,
  writesAt0,
  indeterminateWrites,
  resizeSampled,
  after65Distinct,
  hotRecheckPoints,
  evictedRecheckPoints,
}));
"""
    res = _run_node(script)
    assert res["pointsAfter50Cards"] == 401
    assert res["writesAfterFirst"] == 1
    assert res["writesAfterMicro"] == 1
    assert res["writesAfterCumulative"] == 2
    assert res["writesAt100"] == 1
    assert res["writesAt0"] == 1
    assert res["indeterminateWrites"] == 1
    assert res["resizeSampled"] == 401
    assert res["after65Distinct"] == 65 * 401
    assert res["hotRecheckPoints"] == 0
    assert res["evictedRecheckPoints"] == 401


def _build_dom_harness_js() -> str:
    """构造可精确记录 DOM 写操作与 lucide 调用作用域的最小 DOM 沙箱代码。"""
    return r"""
const stats = {
  containerInnerHtmlWrites: 0,
  appendChild: 0,
  insertBefore: 0,
  removeChild: 0,
  replaceChild: 0,
  textWrites: 0,
  attrWrites: 0,
  styleWrites: 0,
  classWrites: 0,
  lucideRoots: [],
  pointAtLengthCalls: 0,
};

function resetStats() {
  stats.containerInnerHtmlWrites = 0;
  stats.appendChild = 0;
  stats.insertBefore = 0;
  stats.removeChild = 0;
  stats.replaceChild = 0;
  stats.textWrites = 0;
  stats.attrWrites = 0;
  stats.styleWrites = 0;
  stats.classWrites = 0;
  stats.lucideRoots = [];
  stats.pointAtLengthCalls = 0;
}

function makeClassList(el) {
  return {
    add(cls) {
      const s = new Set((el._className || '').split(/\s+/).filter(Boolean));
      if (!s.has(cls)) { s.add(cls); el._className = [...s].join(' '); stats.classWrites += 1; }
    },
    remove(cls) {
      const s = new Set((el._className || '').split(/\s+/).filter(Boolean));
      if (s.has(cls)) { s.delete(cls); el._className = [...s].join(' '); stats.classWrites += 1; }
    },
    contains(cls) {
      return (el._className || '').split(/\s+/).filter(Boolean).includes(cls);
    },
  };
}

function createNode(tag = 'DIV', opts = {}) {
  const isContainer = !!opts.isContainer;
  const listeners = {};
  const node = {
    tagName: tag.toUpperCase(),
    _className: '',
    _text: '',
    _innerHTML: '',
    attrs: {},
    dataset: {},
    children: [],
    parentNode: null,
    style: new Proxy({}, {
      set(target, prop, value) {
        stats.styleWrites += 1;
        target[prop] = value;
        return true;
      },
    }),
    get className() { return this._className; },
    set className(val) {
      stats.classWrites += 1;
      this._className = String(val ?? '');
    },
    get textContent() { return this._text; },
    set textContent(val) {
      stats.textWrites += 1;
      this._text = String(val ?? '');
    },
    get innerHTML() { return this._innerHTML; },
    set innerHTML(val) {
      if (isContainer) stats.containerInnerHtmlWrites += 1;
      this._innerHTML = String(val ?? '');
      this.children = [];
      if (this._innerHTML.includes('queue-upload-card')) {
        const card = createNode('DIV');
        const idMatch = this._innerHTML.match(/data-id="([^"]*)"/);
        const clsMatch = this._innerHTML.match(/class="(queue-upload-card[^"]*)"/);
        const nameMatch = this._innerHTML.match(/class="queue-card-name" title="([^"]*)"/);
        const stageMatch = this._innerHTML.match(/class="queue-card-stage">([^<]*)</);
        const guideMatch = this._innerHTML.match(/data-upload-progress-guide d="([^"]*)"/);
        const errMatch = this._innerHTML.match(/class="queue-upload-error"[^>]*>([^<]*)</);
        card._className = clsMatch ? clsMatch[1] : 'queue-upload-card';
        if (idMatch) { card.attrs['data-id'] = idMatch[1]; card.dataset.id = idMatch[1]; }

        const guide = createNode('PATH');
        guide.attrs['data-upload-progress-guide'] = '';
        guide.attrs.d = guideMatch ? guideMatch[1] : '';
        guide.getTotalLength = () => 400;
        guide.getPointAtLength = pos => {
          stats.pointAtLengthCalls += 1;
          return { x: pos * 0.5, y: pos * 0.25 };
        };
        const progPath = createNode('PATH');
        progPath.attrs['data-upload-progress-path'] = '';
        const iconWrap = createNode('DIV');
        iconWrap._className = 'queue-upload-icon';
        iconWrap._innerHTML = this._innerHTML.includes('data-lucide="clock"') ? '<i data-lucide="clock"></i>' : '<i data-lucide="upload-cloud"></i>';
        const copyEl = createNode('DIV');
        copyEl._className = 'queue-upload-copy';
        const nameEl = createNode('DIV');
        nameEl._className = 'queue-card-name';
        nameEl._text = nameMatch ? nameMatch[1] : '';
        const stageEl = createNode('DIV');
        stageEl._className = 'queue-card-stage';
        stageEl._text = stageMatch ? stageMatch[1] : '';
        copyEl.children.push(nameEl, stageEl);
        nameEl.parentNode = copyEl;
        stageEl.parentNode = copyEl;
        if (errMatch) {
          const errEl = createNode('DIV');
          errEl._className = 'queue-upload-error';
          errEl._text = errMatch[1];
          errEl.parentNode = copyEl;
          copyEl.children.push(errEl);
        }
        const actionsEl = createNode('DIV');
        actionsEl._className = 'queue-upload-actions';
        const actMatch = this._innerHTML.match(/class="queue-upload-actions">([\s\S]*?)<\/div>/);
        actionsEl._innerHTML = actMatch ? actMatch[1] : '';
        const percentEl = createNode('SPAN');
        percentEl.attrs['data-upload-percent'] = '';
        percentEl._text = '上传中';
        if (actionsEl._innerHTML.includes('data-upload-percent')) {
          actionsEl.children.push(percentEl);
          percentEl.parentNode = actionsEl;
        }
        card.children.push(guide, progPath, iconWrap, copyEl, actionsEl);
        [guide, progPath, iconWrap, copyEl, actionsEl].forEach(c => { c.parentNode = card; });
        card.parentNode = this;
        this.children = [card];
      } else if (this._innerHTML.includes('class="queue-card"')) {
        const card = createNode('DIV');
        const idMatch = this._innerHTML.match(/data-id="([^"]*)"/);
        const nameMatch = this._innerHTML.match(/class="queue-card-name" title="([^"]*)"/);
        const stageMatch = this._innerHTML.match(/class="queue-card-stage">([^<]*)</);
        const widthMatch = this._innerHTML.match(/style="width:\s*([^"]+)"/);
        card._className = 'queue-card';
        if (idMatch) { card.attrs['data-id'] = idMatch[1]; card.dataset.id = idMatch[1]; }
        const nameEl = createNode('DIV');
        nameEl._className = 'queue-card-name';
        nameEl._text = nameMatch ? nameMatch[1] : '';
        const barEl = createNode('DIV');
        barEl._className = 'queue-progress-bar';
        barEl.style.width = widthMatch ? widthMatch[1] : '0%';
        const stageEl = createNode('DIV');
        stageEl._className = 'queue-card-stage';
        stageEl._text = stageMatch ? stageMatch[1] : '';
        card.children.push(nameEl, barEl, stageEl);
        [nameEl, barEl, stageEl].forEach(c => { c.parentNode = card; });
        card.parentNode = this;
        this.children = [card];
      }
    },
    get firstElementChild() { return this.children[0] || null; },
    get nextElementSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    setAttribute(k, v) {
      stats.attrWrites += 1;
      this.attrs[k] = String(v);
      if (k === 'data-id') this.dataset.id = String(v);
    },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    },
    appendChild(child) {
      stats.appendChild += 1;
      if (child.parentNode) {
        const prevIdx = child.parentNode.children.indexOf(child);
        if (prevIdx >= 0) child.parentNode.children.splice(prevIdx, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      stats.insertBefore += 1;
      if (child.parentNode) {
        const prevIdx = child.parentNode.children.indexOf(child);
        if (prevIdx >= 0) child.parentNode.children.splice(prevIdx, 1);
      }
      child.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, child);
      else this.children.push(child);
      return child;
    },
    removeChild(child) {
      stats.removeChild += 1;
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    replaceChild(newChild, oldChild) {
      stats.replaceChild += 1;
      if (newChild.parentNode) {
        const prevIdx = newChild.parentNode.children.indexOf(newChild);
        if (prevIdx >= 0) newChild.parentNode.children.splice(prevIdx, 1);
      }
      const idx = this.children.indexOf(oldChild);
      newChild.parentNode = this;
      if (idx >= 0) this.children.splice(idx, 1, newChild);
      oldChild.parentNode = null;
      return oldChild;
    },
    querySelector(sel) {
      const mId = sel.match(/^\[data-id="([^"]*)"\]$/);
      if (mId) return this.children.find(c => c.attrs['data-id'] === mId[1]) || null;
      if (sel.startsWith('.')) {
        const cls = sel.slice(1);
        for (const ch of this.children) {
          if (ch.classList.contains(cls)) return ch;
          const found = ch.querySelector(sel);
          if (found) return found;
        }
        return null;
      }
      const mAttr = sel.match(/^\[(data-[a-z-]+)\]$/);
      if (mAttr) {
        const attr = mAttr[1];
        for (const ch of this.children) {
          if (Object.prototype.hasOwnProperty.call(ch.attrs, attr)) return ch;
          const found = ch.querySelector(sel);
          if (found) return found;
        }
        return null;
      }
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '[data-lucide]') {
        const hits = [];
        if (this._innerHTML && this._innerHTML.includes('data-lucide=')) hits.push({ _icon: true });
        for (const ch of this.children) {
          hits.push(...ch.querySelectorAll(sel));
        }
        return hits;
      }
      return [];
    },
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatch(type, ev) {
      (listeners[type] || []).forEach(fn => fn(ev));
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (sel === '[data-id]' && cur.attrs && Object.prototype.hasOwnProperty.call(cur.attrs, 'data-id')) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
  };
  node.classList = makeClassList(node);
  return node;
}
"""


def test_render_queue_incremental_diff_icons_and_batch_enqueue():
    """批量 50 文件仅 1 次 renderQueue、局部 lucide root、<=500 次采样、节点复用与事件委托取消。"""
    script = _build_dom_harness_js() + r"""
const fs = require('fs');
const vm = require('vm');

const xhrInstances = [];
class FakeFormData { append() {} }
class FakeXHR {
  constructor() {
    this.upload = {};
    this.status = 0;
    this.responseText = '';
    this.aborted = false;
    xhrInstances.push(this);
  }
  open() {}
  setRequestHeader() {}
  send() {}
  abort() { this.aborted = true; if (this.onabort) this.onabort(); }
}

let seq = 0;
const queueContainer = createNode('DIV', { isContainer: true });
const fileInput = createNode('INPUT');
fileInput.value = '';
const docStub = {
  getElementById: () => null,
  createElement: tag => createNode(tag),
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  dispatchEvent() {},
};

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, WeakMap, Set, Array, Number, Math, Object,
  CSS: { escape: v => String(v) },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  CustomEvent: class CustomEvent { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: docStub,
  lucide: {
    createIcons(opts) {
      stats.lucideRoots.push(opts && opts.root ? opts.root : 'GLOBAL');
    },
  },
  Toast: { info() {}, error() {}, success() {} },
  API: {
    baseUrl: '',
    getCurrentTypeId: () => 't1',
    _formatError: d => d || '',
    getProcessing: async () => [],
    getFileStatus: async () => ({ progress: 'complete' }),
  },
  TypeParams: {
    promptForUpload: async () => ({ params: {}, parser: 'mineru' }),
  },
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/queueProgress.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/app.js', 'utf8')
  + '\n;globalThis.__App = App; globalThis.__Utils = Utils;',
  sandbox,
);
const App = sandbox.__App;
sandbox.__Utils.generateId = () => `q_${++seq}`;

App.els = {
  uploadArea: createNode('DIV'),
  fileInput,
  queueContainer,
  statusFilter: createNode('SELECT'),
  selectAll: createNode('INPUT'),
  batchDeleteBtn: createNode('BUTTON'),
  drawerClose: createNode('BUTTON'),
  drawerOverlay: createNode('DIV'),
  retryBtn: createNode('BUTTON'),
  fileListBody: createNode('TBODY'),
};
App.loadFileList = () => {};
App.bindEvents();

const origRender = App.renderQueue.bind(App);
let renderCount = 0;
App.renderQueue = function () {
  renderCount += 1;
  return origRender();
};

(async () => {
  // 1) 一次性拖入 50 个 PDF
  const files = Array.from({ length: 50 }, (_, i) => ({ name: `f_${i + 1}.pdf` }));
  await App.handleFiles(files);

  const countAfter50 = queueContainer.children.length;
  const containerHtmlWrites50 = stats.containerInnerHtmlWrites;
  const lucideAllScoped = stats.lucideRoots.length > 0 && stats.lucideRoots.every(r => r !== 'GLOBAL' && r !== docStub && r !== queueContainer);
  const pointCalls50 = stats.pointAtLengthCalls;
  const node1Before = queueContainer.children[0];
  const node40Before = queueContainer.children[39];
  const rendersFor50 = renderCount; // 1 次批量 + 3 次启动上传（waiting_upload -> uploading）

  // 2) 未变化的重绘：零 DOM 写、零 icon 扫描、节点引用完全一致
  resetStats();
  App.renderQueue();
  const noopWrites = stats.containerInnerHtmlWrites + stats.appendChild + stats.insertBefore + stats.removeChild + stats.replaceChild + stats.textWrites + stats.attrWrites + stats.styleWrites + stats.classWrites;
  const noopLucideCalls = stats.lucideRoots.length;
  const sameRefAfterNoop = queueContainer.children[0] === node1Before && queueContainer.children[39] === node40Before;

  // 3) 结构变更（upload -> pipeline）：仅替换该节点，兄弟节点保持同一对象引用
  resetStats();
  App.replaceQueueId('q_1', 'real_1', { fileName: 'f_1.pdf', stage: 'queued', progress: 0, typeId: 't1' });
  const replacedCardClass = queueContainer.children[0].className;
  const siblingPreserved = queueContainer.children[39] === node40Before;
  const replaceSnapshotSize = App._queueCardSnapshots.size;

  // 4) 通过容器事件委托取消等待中的 q_10 与上传中的 q_2
  const card10 = queueContainer.querySelector('[data-id="q_10"]');
  const cancelBtn10 = { dataset: { queueAction: 'cancel-upload' }, closest: sel => (sel === '[data-queue-action]' ? cancelBtn10 : card10) };
  queueContainer.dispatch('click', { target: cancelBtn10 });
  const q10Removed = !App.state.queue.has('q_10') && !queueContainer.querySelector('[data-id="q_10"]');
  const anyAbortForWaiting = xhrInstances.some(x => x.aborted);

  const card2 = queueContainer.querySelector('[data-id="q_2"]');
  const cancelBtn2 = { dataset: { queueAction: 'cancel-upload' }, closest: sel => (sel === '[data-queue-action]' ? cancelBtn2 : card2) };
  queueContainer.dispatch('click', { target: cancelBtn2 });
  const q2Removed = !App.state.queue.has('q_2');
  const firstActiveAborted = xhrInstances[1].aborted;

  // 5) 顺序变化时仅对错位节点执行 insertBefore
  App.state.queue.clear();
  App.state.queue.set('a', { fileName: 'a.pdf', stage: 'parsing', progress: 15, typeId: 't1' });
  App.state.queue.set('b', { fileName: 'b.pdf', stage: 'chunking', progress: 50, typeId: 't1' });
  App.state.queue.set('c', { fileName: 'c.pdf', stage: 'embedding', progress: 70, typeId: 't1' });
  App.renderQueue();
  const refA = queueContainer.children[0];
  const refB = queueContainer.children[1];
  const refC = queueContainer.children[2];
  resetStats();
  App.state.queue = new Map([
    ['c', { fileName: 'c.pdf', stage: 'embedding', progress: 70, typeId: 't1' }],
    ['a', { fileName: 'a.pdf', stage: 'parsing', progress: 15, typeId: 't1' }],
    ['b', { fileName: 'b.pdf', stage: 'chunking', progress: 50, typeId: 't1' }],
  ]);
  App.renderQueue();
  const reorderInserts = stats.insertBefore;
  const reorderRefsPreserved = queueContainer.children[0] === refC && queueContainer.children[1] === refA && queueContainer.children[2] === refB;

  // 6) 清空队列写入 1 次空态占位；再次空队列渲染零 DOM 写
  App.state.queue.clear();
  App.renderQueue();
  const emptyClass = queueContainer.children[0] && queueContainer.children[0].className;
  resetStats();
  App.renderQueue();
  const emptyNoopWrites = stats.containerInnerHtmlWrites + stats.appendChild + stats.insertBefore + stats.removeChild;
  const emptySnapshotSize = App._queueCardSnapshots.size;

  console.log(JSON.stringify({
    countAfter50,
    containerHtmlWrites50,
    lucideAllScoped,
    pointCalls50,
    rendersFor50,
    noopWrites,
    noopLucideCalls,
    sameRefAfterNoop,
    replacedCardClass,
    siblingPreserved,
    replaceSnapshotSize,
    q10Removed,
    anyAbortForWaiting,
    q2Removed,
    firstActiveAborted,
    reorderInserts,
    reorderRefsPreserved,
    emptyClass,
    emptyNoopWrites,
    emptySnapshotSize,
  }));
})();
"""
    res = _run_node(script)
    assert res["countAfter50"] == 50
    assert res["containerHtmlWrites50"] == 0
    assert res["lucideAllScoped"] is True
    assert res["pointCalls50"] <= 500
    assert res["rendersFor50"] == 4  # 1 次批量入队 + 3 次启动上传切状态
    assert res["noopWrites"] == 0
    assert res["noopLucideCalls"] == 0
    assert res["sameRefAfterNoop"] is True
    assert res["replacedCardClass"] == "queue-card"
    assert res["siblingPreserved"] is True
    assert res["replaceSnapshotSize"] == 50
    assert res["q10Removed"] is True
    assert res["anyAbortForWaiting"] is False
    assert res["q2Removed"] is True
    assert res["firstActiveAborted"] is True
    assert res["reorderInserts"] == 1
    assert res["reorderRefsPreserved"] is True
    assert res["emptyClass"] == "queue-empty"
    assert res["emptyNoopWrites"] == 0
    assert res["emptySnapshotSize"] == 0


def test_poll_queue_status_dirty_flag_zero_write_and_partial_update():
    """30 个无变化文件连续 3 轮 0 次渲染/0 次 DOM 写；2 个变化仅 1 次渲染且仅更新 2 张卡。"""
    script = _build_dom_harness_js() + r"""
const fs = require('fs');
const vm = require('vm');

const queueContainer = createNode('DIV', { isContainer: true });
const processingData = Array.from({ length: 30 }, (_, i) => ({
  file_id: `f_${i + 1}`,
  file_name: `doc_${i + 1}.pdf`,
  progress: 'parsing',
  type_id: 't1',
}));

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, WeakMap, Set, Array, Number, Math, Object,
  CSS: { escape: v => String(v) },
  CustomEvent: class CustomEvent { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    getElementById: () => null,
    createElement: tag => createNode(tag),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Toast: { info() {}, error() {}, success() {} },
  API: {
    getCurrentTypeId: () => 't1',
    getProcessing: async () => processingData.map(x => ({ ...x })),
    getFileStatus: async () => ({ progress: 'complete' }),
  },
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/queueProgress.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/app.js', 'utf8')
  + '\n;globalThis.__App = App;',
  sandbox,
);
const App = sandbox.__App;
App.els = { queueContainer, fileListBody: { querySelector: () => null } };
App._fileItems = {};
App.scheduleLoadFileList = () => {};

const origRender = App.renderQueue.bind(App);
let renderCalls = 0;
App.renderQueue = function () {
  renderCalls += 1;
  return origRender();
};

(async () => {
  // 初始化队列
  processingData.forEach(p => {
    App.state.queue.set(p.file_id, {
      fileName: p.file_name,
      stage: p.progress,
      progress: 15,
      typeId: 't1',
    });
  });
  App.renderQueue();
  const initialRefs = queueContainer.children.slice();

  // 连续 3 轮无变化轮询
  renderCalls = 0;
  resetStats();
  await App.pollQueueStatus();
  await App.pollQueueStatus();
  await App.pollQueueStatus();
  const unchangedRenders = renderCalls;
  const unchangedDomWrites = stats.containerInnerHtmlWrites + stats.appendChild + stats.insertBefore + stats.removeChild + stats.replaceChild + stats.textWrites + stats.attrWrites + stats.styleWrites + stats.classWrites;
  const unchangedPointCalls = stats.pointAtLengthCalls;

  // 其中 2 个文件进度变化
  renderCalls = 0;
  resetStats();
  processingData[3].progress = 'extracting';
  processingData[19].progress = 'analyzing';
  await App.pollQueueStatus();
  const partialRenders = renderCalls;
  const partialStyleWrites = stats.styleWrites;
  const partialTextWrites = stats.textWrites;
  const allRefsPreserved = queueContainer.children.every((el, idx) => el === initialRefs[idx]);
  const f4Stage = queueContainer.children[3].querySelector('.queue-card-stage').textContent;
  const f20Stage = queueContainer.children[19].querySelector('.queue-card-stage').textContent;

  // 验证 updateQueueItem 支持对象 patch + skipRender 且兼容旧位置参数
  renderCalls = 0;
  const changedSkip = App.updateQueueItem('f_1', { stage: 'chunking', progress: 50 }, { skipRender: true });
  const rendersWhenSkipped = renderCalls;
  const changedNoop = App.updateQueueItem('f_1', { stage: 'chunking', progress: 50 });
  const rendersWhenNoop = renderCalls;
  const changedLegacy = App.updateQueueItem('f_2', 'embedding', 70);
  const rendersWhenLegacy = renderCalls;

  console.log(JSON.stringify({
    unchangedRenders,
    unchangedDomWrites,
    unchangedPointCalls,
    partialRenders,
    partialStyleWrites,
    partialTextWrites,
    allRefsPreserved,
    f4Stage,
    f20Stage,
    changedSkip,
    rendersWhenSkipped,
    changedNoop,
    rendersWhenNoop,
    changedLegacy,
    rendersWhenLegacy,
  }));
})();
"""
    res = _run_node(script)
    assert res["unchangedRenders"] == 0
    assert res["unchangedDomWrites"] == 0
    assert res["unchangedPointCalls"] == 0
    assert res["partialRenders"] == 1
    assert res["partialStyleWrites"] == 2
    assert res["partialTextWrites"] == 2
    assert res["allRefsPreserved"] is True
    assert res["f4Stage"] == "提取中"
    assert res["f20Stage"] == "分析中"
    assert res["changedSkip"] is True
    assert res["rendersWhenSkipped"] == 0
    assert res["changedNoop"] is False
    assert res["rendersWhenNoop"] == 0
    assert res["changedLegacy"] is True
    assert res["rendersWhenLegacy"] == 1


def test_load_file_list_debounce_and_user_override():
    """100ms 内连续 20 次触发仅发 1 次列表请求；用户主动翻页/切筛选立即取消待决定时器。"""
    script = r"""
const fs = require('fs');
const vm = require('vm');

let now = 0;
let seq = 0;
const timers = new Map();
function fakeSetTimeout(fn, ms) {
  const id = ++seq;
  timers.set(id, { id, fn, due: now + (Number(ms) || 0) });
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

const filterListeners = {};
const statusFilterEl = {
  value: '',
  addEventListener(t, fn) { (filterListeners[t] = filterListeners[t] || []).push(fn); },
};
const stubEl = { addEventListener() {}, querySelectorAll: () => [], closest: () => null, checked: false };

const sandbox = {
  console, Promise, Map, Set, Array, Number, Math,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: () => 1,
  clearInterval() {},
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Toast: { info() {}, error() {}, success() {} },
  API: { getCurrentTypeId: () => 't1' },
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/app.js', 'utf8')
  + '\n;globalThis.__App = App;',
  sandbox,
);
const App = sandbox.__App;
App.els = {
  uploadArea: stubEl,
  fileInput: stubEl,
  queueContainer: stubEl,
  statusFilter: statusFilterEl,
  selectAll: stubEl,
  batchDeleteBtn: stubEl,
  drawerClose: stubEl,
  drawerOverlay: stubEl,
  retryBtn: stubEl,
};
App.bindEvents();

let loadCalls = 0;
App.loadFileList = () => { loadCalls += 1; };

// 1) 100ms 内连续触发 20 次 scheduleLoadFileList(300)
for (let i = 0; i < 20; i++) {
  App.scheduleLoadFileList();
  advance(5);
}
const beforeWindow = loadCalls;
advance(300);
const afterWindow = loadCalls;

// 2) 用户主动切筛选：取消待决防抖并立即请求 1 次，300ms 后不重复请求
loadCalls = 0;
App.scheduleLoadFileList();
advance(100);
statusFilterEl.value = 'complete';
filterListeners.change.forEach(fn => fn());
const afterFilterImmediate = loadCalls;
advance(400);
const afterFilterLater = loadCalls;

// 3) 用户主动翻页：取消待决防抖并立即请求 1 次，300ms 后不重复请求
loadCalls = 0;
App.scheduleLoadFileList();
advance(100);
App.goToPage(2);
const afterPageImmediate = loadCalls;
advance(400);
const afterPageLater = loadCalls;

console.log(JSON.stringify({
  beforeWindow,
  afterWindow,
  afterFilterImmediate,
  afterFilterLater,
  afterPageImmediate,
  afterPageLater,
}));
"""
    res = _run_node(script)
    assert res["beforeWindow"] == 0
    assert res["afterWindow"] == 1
    assert res["afterFilterImmediate"] == 1
    assert res["afterFilterLater"] == 1
    assert res["afterPageImmediate"] == 1
    assert res["afterPageLater"] == 1


def test_dequeue_status_queries_bounded_concurrency():
    """10 个文件同批出队时，状态查询按上限 4 并发推进，且仅触发 1 次 renderQueue 与 1 次防抖刷新。"""
    script = _build_dom_harness_js() + r"""
const fs = require('fs');
const vm = require('vm');

const queueContainer = createNode('DIV', { isContainer: true });
let inFlight = 0;
let maxInFlight = 0;
let statusCalls = 0;
const pending = [];
const toasts = [];
let scheduledRefreshCalls = 0;

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, WeakMap, Set, Array, Number, Math, Object,
  CSS: { escape: v => String(v) },
  CustomEvent: class CustomEvent { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    getElementById: () => null,
    createElement: tag => createNode(tag),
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
  API: {
    getCurrentTypeId: () => 't1',
    getProcessing: async () => [],
    getFileStatus: id => {
      statusCalls += 1;
      inFlight += 1;
      if (inFlight > maxInFlight) maxInFlight = inFlight;
      return new Promise(resolve => {
        pending.push({ id, resolve });
      });
    },
  },
  RuleConfig: {},
  DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/utils.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/queueProgress.js', 'utf8')
  + '\n'
  + fs.readFileSync('ui/js/app.js', 'utf8')
  + '\n;globalThis.__App = App; globalThis.__MAX_DEQ = MAX_DEQUEUE_STATUS_CONCURRENCY; globalThis.__Toast = Toast;',
  sandbox,
);
const App = sandbox.__App;
sandbox.__Toast.info = m => toasts.push(['info', m]);
sandbox.__Toast.error = m => toasts.push(['error', m]);
sandbox.__Toast.success = m => toasts.push(['success', m]);
App.els = { queueContainer, fileListBody: { querySelector: () => null } };
App._fileItems = {};
App.scheduleLoadFileList = () => { scheduledRefreshCalls += 1; };

const origRender = App.renderQueue.bind(App);
let renderCalls = 0;
App.renderQueue = function () {
  renderCalls += 1;
  return origRender();
};

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  for (let i = 1; i <= 10; i++) {
    App.state.queue.set(`f_${i}`, {
      fileName: `doc_${i}.pdf`,
      stage: 'analyzing',
      progress: 95,
      typeId: 't1',
    });
  }
  App.renderQueue();
  renderCalls = 0;

  const pollPromise = App.pollQueueStatus();
  await flush();
  await flush();

  // 首批应立刻并发发出 4 个状态查询，而非 1 个串行
  const initialInFlight = inFlight;
  const rendersAfterDequeue = renderCalls;
  const queueSizeAfterDequeue = App.state.queue.size;

  while (pending.length > 0) {
    const batch = pending.splice(0, pending.length);
    for (const item of batch) {
      inFlight -= 1;
      item.resolve({ progress: item.id === 'f_5' ? 'analyzing_failed' : 'complete' });
    }
    await flush();
    await flush();
  }
  await pollPromise;

  console.log(JSON.stringify({
    maxConst: sandbox.__MAX_DEQ,
    initialInFlight,
    maxInFlight,
    statusCalls,
    rendersAfterDequeue,
    queueSizeAfterDequeue,
    scheduledRefreshCalls,
    successToasts: toasts.filter(t => t[0] === 'success').length,
    errorToasts: toasts.filter(t => t[0] === 'error').length,
  }));
})();
"""
    res = _run_node(script)
    assert res["maxConst"] == 4
    assert res["initialInFlight"] == 4
    assert res["maxInFlight"] == 4
    assert res["statusCalls"] == 10
    assert res["rendersAfterDequeue"] == 1
    assert res["queueSizeAfterDequeue"] == 0
    assert res["scheduledRefreshCalls"] == 1
    assert res["successToasts"] == 9
    assert res["errorToasts"] == 1
