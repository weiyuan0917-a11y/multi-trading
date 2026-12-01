# 策略计划第二步：统一配置

入口为 `/strategy-plans` 的「统一配置」。QQQ 0DTE 和 1DTE 分别保存草稿；`?instance=1dte` 可以直接打开对应实例。

## 使用流程

1. 点击「编辑配置草稿」，读取当前用户已有的配置及草稿。
2. 选择现有策略模板，编辑交易时段、请求合约数、开仓次数、止盈止损、信号保护和期权流参数。
3. 点击「查看参数差异」。表单中的百分比用百分数填写，例如 35；预览展示引擎保存值 0.35。
4. 核对后保存草稿，再提交研究候选。重复提交同一草稿返回同一个候选。
5. 点击「前往实验室验证此候选」，进入准确的运行记录，执行候选验证。验证通过后沿用现有发布预览和人工批准流程。
6. 批准仍产生 `published_pending_worker_restart` 状态，Worker 按原流程加载。自动重启、热加载和新的发布协议留在第三步。

多策略模式保留已有策略组合及顺序，可以切换共享参数或单个策略的独立参数。未填写独立值的字段继承共享配置；已存在的独立值继续优先。模板切换不会清空旧策略参数。表单只覆盖常用字段，其他参数继续由原页面管理并原样保留。

本步不迁移原文件，不改变采集器、期权流计算或交易执行算法。编辑、预览、保存与提交候选均不启动 Worker、不发订单。批准复用现有授权要求。

## 实现与存储

- `api/services/strategy_plan_config_service.py`：模板字段目录、类型及范围校验、百分比换算、兼容适配、草稿和候选一致性检查。
- `frontend/components/strategy-plan-editor.tsx`：表单、差异、草稿版本、冲突提示和实验室入口。
- `api/services/agent_strategy_lab_service.py`：加载配置候选、继承验证来源、批准前检查，保留原有普通研究候选流程。
- `api/services/strategy_plan_service.py`：只读总览也读取新增的配置候选。

草稿位于 `data/owners/<owner>/strategy_plans/<instance>/draft.json`。来源候选及其重新验证结果单独保存在 `data/owners/<owner>/agent_strategy_lab/plan_runs/<run_id>.json`，不会因提交草稿而重写旧研究、审批历史。

草稿及来源候选使用文件锁与临时文件原子替换。草稿带有递增版本和原配置摘要；账户、执行设置或策略参数在编辑期间改变时，预览、提交及批准会拒绝旧版本。挂载影子观察的元数据不计入原配置摘要，以便继续使用观察流程。

适配器从完整原配置复制，只修改白名单内的显式字段。多策略独立参数发布时保留完整的嵌套配置，避免原审批中的浅层合并丢失其他策略参数。UTF-8 BOM 配置同样可以保留账户、执行设置及未知旧字段。

统一配置候选必须与最新草稿、原配置、已验证参数一致；强制批准不能绕过这些检查。候选的参数修改统一返回表单并重新提交，因此其原位 JSON 编辑、一键自动调参不适用。普通实验室候选的这些功能继续使用原流程。

## API

以下接口按本机配置确定 owner；实例只接受 `0dte`、`1dte`。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /agent-strategy-lab/plan-config?instance=0dte` | 原配置的可展示参数、表单目录及草稿 |
| `POST /agent-strategy-lab/plan-config/preview?instance=0dte` | 检查并预览映射结果，不写文件 |
| `PUT /agent-strategy-lab/plan-config/draft?instance=0dte` | 按原配置摘要、草稿版本保存 |
| `POST /agent-strategy-lab/plan-config/submit?instance=0dte` | 将指定草稿版本提交为待验证候选 |

预览、保存请求包含 `base_revision`、`template_id`、`changes`；保存另外包含 `revision`，首次为 0。提交只接收 `revision`。`changes` 的值为表单单位，独立策略字段路径示例为 `multi_strategy_strategy_configs.gamma_pro.gamma_pro_take_profit_return`。类型或范围错误返回 400，原配置/草稿冲突或不可读返回 409，实例参数错误返回 422。

配置草稿不接受账户、券商、凭据、实时上下文、数据库路径或任意嵌套字段。没有有效的用户配置时，会要求先在原策略页配置，不从共享文件自动迁移。

## 限制与验证

0DTE 候选使用同日到期的真实期权滚动验证；1DTE 使用按美国交易日映射下一交易日到期合约的真实期权滚动验证。真实历史覆盖和验证门槛仍由原验证器决定；共同历史不足时明确返回失败，不用理论价格代理替代。

批准沿用现有配置及审批历史写入机制，并非跨文件事务，也未增加 Worker 自动版本切换。若原配置或审批历史不能解析，会在发布前阻止操作，保留源文件供修复，不覆盖损坏历史。

后端验收涵盖：常用模板、数值类型、比例和时段、期权流开关依赖、未知字段保留、多策略嵌套参数保留、并发版本冲突、提交幂等、用户/实例隔离、原配置漂移、失败验证及强制绕过拦截、BOM 配置、损坏历史保护，以及旧总览/实验室/工作流/MCP 回归。

```powershell
.venv/Scripts/python.exe -m pytest tests/test_strategy_plan_config_service.py tests/test_strategy_plan_service.py tests/test_agent_strategy_lab_service.py tests/test_workflow_router.py tests/test_agent_strategy_lab_mcp.py -q
cd frontend
./node_modules/.bin/tsc.cmd --noEmit --incremental false
```

2026-10-04：上述后端验收与回归共 141 项通过，TypeScript 检查通过。隔离浏览器完成百分比显示、预览→保存→提交、准确候选链接、强制批准入口隐藏、实例隔离、冲突后保留输入、重建草稿、多策略范围和手机布局检查，无页面脚本异常。测试请求全部使用模拟接口，不连接真实交易接口。对现有 0DTE、1DTE 配置进行了只读无修改映射检查，两者差异均为 0。隔离预览服务已关闭，测试引入的编译配置路径已恢复。

代码在 API 下次正常启动、前端下次构建或开发服务刷新时加载。本次没有重启现有运行服务或重建安装包。
