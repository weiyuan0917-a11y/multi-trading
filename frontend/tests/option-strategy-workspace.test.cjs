const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const exportsObject = {};
vm.runInNewContext(ts.transpileModule(readFileSync(path.join(__dirname, '../lib/option-strategy-workspace.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText, { exports: exportsObject, URLSearchParams, Date });
const { readStrategyContext, readLabView, strategyWorkspaceHref, switchStrategyInstance, selectionForCompletedRun, strategyWorkflowSummary, runtimeStateLabel, workspaceOverviewActions, filterWorkspaceOverviewRows } = exportsObject;

test('all six workspaces retain the scoped run and candidate, including data and 1DTE without a run', () => {
  const context = { instance: '1dte', runId: 'run/a & b', candidateId: 'plan_2', experimentView: 'matrix' };
  for (const section of ['overview', 'plan', 'data', 'experiments', 'release', 'review']) {
    const href = strategyWorkspaceHref(section, context);
    const params = new URLSearchParams(href.split('?')[1]);
    assert.equal(params.get('instance'), '1dte');
    assert.equal(params.get('run_id'), context.runId);
    assert.equal(params.get('candidate_id'), context.candidateId);
    assert.equal(readStrategyContext(params).experimentView, 'matrix');
  }
  const dataHref = strategyWorkspaceHref('data', { instance: '0dte' });
  assert.equal(dataHref, '/strategy-plans?instance=0dte&section=data&experiment_view=validation');
  assert.equal(readStrategyContext(new URLSearchParams('instance=1dte')).instance, '1dte');
  assert.equal(readLabView(new URLSearchParams('view=approvals')), 'approvals');
});

test('switching instances clears incompatible run and candidate identities', () => {
  const before = { instance: '0dte', runId: 'r', candidateId: 'c', experimentView: 'replay' };
  const after = switchStrategyInstance(before, '1dte');
  assert.equal(after.instance, '1dte');
  assert.equal(after.runId, undefined);
  assert.equal(after.candidateId, undefined);
  assert.equal(readStrategyContext(new URLSearchParams('candidate_id=orphan')).candidateId, undefined);
  assert.equal(readLabView(new URLSearchParams('view=bad')), 'validation');
});

test('completed tasks select their new run even when candidate IDs repeat across runs', () => {
  const completedRun = { run_id: 'new-run', candidates: [{ candidate_id: 'plan_1' }, { candidate_id: 'plan_2' }] };
  const next = selectionForCompletedRun(completedRun, { runId: 'old-run', candidateId: 'plan_2' });
  assert.equal(next.runId, 'new-run');
  assert.equal(next.candidateId, 'plan_1');
  assert.equal(selectionForCompletedRun(completedRun, { runId: 'new-run', candidateId: 'plan_2' }).candidateId, 'plan_2');
  assert.equal(selectionForCompletedRun({ run_id: 'empty-run', candidates: [] }, { runId: 'old-run', candidateId: 'plan_2' }).candidateId, '');
});

const now = Date.parse('2026-10-12T06:00:00Z');
const plan = { configuration: { present: true, release: { release_id: 'new', config_hash: 'new-hash' }, modified_since_release: false }, approval: { validation: { passed: true } } };
const monitor = { ok: true, generated_at: new Date(now).toISOString(), state: 'running',
  identity: { release_id: 'new', config_hash: 'new-hash' },
  deployment: { version_loaded: false, actual_release_id: 'old', actual_config_hash: 'old-hash' },
  health: { process_alive: true, heartbeat: { fresh: true } }, risk: { reasons: [] } };

test('the expected identity cannot confirm loading while an old Worker keeps running', () => {
  const result = strategyWorkflowSummary(plan, monitor, { now });
  assert.equal(result.deployment, '已发布，加载待确认');
  assert.equal(result.execution, '旧版本运行中');
  assert.equal(result.nextSection, 'release');
  const loaded = strategyWorkflowSummary(plan, { ...monitor, deployment: { version_loaded: true, actual_release_id: 'new', actual_config_hash: 'new-hash' } }, { now });
  assert.equal(loaded.deployment, 'Worker 已加载发布版本');
  assert.equal(loaded.nextSection, 'review');
});

test('stale or failed monitor reads never confirm current loading or running', () => {
  for (const options of [{ now: now + 91000 }, { now, unavailable: true }]) {
    const result = strategyWorkflowSummary(plan, monitor, options);
    assert.equal(result.monitorFresh, false);
    assert.equal(result.execution, '运行待确认');
    assert.notEqual(result.deployment, 'Worker 已加载发布版本');
  }
});

test('missing actual version or an expired heartbeat cannot report a healthy current version', () => {
  assert.equal(strategyWorkflowSummary(plan, { ...monitor, deployment: {} }, { now }).execution, '运行版本待确认');
  assert.equal(strategyWorkflowSummary(plan, { ...monitor, health: { process_alive: true, heartbeat: { fresh: false } } }, { now }).execution, '心跳已过期');
});

test('a requested rollback remains pending even when the legacy state says rolled_back', () => {
  const rollback = { ...monitor, state: 'rolled_back', risk: { reasons: [], all_reasons: ['rollback_pending_worker_confirmation'] } };
  assert.equal(runtimeStateLabel(rollback), '回滚待 Worker 确认');
  assert.equal(strategyWorkflowSummary(plan, rollback, { now }).deployment, '回滚待确认');
});

test('published validation cannot be borrowed by an unverified selected candidate', () => {
  const result = strategyWorkflowSummary(plan, monitor, { now, candidateSelected: true, candidate: { validation: { passed: false }, pending: true } });
  assert.equal(result.validation, '待验证');
  assert.equal(result.nextSection, 'experiments');
  const unknown = strategyWorkflowSummary(plan, monitor, { now, candidateSelected: true });
  assert.equal(unknown.validation, '尚无验证记录');
});

test('workspace overview turns attention reasons into instance-scoped actions', () => {
  const todos = workspaceOverviewActions([
    {
      instance: '0dte',
      deployment_status: 'running_previous_or_mismatch',
      validation_status: 'failed',
      evidence_policy_status: 'failed',
      unresolved_count: 2,
      attention_reasons: ['unresolved:2', 'validation_failed', 'evidence_policy_failed', 'running_previous_or_mismatch'],
    },
    { instance: '1dte', deployment_status: 'unavailable', unresolved_count: 1, attention_reasons: ['workspace_snapshot_unavailable'] },
  ]);
  assert.deepEqual([...todos.map(item => item.section)], ['overview', 'experiments', 'release', 'release', 'overview']);
  assert.deepEqual([...todos.map(item => item.instance)], ['0dte', '0dte', '0dte', '0dte', '1dte']);
  assert.equal(todos[0].label, '处理 2 个未解决记录');
  assert.deepEqual([...todos[0].reasons], ['unresolved']);
  assert.equal(todos[1].label, '重新核对验证');
  assert.equal(todos[2].label, '核对证据门禁');
  assert.equal(todos[3].label, '核对受控加载');
  assert.equal(todos[4].label, '检查读取失败原因');
  assert.deepEqual({ ...todos[1].query }, { instance: '0dte', view: 'validation' });
  assert.deepEqual({ ...todos[2].query }, { instance: '0dte', view: 'approvals' });
  assert.deepEqual([...workspaceOverviewActions([{ instance: '0dte', attention_reasons: [] }])], []);
});

test('workspace overview filters keep operational views scoped to the read model', () => {
  const rows = [
    { instance: '0dte', release_id: 'release-1', deployment_status: 'running_current', attention_reasons: [] },
    { instance: '1dte', release_id: null, deployment_status: 'unpublished', attention_reasons: ['unresolved:1'] },
  ];
  assert.equal(filterWorkspaceOverviewRows(rows, 'all').length, 2);
  assert.equal(filterWorkspaceOverviewRows(rows, 'attention')[0].instance, '1dte');
  assert.equal(filterWorkspaceOverviewRows(rows, 'running')[0].instance, '0dte');
  assert.equal(filterWorkspaceOverviewRows(rows, 'unpublished')[0].instance, '1dte');
});
