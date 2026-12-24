"""上传前的入参弹窗交互（ui/js/typeParams.js）。

跑真实的 typeParams.js —— 后端对配了必填入参的类型会直接 400，这道弹窗是
UI 上传路径能不能用的唯一保障，逻辑坏了没有别的地方会报警。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

_RUNNER = r"""
const fs = require('fs');
const vm = require('vm');

function makeEl(id) {
  return {
    id, value: '', textContent: '', innerHTML: '',
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    dataset: {}, focus() {},
    querySelector() { return null; },
  };
}

const els = {};
['upload-params-modal-overlay', 'upload-params-hint',
 'upload-params-fields', 'upload-config-versions', 'upload-params-error',
 'upload-params-title', 'upload-params-submit'].forEach(id => els[id] = makeEl(id));

// 输入框实际由 innerHTML 渲染，这里按 param_key 提供可写桩
const inputs = {};
const versionControls = [];
els['upload-params-modal-overlay'].querySelector = () =>
  inputs['current_date'] || versionControls[0] || null;

const sandbox = {
  console, setTimeout, clearTimeout, Promise,
  document: {
    getElementById: id => els[id] || null,
    querySelector: sel => {
      const m = sel.match(/data-param-key="([^"]+)"/);
      return m ? (inputs[m[1]] || null) : null;
    },
    querySelectorAll: selector => selector === '.upload-config-version-select' ? versionControls : [],
  },
  Utils: { escapeHtml: v => String(v ?? '') },
  Toast: { error: () => {}, success: () => {} },
  API: {
    getCurrentTypeId: () => 'demo',
    listTypeParams: async () => ([
      { param_key: 'current_date', param_name: '当前日期', description: '系统日期',
        default_value: '', required: 1, priority: 0 },
    ]),
    getExtractionFields: async () => [],
    getAnalysisRules: async () => [],
  },
  RuleConfig: { closeInsertTagDropdown() {} },
};
sandbox.sandbox = sandbox;
sandbox.els = els;
sandbox.inputs = inputs;
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync('ui/js/typeParams.js', 'utf8') + '\n;globalThis.__TP = TypeParams;',
  sandbox,
);
const TP = sandbox.__TP;

(async () => {
SCRIPT
})().catch(error => {
  console.error(error);
  process.exit(1);
});
"""


def _run(script: str):
    runner = _RUNNER.replace("SCRIPT", script)
    result = subprocess.run(
        ["node", "-e", runner],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(result.stdout)


def test_upload_dialog_blocks_missing_required_then_resolves():
    """必填未填时拦住不放行；填上后 resolve 出值并关闭弹窗。"""
    result = _run(
        r"""
const out = {};
inputs['current_date'] = { value: '   ', focus() {} };
const p = TP.promptForUpload('demo');
await new Promise(r => setTimeout(r, 0));
out.dialogOpened = els['upload-params-modal-overlay'].classList.contains('active');

TP.confirmUploadDialog();
out.blockedOnMissing = els['upload-params-modal-overlay'].classList.contains('active');
out.errorText = els['upload-params-error'].textContent;

inputs['current_date'] = { value: '2026-09-01', focus() {} };
TP.confirmUploadDialog();
out.resolved = await p;
out.dialogClosed = !els['upload-params-modal-overlay'].classList.contains('active');
console.log(JSON.stringify(out));
"""
    )

    assert result["dialogOpened"] is True
    assert result["blockedOnMissing"] is True
    assert "当前日期" in result["errorText"]
    assert result["resolved"] == {
        "params": {"current_date": "2026-09-01"},
    }
    assert result["dialogClosed"] is True


def test_upload_dialog_cancel_resolves_null():
    """取消返回 null，调用方据此中止上传（而不是当成空参数传上去）。"""
    result = _run(
        r"""
