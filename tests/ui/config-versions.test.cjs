// 配置默认版本、命名与独立只读历史预览的真实 DOM 回归测试。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const source = fs.readFileSync(path.join(__dirname, '../../ui/js/ruleConfig.js'), 'utf8');
const apiSource = fs.readFileSync(path.join(__dirname, '../../ui/js/api.js'), 'utf8');

function setup() {
    const dom = new JSDOM('<button id="history-launch">查看版本</button><table><tbody id="fields"></tbody></table><div id="field-empty"></div><table><tbody id="advanced-field-list-body"></tbody></table><div id="advanced-field-empty"></div><table><tbody id="rules"></tbody></table><div id="rule-empty"></div><div id="editor"></div><div id="config-history-modal-overlay"><div><button class="rule-modal-close">关闭</button><h3 id="config-history-title"></h3><nav id="config-history-list"></nav><section id="config-history-preview"></section><button id="history-footer-close">关闭</button></div></div>', { runScripts: 'dangerously', url: 'http://localhost/' });
    const w = dom.window;
    w.Utils = { escapeHtml: value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;') };
    const errors = [], successes = [];
    w.Toast = { error: value => errors.push(value), success: value => successes.push(value) };
    w.TypeParams = { btnHtml: () => '' };
    w.API = {};
    w.eval(source);
    const rc = w.RuleConfig;
    rc.els = { fieldListBody: w.document.getElementById('fields'), fieldEmpty: w.document.getElementById('field-empty'), ruleListBody: w.document.getElementById('rules'), ruleEmpty: w.document.getElementById('rule-empty') };
    rc.state.fields = [
        { field_id: 'revenue', field_name: '收入', source_type: 'table', enabled: 1, version: 3, available_versions: [1, 2, 3], default_version: 2, version_names: { 1: '初稿', 2: '上线版', 3: '待验证' } },
        { field_id: 'advanced', field_name: '进阶收入', source_type: 'text', is_advanced: 1, enabled: 1, version: 2, available_versions: [1, 2], default_version: null },
    ];
    rc.state.rules = [{ rule_id: 'valid', rule_name: '收入有效', rule_type: 'judge', enabled: 1, version: 2, available_versions: [1, 2], default_version: null }];
    const versions = [1, 2, 3].map(version => ({ version, name: rc.state.fields[0].version_names[version], config: { field_id: 'revenue', source_config: { max_length: version * 100 }, prompt: '<search_result>收入</search_result>' }, created_at: '2026-11-25T10:00:00', updated_at: '2026-11-25T11:00:00' }));
    w.API.getExtractionFieldVersions = async () => ({ versions });
    return { w, rc, errors, successes, versions, close: () => w.close() };
}

test('普通字段、进阶字段与规则均有动态最新选项；固定默认不随新增版本移动', () => {
    const { w, rc, close } = setup();
    rc.renderFieldList(); rc.renderRuleList();
    const selects = [...w.document.querySelectorAll('.config-default-version')];
    assert.equal(selects.length, 3);
    assert.deepEqual(selects.map(select => select.value), ['2', '', '']);
    assert.equal(selects[0].options.length, 4);
    assert.ok(selects[0].textContent.includes('V2 · 上线版'));
    rc.state.fields[0].version = 4;
    rc.state.fields[0].available_versions.push(4);
    rc.renderFieldList();
    const fixed = w.document.querySelector('#fields select');
    assert.equal(fixed.value, '2');
    assert.match(fixed.options[0].textContent, /最新版本.*V4/);
    close();
});

test('默认版本保存传数字或 null，失败时恢复选择且重新启用控件', async () => {
    const { w, rc, errors, close } = setup();
    const calls = [];
    w.API.setExtractionFieldDefaultVersion = async (...args) => calls.push(args);
    rc.renderFieldList();
    const select = w.document.querySelector('#fields select');
    await rc.setDefaultVersion('field', 'revenue', '', select);
    await rc.setDefaultVersion('field', 'revenue', '1', select);
    assert.deepEqual(calls, [['revenue', null], ['revenue', 1]]);
    w.API.setExtractionFieldDefaultVersion = async () => { throw new Error('版本不存在'); };
    select.value = '3';
    await rc.setDefaultVersion('field', 'revenue', '3', select);
    assert.equal(select.value, '1');
    assert.equal(select.disabled, false);
    assert.match(errors.at(-1), /版本不存在/);
    close();
});

test('历史在独立只读预览中展示完整配置和时间，最新及默认版本不可删除', async () => {
    const { w, rc, close } = setup();
    const draft = { field_id: 'draft', field_name: '未保存草稿' };
    rc.state.editingField = draft;
    const launch = w.document.getElementById('history-launch'); launch.focus();
    await rc.openVersionHistory('field', 'revenue');
    const preview = w.document.getElementById('config-history-preview');
    assert.equal(rc.state.editingField, draft);
    assert.equal(preview.querySelector('input,textarea,select'), null);
    assert.match(preview.textContent, /2026-11-25T10:00:00/);
    assert.match(preview.textContent, /2026-11-25T11:00:00/);
    assert.equal(JSON.parse(preview.querySelector('pre').textContent).source_config.max_length, 300);
    assert.equal(preview.querySelector('.btn-danger').disabled, true);
    rc.renderVersionHistory(2);
    assert.equal(preview.querySelector('.btn-danger').disabled, true);
    rc.renderVersionHistory(1);
    assert.equal(preview.querySelector('.btn-danger').disabled, false);
    assert.match(preview.textContent, /初稿/);
    w.document.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    assert.equal(w.document.getElementById('config-history-modal-overlay').classList.contains('active'), false);
    assert.equal(w.document.activeElement, launch);
    await rc.openVersionHistory('field', 'revenue');
    w.document.getElementById('config-history-modal-overlay').click();
    assert.equal(rc.state.versionHistory, null);
    close();
});

test('历史命名支持修改及清除，名称安全显示并同步默认版本选项', async () => {
    const { w, rc, close } = setup();
    const calls = [];
    w.API.renameExtractionFieldVersion = async (...args) => calls.push(args);
    await rc.openVersionHistory('field', 'revenue', 1);
    w.prompt = () => '<b>审定版</b>';
    await rc.renameHistoryVersion(1);
    const preview = w.document.getElementById('config-history-preview');
    assert.equal(preview.querySelector('b'), null);
    assert.match(preview.textContent, /<b>审定版<\/b>/);
    assert.match(w.document.querySelector('#fields select').textContent, /V1 · <b>审定版<\/b>/);
    w.prompt = () => '';
    await rc.renameHistoryVersion(1);
    assert.deepEqual(calls, [['revenue', 1, '<b>审定版</b>'], ['revenue', 1, '']]);
    assert.match(preview.textContent, /未命名/);
    close();
});

test('删除版本需要精确输入名称，明确不可恢复并保护最新和默认版本', async () => {
    const { w, rc, errors, close } = setup();
    const calls = [], prompts = [];
    w.API.deleteExtractionFieldVersion = async (...args) => calls.push(args);
    await rc.openVersionHistory('field', 'revenue', 1);
    w.prompt = message => { prompts.push(message); return '错误名称'; };
    await rc.deleteHistoryVersion(1);
    assert.equal(calls.length, 0);
    assert.match(errors.at(-1), /名称不匹配/);
    assert.match(prompts[0], /不可恢复/);
    assert.match(prompts[0], /已保存的任务快照不受影响/);
    w.prompt = () => '初稿';
    await rc.deleteHistoryVersion(1);
    assert.deepEqual(calls, [['revenue', 1]]);
    assert.equal(rc.state.fields[0].available_versions.includes(1), false);
    await rc.deleteHistoryVersion(2);
    await rc.deleteHistoryVersion(3);
    assert.equal(calls.length, 1);
    close();
});

test('未命名历史版本使用 Vn 确认；字段和规则表单提交版本名', async () => {
    const { w, rc, versions, close } = setup();
    versions[0].name = '';
    let message;
    w.prompt = value => { message = value; return 'V1'; };
    w.API.deleteExtractionFieldVersion = async () => {};
    await rc.openVersionHistory('field', 'revenue', 1);
    await rc.deleteHistoryVersion(1);
    assert.match(message, /版本名称「V1」/);
    const editor = w.document.getElementById('editor');
    editor.innerHTML = rc.buildFieldForm({ field_id: 'revenue', field_name: '收入', source_type: 'table' });
    w.document.getElementById('fm-field-version-name').value = '上线口径';
    assert.equal(rc.collectFieldFormData().version_name, '上线口径');
    editor.innerHTML = rc.buildRuleForm({ rule_id: 'valid', rule_name: '有效', rule_type: 'judge' });
    w.document.getElementById('fm-rule-version-name').value = '复核版本';
    assert.equal(rc.collectRuleFormData().version_name, '复核版本');
    assert.equal(w.document.getElementById('fm-rule-version-name').maxLength, 200);
    close();
});

test('版本管理 API 使用独立接口和规范请求体', async () => {
    const { w, close } = setup();
    w.eval(apiSource + '\nwindow.testApi = API;');
    const api = w.testApi, calls = [];
    api.request = async (url, options = {}) => { calls.push({ url, ...options }); return { data: { versions: [] } }; };
    await api.getExtractionFieldVersions('field/id');
    await api.setExtractionFieldDefaultVersion('field/id', null);
    await api.renameExtractionFieldVersion('field/id', 2, '上线版');
    await api.deleteExtractionFieldVersion('field/id', 1);
    await api.getAnalysisRuleVersions('rule/id');
    await api.setAnalysisRuleDefaultVersion('rule/id', 2);
    await api.renameAnalysisRuleVersion('rule/id', 2, '复核版');
    await api.deleteAnalysisRuleVersion('rule/id', 1);
    assert.deepEqual(calls.map(call => [call.url, call.method || 'GET']), [
        ['/extraction/fields/field%2Fid/versions', 'GET'], ['/extraction/fields/field%2Fid/default-version', 'PUT'],
        ['/extraction/fields/field%2Fid/versions/2/name', 'PATCH'], ['/extraction/fields/field%2Fid/versions/1', 'DELETE'],
        ['/analysis/rules/rule%2Fid/versions', 'GET'], ['/analysis/rules/rule%2Fid/default-version', 'PUT'],
        ['/analysis/rules/rule%2Fid/versions/2/name', 'PATCH'], ['/analysis/rules/rule%2Fid/versions/1', 'DELETE'],
    ]);
    assert.deepEqual(JSON.parse(calls[1].body), { version: null });
    assert.deepEqual(JSON.parse(calls[5].body), { version: 2 });
    assert.deepEqual(JSON.parse(calls[2].body), { name: '上线版' });
    close();
});

test('编辑历史字段沿用当前全局禁用状态，保存表单不会意外重新启用', async () => {
    const { w, rc, close } = setup();
    rc.state.editingLatestField = { ...rc.state.fields[0], enabled: 0 };
    w.API.getExtractionFieldVersion = async () => ({
        config: { field_id: 'revenue', field_name: '历史收入', version: 1, source_type: 'table', enabled: 1 },
    });
    rc.openFieldForm = async config => {
        rc.state.editingField = config;
        w.document.getElementById('editor').innerHTML = rc.buildFieldForm(config);
    };
    await rc.onVersionTargetChange('field', '1');
    assert.equal(rc.collectFieldFormData().enabled, 0);
    close();
});
