const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

function compile(relativePath, imports = {}) {
  const module = { exports: {} };
  vm.runInNewContext(ts.transpileModule(readFileSync(path.join(__dirname, relativePath), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText, {
    module, exports: module.exports, Date, URLSearchParams,
    require: name => name in imports ? imports[name] : require(name),
  });
  return module.exports;
}

const workspace = compile('../lib/option-strategy-workspace.ts');
const badge = compile('../components/ui/status-badge.tsx');

function render(snapshot) {
  const { StrategyRuntimeMonitor } = compile('../components/strategy-runtime-monitor.tsx', {
    '@/components/ui/status-badge': badge,
    '@/lib/local-agent-api': {},
    '@/lib/option-strategy-workspace': workspace,
    '@/lib/use-option-strategy-snapshot': {
      useOptionStrategySnapshot: () => ({ runtime: {}, overview: {}, unavailable: false, ...snapshot }),
    },
  });
  return renderToStaticMarkup(React.createElement(StrategyRuntimeMonitor, { instance: '0dte' }));
}

function monitor() {
  return {
    ok: true, instance: '0dte', generated_at: new Date().toISOString(), state: 'paused',
    health: { heartbeat: { fresh: false }, process_alive: false },
    risk: { open_entries_allowed: false, exit_management_allowed: true, reasons: ['worker_heartbeat_timeout'],
      override: { paper_test: { enabled: true, paper_account_declared: true } } },
  };
}

test('unavailable monitor keeps the paper card discoverable and offers a read-only retry', () => {
  const html = render({ runtime: { error: new Error('unavailable') }, runtimeUnavailable: true });
  assert.match(html, /模拟账号测试开仓/);
  assert.match(html, /开关状态待确认/);
  assert.match(html, /刷新运行监控/);
  assert.doesNotMatch(html, /标记当前账号为模拟账号|关闭模拟测试开仓|暂停开仓/);
});

test('failed monitor refresh never enables controls from a recent cached result', () => {
  const html = render({ monitor: monitor(), runtime: { error: new Error('conflict') }, runtimeUnavailable: true });
  assert.match(html, /开关状态待确认/);
  assert.doesNotMatch(html, /关闭模拟测试开仓|解除手动暂停/);
});

test('recovered monitor shows actual paper mode and risk status even when Worker is stopped', () => {
  const html = render({ monitor: monitor(), runtimeUnavailable: false });
  assert.match(html, /模拟账号测试开仓/);
  assert.match(html, /已启用/);
  assert.match(html, /关闭模拟测试开仓/);
  assert.match(html, /进程已停止/);
  assert.match(html, /已阻止新开仓/);
  assert.match(html, /Worker 心跳超时/);
  assert.doesNotMatch(html, /开关状态待确认/);
});