inputs['current_date'] = { value: '2026-09-01', focus() {} };
const p = TP.promptForUpload('demo');
await new Promise(r => setTimeout(r, 0));
TP.cancelUploadDialog();
console.log(JSON.stringify({ cancelled: await p }));
"""
    )

    assert result["cancelled"] is None


def test_upload_dialog_skipped_when_type_has_no_params():
    """没定义入参的类型不弹窗，直接返回空对象——不打扰绝大多数上传。"""
    result = _run(
        r"""
sandbox.API.listTypeParams = async () => [];
const values = await TP.promptForUpload('other');
console.log(JSON.stringify({
  values,
  dialogShown: els['upload-params-modal-overlay'].classList.contains('active'),
}));
"""
    )

    assert result["values"] == {"params": {}}
    assert result["dialogShown"] is False


def test_upload_dialog_does_not_load_or_select_config_versions():
    """即使存在历史版本，上传也不加载配置清单、不展示版本选择。"""
    result = _run(
        r"""
sandbox.API.listTypeParams = async () => [];
let configRequests = 0;
sandbox.API.getExtractionFields = async () => { configRequests++; return []; };
sandbox.API.getAnalysisRules = async () => { configRequests++; return []; };
versionControls.push(
  { value: '1', dataset: { configKind: 'field', configId: 'revenue' }, focus() {} },
  { value: '2', dataset: { configKind: 'field', configId: 'advanced_total' }, focus() {} },
  { value: '1', dataset: { configKind: 'rule', configId: 'validity' }, focus() {} },
);
const p = TP.promptForUpload('demo');
await new Promise(r => setTimeout(r, 0));
const advancedControlRendered = els['upload-config-versions'].innerHTML.includes('advanced_total');
TP.confirmUploadDialog();
console.log(JSON.stringify({ selection: await p, advancedControlRendered, configRequests }));
"""
    )

    assert result["selection"] == {
        "params": {},
    }
    assert result["advancedControlRendered"] is False
    assert result["configRequests"] == 0


def test_upload_dialog_opens_for_click_upload_parser_choice():
    """点击上传无入参类型时也应弹窗，且默认选中当前类型生效解析器并允许切换。"""
    result = _run(
        r"""
sandbox.API.listTypeParams = async () => [];
sandbox.DocTypeManager = { getCurrentEffectiveParser: () => 'pymupdf' };
els['upload-files-summary'] = makeEl('upload-files-summary');
els['upload-files-summary'].style = {};
els['upload-parser-default-hint'] = makeEl('upload-parser-default-hint');
const choiceMineru = makeEl('choice-mineru');
choiceMineru.dataset = { parserChoice: 'mineru' };
choiceMineru.classList.toggle = function(c, force) {
  if (force === undefined) {
    if (this._s.has(c)) this._s.delete(c); else this._s.add(c);
  } else if (force) this._s.add(c); else this._s.delete(c);
};
const choicePymupdf = makeEl('choice-pymupdf');
choicePymupdf.dataset = { parserChoice: 'pymupdf' };
choicePymupdf.classList.toggle = choiceMineru.classList.toggle;
sandbox.document.querySelectorAll = (sel) => {
  if (sel === '#upload-parser-section [data-parser-choice]') return [choiceMineru, choicePymupdf];
  return [];
};

const p = TP.promptForUpload('demo', {
  files: [{ name: 'a.pdf', size: 1024 }],
  requireParserChoice: true,
});
await new Promise(r => setTimeout(r, 0));
const dialogOpened = els['upload-params-modal-overlay'].classList.contains('active');
const initialFastSelected = choicePymupdf.classList.contains('is-selected');
TP.selectUploadParser('mineru');
const switchedToMineru = choiceMineru.classList.contains('is-selected') && !choicePymupdf.classList.contains('is-selected');
TP.confirmUploadDialog();
const resolved = await p;
console.log(JSON.stringify({ dialogOpened, initialFastSelected, switchedToMineru, resolved }));
"""
    )

    assert result["dialogOpened"] is True
    assert result["initialFastSelected"] is True
    assert result["switchedToMineru"] is True
    assert result["resolved"] == {"params": {}, "parser": "mineru"}


def test_upload_dialog_skips_when_dropped_with_preset_parser_and_no_params():
    """分屏拖拽直接指定解析器且类型无入参时，不弹窗直接按预设解析器返回。"""
    result = _run(
        r"""
