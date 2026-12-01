# 期权策略中心全量验收矩阵

状态：第一轮后端验收已执行，结果为通过。矩阵对应策略计划、实验验证、发布运行和复盘之间的 canonical 关系，不改变交易算法或真实订单权限。

验收时间：2026-10-14

## 结果矩阵

| 编号 | 验收场景 | 通过标准 | 覆盖测试 | 状态 |
| --- | --- | --- | --- | --- |
| A01 | 草稿提交幂等 | 相同幂等键只产生一个 `StrategyVersion` 和一个候选运行 | `test_strategy_version_and_evidence_are_idempotent_and_immutable`、`test_submit_is_idempotent_and_separate_from_corrupt_legacy_history` | 通过 |
| A02 | 并发草稿冲突 | 旧 revision 保存失败，不覆盖新草稿 | `test_draft_revision_conflicts_are_detected_under_concurrent_save` | 通过 |
| A03 | 版本不可变与 Evidence 追加 | 重复写入返回同一 ID；配置或结果变化不能覆盖旧记录 | `test_strategy_version_and_evidence_are_idempotent_and_immutable` | 通过 |
| A04 | 调参后旧候选失效 | 基线或参数漂移后，旧候选不能提交、批准或强制发布 | `test_changed_base_blocks_preview_submit_and_force_approval`、`test_failed_validation_and_mutated_candidate_cannot_be_forced` | 通过 |
| A05 | 矩阵晋升关系 | 矩阵排名产生独立版本，并追加独立 Evidence | `test_matrix_rank_is_promoted_to_version_and_evidence` | 通过 |
| A06 | 同名候选隔离 | 同名候选必须由 `owner + instance + run_id` 唯一定位，不跨 run 串联 | `test_candidate_identity_is_scoped_to_run_and_owner` | 通过 |
| A07 | owner、实例和账户隔离 | 其它 owner、实例或账户的配置、运行和持仓不能进入当前策略关系 | `test_instances_and_owners_do_not_share_drafts`、`test_unowned_or_other_owner_legacy_records_are_not_visible`、`test_other_account_positions_and_runtime_are_not_misattributed` | 通过 |
| A08 | 发布成功但 Worker 未加载 | 只有 canonical Release、实际激活和配置指纹一致时才显示运行中；否则显示待确认 | `test_snapshot_is_stable_read_only_and_relates_candidate_to_evidence`、`test_control_status_requires_loaded_release_and_reports_owned_position` | 通过 |
| A09 | 受控切换和回滚未确认 | 请求、实际加载、回滚状态分别展示；请求本身不能冒充完成 | `test_controlled_switch_writes_request_for_owned_positions`、`test_approval_diff_history_and_rollback`、`test_worker_requires_control_request_before_release_reload` | 通过 |
| A10 | 旧仓位版本归属 | 入场版本、入场激活和管理版本可分别记录；缺少明确身份时进入 `unlinked` | `test_release_deployment_activation_and_feedback_share_version`、`test_feedback_normalization_keeps_management_and_legacy_aliases`、`test_daily_research_only_links_explicit_release_feedback` | 通过 |
| A11 | Evidence gate | live 发布拒绝不可执行证据；策略族覆盖规则生效；历史 Release 的冻结结果不被改写 | `test_evidence_policy_requires_executable_evidence_for_live_release`、`test_evidence_policy_audit_is_read_only_and_exposes_historical_release_status`、`test_evidence_policy_config_resolves_overrides_and_keeps_release_policy_immutable` | 通过 |
| A12 | 历史迁移和 unresolved | dry-run 不写旧源；commit 幂等；无法唯一归属的记录进入 unresolved | `test_migration_dry_run_then_commit_is_idempotent_and_preserves_legacy_sources`、`test_unreadable_legacy_record_is_reported_without_fallback_or_repair` | 通过 |
| A13 | 发布跨文件恢复 | 控制文件存在但 canonical request 缺失时可按原 request 幂等补写 | `test_deployment_recovery_rebuilds_missing_canonical_request_from_control_file` | 通过 |
| A14 | 配置投影不完整 | 审批发布缺少兼容文件时标记 `recovery_required`，不猜测配置、不自动补写未知历史 | `test_approval_recovery_marks_missing_compatibility_file_without_guessing`、`test_recovery_inspection_is_read_only` | 通过 |
| A15 | 跨实例总览 | 0DTE/1DTE 都返回；单实例失败保留 attention，不影响其它实例 | `test_workspace_overview_aggregates_instances_and_surfaces_attention`、`test_workspace_snapshot_route_is_owner_scoped_and_read_only` | 通过 |

## 执行命令

后端相关验收使用以下测试集合：

```text
python -m pytest -q --basetemp=.test-tmp-productization \
  tests/test_strategy_version_service.py \
  tests/test_strategy_workspace_migration_service.py \
  tests/test_strategy_workspace_service.py \
  tests/test_strategy_operation_recovery_service.py \
  tests/test_strategy_release_control_service.py \
  tests/test_strategy_plan_service.py \
  tests/test_strategy_plan_config_service.py \
  tests/test_agent_strategy_lab_service.py \
  tests/test_agent_strategy_lab_mcp.py \
  tests/test_option_strategy_broker_preflight.py
```

前端验收包括 `npm run lint` 和三个现有 Node 测试文件。产品化第三项已完成隔离测试数据下的浏览器交互验收，详情见 [浏览器验收记录](./option-strategy-center-browser-acceptance.md)。该验收不覆盖实际账户、券商连接或订单执行。

## 结论

第一轮后端验收未发现需要修改策略版本关系、Evidence gate、发布恢复或 owner/账户隔离的缺陷。产品化第二项筛选与待办已实现；第三项页面验收发现并修复了草稿跳转保护、筛选空状态及未知健康项图标问题。隔离数据核对补齐了保存配置的账本版本映射、独立 Evidence 读取、Windows 草稿锁初始化保护和券商环境只读预检；1DTE 历史配置已完成幂等迁移，0DTE 当前版本的真实期权回放 Evidence 已追加但未通过，1DTE 到期日感知回放已接入但共同历史只有 9 天，仍不足以通过滚动门禁。券商预检确认凭据和期权能力已配置，但 Longbridge 环境身份未证实。下一步补齐最近标的分钟历史与真实双边报价，再核实模拟券商环境，之后才能进入发布与运行验收。
