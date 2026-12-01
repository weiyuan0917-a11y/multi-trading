# 期权策略中心第一阶段

原“策略计划”和“期权 Agent Strategy Lab”在主导航中统一为“期权策略中心”。现有路径与后端服务继续使用。

| 工作区 | 入口 | 内容 |
| --- | --- | --- |
| 总览 | `/strategy-plans?instance=0dte&section=overview` | 保存配置、发布关联证据、Worker 快照、数据采集、最近候选 |
| 计划与参数 | `/strategy-plans?instance=0dte&section=plan` | 配置草稿、差异、提交候选、保存参数搜索 |
| 实验与验证 | `/agent-strategy-lab?instance=0dte&view=validation` | 验证结果、矩阵、真实回放、诊断四个子视图 |
| 发布与运行 | `/agent-strategy-lab?instance=0dte&view=approvals` | 当前候选发布差异与人工批准、审批记录、受控加载、监控与风险操作 |
| 复盘与迭代 | `/agent-strategy-lab?instance=0dte&view=journal` | 沿用现有复盘日志、观察与反馈 |

统一页头显示实例、账户、研究记录、候选、发布版本，并分别展示验证/发布加载/实际运行状态。研究候选的验证不会冒用发布版本结果；缺少真实加载证据不会显示已加载；心跳过期或读取失败显示待确认；请求回滚不会显示已完成。运行模式 dry_run=false 只表示提交订单模式，不据此推断账户实盘环境。

跨工作区链接保留 run_id/candidate_id/experiment_view；实验室原有 `instance=1dte` 链接无需 run_id 也能选择正确实例。切换实例清除旧候选上下文；实验工作区遇到不存在或不匹配的深链接时报错，不静默落到另一个候选。后台任务完成后选中新研究记录，同一研究重新验证时保留当前候选；发布差异仅对查看差异时的研究记录和候选有效。草稿未保存时禁用页内工作区与实例切换；原有刷新/离开页面提醒继续保留。

自动验证：`npm run lint`；`node --test tests/*.test.cjs`。覆盖导航上下文、版本匹配、读取失败、心跳过期、请求回滚、候选验证隔离与新任务选择。

浏览器验收记录见 [隔离数据页面验收](./option-strategy-center-browser-acceptance.md)。该阶段没有新增后台迁移、修改有效交易配置或启动 Worker。

第二阶段的数据关系与迁移契约见 [数据模型](./option-strategy-center-data-model.md)。