sandbox.API.listTypeParams = async () => [];
const resolved = await TP.promptForUpload('demo', {
  files: [{ name: 'a.pdf', size: 1024 }],
  presetParser: 'pymupdf',
  requireParserChoice: false,
});
console.log(JSON.stringify({
  resolved,
  dialogShown: els['upload-params-modal-overlay'].classList.contains('active'),
}));
"""
    )

    assert result["resolved"] == {"params": {}, "parser": "pymupdf"}
    assert result["dialogShown"] is False


def test_file_table_has_dedicated_parser_column():
    """文档库表格必须有独立的「解析方式」列，且状态列不再混排精准/快速徽标。"""
    html = (ROOT / "ui/index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "ui/js/app.js").read_text(encoding="utf-8")

    thead = html.split('<table class="file-table">', 1)[1].split("</thead>", 1)[0]
    assert '<th class="col-parser">解析方式</th>' in thead
    assert 'colspan="6"' not in app_js
    assert 'colspan="7"' in app_js
    assert '<td class="col-parser">' in app_js

    status_cell = app_js.split('<td class="col-status">', 1)[1].split("</td>", 1)[0]
    assert "parserBadge" not in status_cell
    assert "status-cell-wrap" not in status_cell


def test_window_drag_split_activates_and_dispatches_parser():
    """拖拽文件到页面任意处应激活左右分屏并高亮，松手后按左右区对应解析器分发上传。"""
    drag_runner = r"""
const fs = require('fs');
const vm = require('vm');

