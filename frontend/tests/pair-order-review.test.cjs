const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const moduleExports = {};
const src = fs.readFileSync(require.resolve('../app/auto-trading/etf-pairs/pair-order-review.tsx'), 'utf8');
vm.runInNewContext(ts.transpileModule(src, { compilerOptions: { module: ts.ModuleKind.CommonJS,
  jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 } }).outputText,
  { exports: moduleExports, require: name => name === '@/lib/local-agent-api' ? {} : require(name) });
const render = decisions => renderToStaticMarkup(React.createElement(moduleExports.PairOrderReview, { decisions }));
const intent = { key: 'order-77', symbol: 'SQQQ.US', pair_id: 'pair-1' };
test('show only blocked orders, once, including previous scan format', () => {
  const old = { reason: 'pair_order_unconfirmed', recovery: { issues: [intent] } };
  const current = { reason: old.reason, recovery: { open_intents: [intent] } };
  assert.match(render([old]), /order-77/);
  assert.equal(render([old, current]).match(/order-77/g).length, 1);
  assert.equal(render([{ ...old, reason: 'holding_leg' }]), '');
});
