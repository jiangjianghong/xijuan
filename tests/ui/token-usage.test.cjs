const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

test('token usage labels historical, actual, and estimated values distinctly', () => {
  const dom = new JSDOM('', { runScripts: 'outside-only' });
  const source = fs.readFileSync(path.join(__dirname, '../../ui/js/utils.js'), 'utf8');
  dom.window.eval(`${source}\nwindow.utilsTest = Utils;`);

  assert.equal(dom.window.utilsTest.tokenUsageText(null), '用量未采集');
  assert.equal(dom.window.utilsTest.tokenUsageText({ actual_calls: 0, estimated_calls: 0 }), '无模型请求');
  assert.equal(dom.window.utilsTest.tokenUsageText({
    actual: { total_tokens: 15 }, estimated: { total_tokens: 9 },
    actual_calls: 1, estimated_calls: 1,
    actual_total_known_calls: 1, estimated_total_known_calls: 1,
  }), '实际 15 tokens · 估算 9 tokens');

  dom.window.close();
});

test('statistics distinguishes no model calls from missing and unreported usage', () => {
  const dom = new JSDOM('<div id="stats-kpi"></div>', { runScripts: 'outside-only' });
  const source = fs.readFileSync(path.join(__dirname, '../../ui/js/statistics.js'), 'utf8');
  dom.window.Utils = { formatFileSize: () => '0 B' };
  dom.window.eval(`${source}\nwindow.statisticsTest = Statistics;`);
  const stats = dom.window.statisticsTest;
  const overview = { total_files: 0, type_count: 0, project_count: 0, completed: 0, success_rate: 0, total_size: 0 };

  stats.renderKpi(overview, { tracked_invocations: 0, actual_calls: 0, estimated_calls: 0 });
  assert.equal(dom.window.document.querySelector('.stats-kpi-card:last-child .stats-kpi-value').textContent, '未采集');

  stats.renderKpi(overview, { tracked_invocations: 1, actual_calls: 0, estimated_calls: 0 });
  assert.equal(dom.window.document.querySelector('.stats-kpi-card:last-child .stats-kpi-value').textContent, '无模型请求');

  stats.renderKpi(overview, { tracked_invocations: 1, actual_calls: 1, estimated_calls: 0, actual_total_tokens: null });
  assert.equal(dom.window.document.querySelector('.stats-kpi-card:last-child .stats-kpi-value').textContent, '服务端未返回');

  dom.window.close();
});