function makeClassList(initial = []) {
  const s = new Set(initial);
  return {
    add(...args) { args.forEach(a => s.add(a)); },
    remove(...args) { args.forEach(a => s.delete(a)); },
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

function makeStubEl(id = '', initialClasses = []) {
  return {
    id,
    dataset: {},
    classList: makeClassList(initialClasses),
    addEventListener() {},
    querySelectorAll() { return []; },
    contains() { return false; },
    closest() { return null; },
    getBoundingClientRect() { return { left: 100, right: 500, top: 100, bottom: 280, width: 400 }; },
  };
}

const windowHandlers = {};
const pageContainer = makeStubEl('page-file-processing', ['page-container', 'active']);
const zonePrecise = makeStubEl('', ['upload-split-zone', 'zone-precise']);
zonePrecise.dataset = { dropParser: 'mineru' };
zonePrecise.closest = sel => (sel === '.upload-split-zone[data-drop-parser]' ? zonePrecise : null);

const zoneFast = makeStubEl('', ['upload-split-zone', 'zone-fast']);
zoneFast.dataset = { dropParser: 'pymupdf' };
zoneFast.closest = sel => (sel === '.upload-split-zone[data-drop-parser]' ? zoneFast : null);

const uploadArea = makeStubEl('upload-area', ['upload-area']);
uploadArea.querySelectorAll = sel => (sel === '.upload-split-zone[data-drop-parser]' ? [zonePrecise, zoneFast] : []);
uploadArea.contains = el => el === uploadArea || el === zonePrecise || el === zoneFast;
uploadArea.closest = sel => (sel === '.page-container' ? pageContainer : null);

const stubIds = {
  'page-file-processing': pageContainer,
  'upload-area': uploadArea,
};

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise,
  window: {
    innerWidth: 1280,
    innerHeight: 800,
    location: { search: '' },
    addEventListener(type, fn) {
      windowHandlers[type] = windowHandlers[type] || [];
      windowHandlers[type].push(fn);
    },
  },
  document: {
    getElementById: id => stubIds[id] || makeStubEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Utils: {}, Toast: {}, API: {}, RuleConfig: {}, QueueProgress: {}, TypeParams: {}, DocTypeManager: {},
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('ui/js/app.js', 'utf8') + '\n;globalThis.__App = App;', sandbox);
const App = sandbox.__App;

App.els = {
  uploadArea,
  fileInput: makeStubEl('file-input'),
  statusFilter: makeStubEl('status-filter'),
  selectAll: makeStubEl('select-all'),
  batchDeleteBtn: makeStubEl('batch-delete-btn'),
  drawerClose: makeStubEl('drawer-close'),
  drawerOverlay: makeStubEl('drawer-overlay'),
  retryBtn: makeStubEl('retry-btn'),
  queueContainer: makeStubEl('queue-container'),
};

const dispatched = [];
App.handleFiles = (files, opts) => dispatched.push({ count: files.length, opts });
App.bindEvents();

const fire = (type, ev) => {
  (windowHandlers[type] || []).forEach(fn => fn({
    preventDefault() {},
    dataTransfer: { types: ['Files'], files: [{ name: 'doc.pdf' }], dropEffect: '' },
    clientX: 0,
    clientY: 0,
    target: null,
    relatedTarget: null,
    ...ev,
  }));
};

// 1. 拖到页面外围空白区：激活左右分屏，无具体悬停区
fire('dragenter', { target: pageContainer, clientX: 600, clientY: 600 });
const activeAfterEnter = uploadArea.classList.contains('drag-split-active');
const hoverAfterEnter = uploadArea.classList.contains('has-zone-hover');

// 2. 悬停右侧「快速」块
fire('dragover', { target: zoneFast, clientX: 400, clientY: 180 });
const hasHoverRight = uploadArea.classList.contains('has-zone-hover');
const fastZoneHovered = zoneFast.classList.contains('zone-hover');
const preciseZoneHovered = zonePrecise.classList.contains('zone-hover');

// 3. 在右侧松手 -> 触发 pymupdf 上传并收起分屏
fire('drop', { target: zoneFast, clientX: 400, clientY: 180 });
const activeAfterDrop = uploadArea.classList.contains('drag-split-active');

// 4. 在上传区左半边边界坐标松手 -> 兜底触发 mineru 上传
fire('dragenter', { target: pageContainer, clientX: 150, clientY: 150 });
fire('drop', { target: uploadArea, clientX: 150, clientY: 150 });

console.log(JSON.stringify({
  activeAfterEnter,
  hoverAfterEnter,
  hasHoverRight,
  fastZoneHovered,
  preciseZoneHovered,
  activeAfterDrop,
  dispatched,
}));
"""
    proc = subprocess.run(
        ["node", "-e", drag_runner],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["activeAfterEnter"] is True
    assert res["hoverAfterEnter"] is False
    assert res["hasHoverRight"] is True
    assert res["fastZoneHovered"] is True
    assert res["preciseZoneHovered"] is False
    assert res["activeAfterDrop"] is False
    assert res["dispatched"] == [
        {"count": 1, "opts": {"presetParser": "pymupdf", "fromDrop": True}},
        {"count": 1, "opts": {"presetParser": "mineru", "fromDrop": True}},
    ]


def test_poll_queue_syncs_file_list_rows_and_stale_processing():
    """轮询阶段变化应原地同步文件列表行；表格残留已结束的处理中行时应触发刷新。"""
    poll_runner = r"""
const fs = require('fs');
const vm = require('vm');

function makeBadge(cls, text) {
  return { className: cls, textContent: text, title: '' };
}

const rows = {
  f_live: {
    statusBadge: makeBadge('status-badge status-queued', '排队中'),
    parserBadge: makeBadge('parser-badge parser-precise', '精准'),
    querySelector(sel) {
      if (sel === '.col-status .status-badge') return this.statusBadge;
      if (sel === '.col-parser .parser-badge') return this.parserBadge;
      return null;
    },
  },
  f_stale: {
    statusBadge: makeBadge('status-badge status-processing', '解析中'),
    parserBadge: makeBadge('parser-badge parser-fast', '快速'),
    querySelector(sel) {
      if (sel === '.col-status .status-badge') return this.statusBadge;
      if (sel === '.col-parser .parser-badge') return this.parserBadge;
      return null;
    },
  },
};

const apiMock = {
  getCurrentTypeId: () => 'default',
  processingQueue: [],
  statuses: {},
  getProcessing: async () => apiMock.processingQueue,
  getFileStatus: async id => apiMock.statuses[id] || { progress: 'complete' },
};

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Promise,
  CSS: { escape: v => String(v) },
  window: { addEventListener() {}, location: { search: '' } },
  document: {
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    dispatchEvent() {},
  },
  Toast: { success() {}, error() {}, info() {} },
  API: apiMock,
  RuleConfig: {}, QueueProgress: {}, TypeParams: {}, DocTypeManager: {},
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

let loadCount = 0;
App.loadFileList = () => { loadCount += 1; };
App.renderQueue = () => {};
App.els = {
  fileListBody: {
    querySelector(sel) {
      const m = sel.match(/data-id="([^"]+)"/);
      return m ? (rows[m[1]] || null) : null;
    },
  },
};

(async () => {
  // 场景 1：列表行处于 queued，轮询到 extracting 时原地更新，无筛选时不重拉全表
  App._fileItems = {
    f_live: { file_id: 'f_live', file_name: 'a.pdf', progress: 'queued', parser: 'mineru' },
  };
  App.state.queue.set('f_live', { fileName: 'a.pdf', stage: 'queued', progress: 0, typeId: 'default' });
  apiMock.processingQueue = [
    { file_id: 'f_live', file_name: 'a.pdf', progress: 'extracting', parser: 'pymupdf', type_id: 'default' },
  ];
  await App.pollQueueStatus();
  const s1Progress = App._fileItems.f_live.progress;
  const s1BadgeText = rows.f_live.statusBadge.textContent;
  const s1BadgeClass = rows.f_live.statusBadge.className;
  const s1ParserText = rows.f_live.parserBadge.textContent;
  const s1Loads = loadCount;

  // 场景 2：f_live 出队完成，立即原地切成已完成并触发 loadFileList()
  apiMock.processingQueue = [];
  apiMock.statuses.f_live = { progress: 'complete' };
  await App.pollQueueStatus();
  await new Promise(r => setTimeout(r, 350));
  const s2Progress = App._fileItems.f_live.progress;
  const s2BadgeText = rows.f_live.statusBadge.textContent;
  const s2BadgeClass = rows.f_live.statusBadge.className;
  const s2Loads = loadCount;

  // 场景 3：未进 queue 的陈旧处理中行 f_stale 已不在 /file/processing，触发对账刷新
  loadCount = 0;
  App.state.queue.clear();
  App._fileItems = {
    f_stale: { file_id: 'f_stale', file_name: 'b.pdf', progress: 'parsing', parser: 'pymupdf' },
  };
  apiMock.processingQueue = [];
  await App.pollQueueStatus();
  await new Promise(r => setTimeout(r, 350));
  const s3Loads = loadCount;

  console.log(JSON.stringify({
    s1Progress, s1BadgeText, s1BadgeClass, s1ParserText, s1Loads,
    s2Progress, s2BadgeText, s2BadgeClass, s2Loads,
    s3Loads,
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", poll_runner],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["s1Progress"] == "extracting"
    assert res["s1BadgeText"] == "提取中"
    assert res["s1BadgeClass"] == "status-badge status-processing"
    assert res["s1ParserText"] == "快速"
    assert res["s1Loads"] == 0
    assert res["s2Progress"] == "complete"
    assert res["s2BadgeText"] == "已完成"
    assert res["s2BadgeClass"] == "status-badge status-complete"
    assert res["s2Loads"] == 1
    assert res["s3Loads"] == 1



