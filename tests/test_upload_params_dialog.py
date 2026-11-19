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
        "field_versions": {},
        "rule_versions": {},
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

    assert result["values"] == {"params": {}, "field_versions": {}, "rule_versions": {}}
    assert result["dialogShown"] is False


def test_upload_dialog_selects_field_rule_and_advanced_versions():
    """普通指标、进阶指标与规则的历史版本分别进入请求映射。"""
    result = _run(
        r"""
sandbox.API.listTypeParams = async () => [];
sandbox.API.getExtractionFields = async () => ([
  { field_id: 'revenue', field_name: '收入', version: 2, available_versions: [1, 2] },
  { field_id: 'advanced_total', field_name: '进阶合计', is_advanced: 1,
    version: 3, available_versions: [1, 2, 3] },
]);
sandbox.API.getAnalysisRules = async () => ([
  { rule_id: 'validity', rule_name: '有效性', version: 2, available_versions: [1, 2] },
]);
versionControls.push(
  { value: '1', dataset: { configKind: 'field', configId: 'revenue' }, focus() {} },
  { value: '2', dataset: { configKind: 'field', configId: 'advanced_total' }, focus() {} },
  { value: '1', dataset: { configKind: 'rule', configId: 'validity' }, focus() {} },
);
const p = TP.promptForUpload('demo');
await new Promise(r => setTimeout(r, 0));
const advancedControlRendered = els['upload-config-versions'].innerHTML.includes('advanced_total');
TP.confirmUploadDialog();
console.log(JSON.stringify({ selection: await p, advancedControlRendered }));
"""
    )

    assert result["selection"] == {
        "params": {},
        "field_versions": {"revenue": 1, "advanced_total": 2},
        "rule_versions": {"validity": 1},
    }
    assert result["advancedControlRendered"] is True
