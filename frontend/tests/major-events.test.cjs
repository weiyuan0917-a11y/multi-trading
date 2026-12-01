const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const source = readFileSync(path.join(__dirname, '../app/auto-trading/etf-pairs/major-events.tsx'), 'utf8');
const code = ts.transpileModule(source, {compilerOptions: {target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX}}).outputText;
const components = {};
vm.runInNewContext(code, {exports: components, require});
const base = {score: 75, events: [], unavailable: [], sources: [], days: 7, scored_categories: 1, scanned: 1, assessed: true};
const render = changes => renderToStaticMarkup(React.createElement(components.MajorEventsCard, {data: {...base, ...changes}}));
const counts = (positive, negative, watch, vote) => ({positive, negative, watch, vote});
const channels = {company: counts(1,0,0,1), fed: counts(0,0,1,null), policy: counts(0,0,0,null), conflict: counts(0,0,0,null)};

test('event card distinguishes single-source-category, agreement, and conflict', () => {
  const single = render({channels, evidence_state:'single'});
  assert.match(single, /75 \/ 100 · 偏利好（仅单类信号）/);
  assert.match(single, /只有「公司与管理层」参与计分/);
  assert.match(single, /仅观察，不投票/);
  const aligned = render({channels: {...channels, fed: counts(1,0,0,1)}, evidence_state:'aligned', scored_categories:2});
  assert.match(aligned, /75 \/ 100 · 偏利好（多类同向）/);
  const mixed = render({channels: {...channels, company: counts(1,1,0,0)}, evidence_state:'mixed', score:50});
  assert.match(mixed, /正负票抵消（利多利空并存）/);
  assert.match(mixed, /0 票（类内分歧）/);
});

test('old cached reports and unscored samples remain usable', () => {
  assert.doesNotMatch(render({}), /查看四类事件如何投票|仅单类信号/);
  const empty = render({score:null, evidence_state:'none', scored_categories:0, scanned:0});
  assert.match(empty, /暂不评分/);
  assert.doesNotMatch(empty, /50 \/ 100/);
});
