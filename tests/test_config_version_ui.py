"""规则配置历史版本选择与保存行为测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_rule_history_loads_selected_version_and_saves_target_version():
    script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const saved = [];
const context = {
  console,
  window: { addEventListener() {} },
  document: { addEventListener() {}, getElementById() { return null; } },
  Utils: { escapeHtml: value => String(value ?? '') },
  Toast: { success() {}, error() {} },
  API: {
    getAnalysisRuleVersion: async (ruleId, version) => ({
      config: { rule_id: ruleId, version, rule_name: `历史规则 V${version}` },
    }),
    saveAnalysisRule: async data => {
      saved.push({ ...data });
      return { message: '保存成功' };
    },
  },
};
vm.createContext(context);
vm.runInContext(
  fs.readFileSync('ui/js/ruleConfig.js', 'utf8') + '\nthis.RuleConfig = window.RuleConfig;',
  context,
);

(async () => {
  const ruleConfig = context.RuleConfig;
  ruleConfig.state.editingLatestRule = {
    rule_id: 'amount_check', version: 3, available_versions: [1, 2, 3],
  };
  let loaded;
  ruleConfig.openRuleForm = async (config, options) => { loaded = { config, options }; };
  await ruleConfig.onVersionTargetChange('rule', '1');

  ruleConfig.state.modalType = 'rule';
  ruleConfig.state.editingRule = { rule_id: 'amount_check' };
  ruleConfig.state.ruleVersionTarget = '1';
  ruleConfig.collectRuleFormData = () => ({ rule_id: 'amount_check', rule_name: '修订规则' });
  ruleConfig.validateRuleForm = () => true;
  ruleConfig.closeModal = () => {};
  ruleConfig.loadRules = async () => {};
  await ruleConfig.saveForm();
  ruleConfig.state.ruleVersionTarget = 'new';
  await ruleConfig.saveForm();
  console.log(JSON.stringify({ loaded, saved }));
})().catch(error => {
  console.error(error);
  process.exit(1);
});
"""
    result = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    output = json.loads(result.stdout)

    assert output["loaded"] == {
        "config": {
            "rule_id": "amount_check",
            "version": 1,
            "rule_name": "历史规则 V1",
        },
        "options": {"preserveLatest": True, "targetVersion": "1"},
    }
    assert output["saved"] == [
        {"rule_id": "amount_check", "rule_name": "修订规则", "version": 1},
        {"rule_id": "amount_check", "rule_name": "修订规则"},
    ]


def test_file_reruns_prompt_for_and_pass_selected_config_versions():
    script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const calls = [];
const context = {
  console,
  document: { addEventListener() {} },
  confirm: () => true,
  Utils: { getStageProgress: stage => stage },
  Toast: { info() {}, error() {} },
  TypeParams: {
    promptForVersions: async (typeId, options) => {
      calls.push({ typeId, options });
      return {
        field_versions: options.includeFields ? { revenue: 1 } : {},
        rule_versions: { valid: 2 },
      };
    },
  },
  API: {
    getFileDetail: async () => ({ type_id: 'contract' }),
    retryFileAsync: async (...args) => calls.push({ retry: args }),
  },
};
vm.createContext(context);
vm.runInContext(
  fs.readFileSync('ui/js/app.js', 'utf8') + '\nthis.App = App;',
  context,
);

(async () => {
  const app = context.App;
  app._fileItems = { file1: { file_name: 'contract.pdf' } };
  app.els = {};
  app.closeDrawer = () => {};
  app.addToQueue = () => {};
  app.removeFromQueue = () => {};
  app.loadFileList = () => {};
  await app.rerunStage('extracting', 'file1');
  await app.rerunStage('analyzing', 'file1');
  console.log(JSON.stringify(calls));
})().catch(error => {
  console.error(error);
  process.exit(1);
});
"""
    result = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    calls = json.loads(result.stdout)

    assert calls == [
        {"typeId": "contract", "options": {"includeFields": True}},
        {"retry": [
            "file1", "extracting",
            {"field_versions": {"revenue": 1}, "rule_versions": {"valid": 2}},
        ]},
        {"typeId": "contract", "options": {"includeFields": False}},
        {"retry": [
            "file1", "analyzing",
            {"field_versions": {}, "rule_versions": {"valid": 2}},
        ]},
    ]
