# QQQ 0DTE 采集器升级与 Windows 调度

这份说明对应第一期采集器升级。目标是把“采到了报价”与“报价可以用于回放或执行质量判断”分开，并让采集窗口跟随美东时区自动处理夏令时。

## 已落地的采集字段

期权快照表 `option_quote_snapshots` 新增了以下字段。旧 SQLite 文件在下一次打开时会自动补列，不需要删除或重建历史数据。

| 字段 | 作用 |
| --- | --- |
| `provider_quote_ts_utc` | 券商/行情供应商给出的报价时间 |
| `provider_timestamp_timezone` | 解释无时区 provider 报价时间所使用的来源时区；Longbridge 来源配置可使用 `Asia/Shanghai` |
| `collector_received_ts_utc` | 本地采集器收到并准备入库的时间 |
| `quote_age_seconds` | 采集时刻与供应商报价时刻的差值 |
| `quote_observed_at_utc` / `quote_observation_source` | 可执行 bid/ask 的观察时间与来源；可能是 provider 时间，也可能是一次完整 depth 回包的接收时间 |
| `depth_refresh_reason` / `depth_refresh_outcome` | depth 回包为何被请求，以及 `two_sided_refreshed` 或 `partial_refresh`；部分回包不构成新鲜度证据 |
| `trade_status` | 合约交易状态，例如 Normal、停牌或不可交易 |
| `turnover` | 合约成交额（若供应商提供） |
| `contract_size` | 合约乘数/合约单位，研究层仍会核对标准乘数 |
| `greek_source` | `provider`、`model`、`mixed` 或 `partial` |
| `stale_reason` | `no_quote_or_last`、`provider_quote_age_exceeded` 等原因 |
| `provider_timestamp_status` / `provider_timestamp_missing` | 明确 provider 时间是已验证、缺失、未知还是解析失败 |
| `provider_clock_offset_seconds` | provider 时间相对本地接收时间的偏移，用于识别时钟漂移 |
| `quote_age_source` / `quote_quality_status` | 标记年龄证据来自 provider、完整 depth 收包还是未知，并区分 `executable`、`stale_or_unverified`、`future_timestamp` |
| `request_priority` / `request_kind` / `request_batch_size` | 记录该报价由优先深度、普通深度、链、标的或 fallback 请求产生，以及批大小 |

采集器现在会把 provider 报价超过 120 秒的快照标为 `stale`。质量检查同时报告采集器心跳年龄和 provider 报价年龄，不能只看轮询时间。

优先补采现在针对近 ATM 的“问题合约”：报价过期、时间在未来或无法验证、缺 bid/ask、缺 size、交叉盘口都会进入有限队列。默认覆盖 ATM 上下各 2 个 strike、每轮最多 10 个 symbol，仍使用原有 depth 预算，不做全链重复请求。

只有**同一次** Longbridge depth 回包同时提供有效 bid、ask、bid size、ask size 时，采集器才会写入 `quote_observed_at_utc` 和收包来源。优先队列使用 `priority_depth_request_receipt`，普通 fallback 使用 `direct_depth_request_receipt`；二者都保留原始 `provider_quote_ts_utc` 与其年龄用于诊断。单边、缺 size、空回包或混合来源会记录 `partial_refresh`，继续被质量闸门拦截。这样不会把本地收包时间伪装成 provider 时间，也不会因旧 provider 时间否定一份完整、同源的实时 depth 盘口。

供应商时间比本机快不超过 2 秒时，会单独计为可观测的轻微时钟偏差；超过 2 秒仍标记 `provider_quote_time_in_future` 并阻断。运行页会按 0DTE / 1DTE 分别展示 provider 年龄、可执行年龄、双边+size 覆盖、完整 depth 观察和时钟偏差分位数。

## 采集参数建议

建议从保守的采集基线开始：

- 采集窗口：美东 `09:25–16:15`，交易日和节假日仍由 worker 的交易日历判断。
- 全量轮询：60 秒。
- 期权链刷新：300 秒。
- 选定合约盘口补采：每轮最多 80 个 symbol。
- 每个 owner 在现有每周期 56 个 depth 预算内，先为每个到期日保留最多 24 个优先池名额；优先池包括 Worker 最近实际候选、持仓合约和近 ATM 合约。优先池完成后，剩余名额才用于全链 fallback。
- 标的：`QQQ.US`；到期日：0DTE 和 1DTE；Call、Put 都采。
- 轮询间隔暂不直接降到 15 秒。历史上出现过供应商连接数限制，先保证全链稳定，再对最终选中的 ATM 路径增加 15–30 秒高频采集。
- 所有进程共享 `data/option_quotes/shared_request_budget.sqlite3` 中的 broker 行情预算；默认最小间隔 150ms。优先深度仍受每轮和每个采集周期的 symbol 预算约束，不会因为增加优先级而无限放大请求量。

配置位置：`data/owners/<owner-id>/qqq_0dte_quote_collector/collector_config.json`。不要把账号、token 或密钥写入配置文件或计划任务参数。

`provider_quote_timezone` 只作用于期权报价对象的无时区 `timestamp`；它与策略页的“K 线无时区时间按此时区解释”是两套设置。后者只解释无时区 K 线墙钟时间，不能修正期权报价时间。Longbridge 采集器可显式使用 `Asia/Shanghai`，带时区或 epoch 的 provider 时间仍按原值转换；来源时区未知时会阻断该报价，不会猜测机器时区。

## 还必须补齐的数据

### 标的 1 分钟线

期权采集器会在已有 QuoteContext 上尽力订阅 QQQ 标的分钟线；每日复盘依赖独立的首次观察保存链路：

`api/services/qqq_daily_research_capture.py` 会保存 OHLCV、`first_received_at`、来源、交易日和 UTC 声明到 `data/qqq_0dte/underlying_research/YYYY-MM-DD.json`。期权 worker 启动采集循环时只在现有行情连接上注册一次 `QQQ.US`/`1m` candlestick push，并把已完成的分钟批量写入该文件；不会新增 QuoteContext，也不会每分钟重新拉取整段历史。供应商不支持 candlestick push、订阅失败、连接回调中断或数据不完整时，期权采集仍继续运行，API 读取路径和收盘后的 refresh 负责兜底。因此 push 是 best-effort：worker 已运行会降低缺失概率，但不等于标的分钟线已经完整。

每个正常交易日的最低验收是 390 根连续 1 分钟线；半日市使用交易日历给出的实际分钟数。内部缺口、未知时区、收盘后才收到的分钟线都必须保留为缺失或延迟证据，不能回填成盘中已知数据。

runtime 状态的 `underlying_minute_capture` 节点包含 `registered`、`added_bars`、`last_event_at`、`last_error` 和 `daily_health`。健康摘要至少包含：

- `session_expected_bars`：该交易日完整交易时段应有的分钟数（正常日 390，半日市按交易日历）。
- `expected_bars`/`observed_bars`/`missing_bars`：截至 `as_of` 已到期的分钟数、实际保存数和缺口数；尚未结束的当前分钟不会提前算作缺失。
- `max_gap_minutes`：已到期区间内最长连续缺口。
- `late_bars`/`max_lateness_seconds`：首次收到时间超过分钟收盘时间 `late_after_seconds`（默认 120 秒）的分钟数和最大延迟；`unknown_receipt_bars` 表示缺少可验证接收时间。

`daily_health.status` 为 `no_session`、`pending`、`missing`、`partial`、`complete` 或 `complete_with_late_or_unknown_receipts` 时，应结合上述字段判断是否满足影子交易质量闸门；`capture_read_error` 或 push 的 `last_error` 必须进入日报降级原因。active、idle 和异常 runtime 都保留这份摘要，便于区分“worker 报错”和“本地分钟数据本身缺失”。

### 期权与执行证据

- 选中的 Call/Put 路径：双边价、bid/ask size、来源、报价年龄和最大时间缺口。
- 请求级信息：每轮保存 `collection_cycle_id`，每次请求保存 `request_id`、尝试次数、耗时、重试、超时、限流等待和结果；链快照保存 `chain_snapshot_id`、版本、行数、哈希和来源请求。可通过 `/strategy/qqq-0dte/quote-collector/telemetry` 按 owner 和美东交易日查询。
- `collector_request_events` 还会区分本地节流等待、跨进程共享预算等待、队列等待、供应商限流、provider 状态码、响应行数和请求批大小。`request_provider_rate_limited` 只统计有证据的供应商限流；本地等待不会再被误报成券商 429。
- 成交级信息：影子交易和实盘验证保留 `fill_id`、`execution_id`、`filled_at`、数量、均价、费用和费用币种，并区分券商原生字段与观察时间的回退字段。缺费用时，净收益必须保持为空；订单提交价不能作为已确认成交价。

## 质量闸门

进入影子交易前，至少满足：

1. 标的分钟线覆盖完整，内部缺口为零，且最后一根已完成分钟不超过 120 秒未收到。
2. 选中合约的入场和退出路径有真实双边价、正的 size、来源可追溯，provider 报价年龄不超过 90–120 秒。
3. 选中合约路径的最大有效报价缺口不超过 120 秒。
4. 采集器 PID、runtime heartbeat 和 SQLite 最新分钟三者一致；只看到 `enabled=true` 或旧 runtime JSON 不能证明 worker 正在运行。
5. 任何请求失败、连接限制、节流降级和缺失数据写入事件日志，并在日报中显示为降级原因。

### 第二阶段日报质量汇总

每日研究归档现在包含顶层 `collection_health`，并把降级原因合并进 `data_quality.reasons`。该节点分别报告 `collection_cycles`、`underlying_minutes`、`option_quotes` 和 `execution_fees`，不能用其中一项正常替代另一项缺失。

- `collection_cycles` 读取共享 SQLite 的 `collector_collection_cycles`，使用 `started_at_utc`/`finished_at_utc` 归入美东交易日，并汇总周期成功、失败、最大间隔以及请求、重试、超时和失败次数。共享库只接受 `owner_id` 精确匹配的记录；没有 owner 的旧记录标为 `unknown`，不归到任一账户。
- `option_quotes` 同时报告行级有效率、选中合约最低覆盖率、可执行报价覆盖率和 `freshness_status`。可执行报价要求正的双边价、非交叉报价、双边 size 至少 1 且未标记过期；它仍是数据质量指标，并不代表策略允许下单。只有 provider 报价时间、collector 接收时间和 stale 标记共同可验证时才是 `verified`；缺少时间证据会降级，不能用本地轮询时间代替 provider 报价新鲜度。
- `option_quotes` 的 `quality_layers` 分为 `transport`、`intraday_coverage`、`point_in_time` 和 `executable_quotes` 四层。页面应优先展示分层状态和对应证据；例如 transport 为 `ready` 但 point-in-time 为 `blocked`，表示请求成功却不能把结果用于历史时点回放。
- depth 调度摘要还会返回 `selected_priority_pool_symbols`、`selected_reserved_budget`、`selected_priority_attempted` 和 `selected_priority_complete`，用于确认“优先合约先得到完整 depth”是否真的发生。
- 提供 `as_of` 时，最新报价、分钟覆盖和未来时间统计都会加上 `ts_utc <= as_of`，不会把回放时点之后收到的报价带入过去的判断。
- `execution_fees` 区分 `complete`、`partial`、`missing` 和 `no_confirmed_fills`。存在确认成交但费用缺失或币种暂不支持时，日报保留毛收益，净收益保持为空，并写入 `execution_fee_data_missing` 或 `execution_fee_data_incomplete`。
- 状态接口和日报共用同一份 owner-scoped telemetry 摘要；旧的无 `owner_id` 周期只计入 `unknown`，不会归给当前账户。若要把历史旧周期纳入质量判断，应先重新采集或完成可审计的 owner 标记。

日报总状态为 `ready`、`partial` 或 `blocked`。`collection_cycle_telemetry_unknown`、`underlying_minute_capture_missing`、`option_quote_freshness_unknown` 等原因表示证据不存在或无法验证，不表示该项实际正常。

## 收盘归档与安全事件

自动归档分两步运行，均只读取本地证据：常规收盘后 20 分钟生成首版；收盘后 3 小时再执行一次最终刷新，并保存为新的不可变 revision。最终刷新会再次读取当天的 1 分钟输入，因此收盘后迟到的本地输入、持仓安全扫描和落盘事件可以进入日报，首版不会被覆盖。

若收盘强平扫描无法读取券商持仓，worker 只写一条 `post_close_force_close_scan` 安全生命周期事件，同一交易日和同一错误原因会去重。它不含 `opportunity_id`，不计入“策略没有产生信号”或机会收益统计；日报会在 `safety_events` 中保留它，并以 `post_close_position_safety_unverified` 降级质量状态。撤单、强平和真实下单路径不因这个记录逻辑改变。

## Windows 计划任务

实现采用“每 5 分钟唤醒一个短 watchdog，由 watchdog 按 `America/New_York` 决定 worker 是否运行”。这样机器使用中国时区时不需要手工换算 21:25/22:25，夏令时也不会漂移。watchdog 只负责启动、优雅停止和单实例检查；worker 仍会再次检查交易日历。

先做预览，不会注册任务，也不会启动采集器：

```powershell
.\scripts\register_qqq_0dte_quote_collector_task.ps1 -OwnerId $ownerId -WhatIf
.\scripts\qqq_0dte_quote_collector_watchdog.ps1 -Mode enforce -OwnerId $ownerId -NowUtc 2026-09-18T13:30:00Z -DryRun
.\scripts\qqq_0dte_quote_collector_watchdog.ps1 -Mode enforce -OwnerId $ownerId -NowUtc 2026-09-18T20:30:00Z -DryRun
```

确认本机券商行情连接、Python 环境和标的 1 分钟线采集正常后，再由部署者显式注册任务。owner ID 必须由本机配置提供：

```powershell
.\scripts\register_qqq_0dte_quote_collector_task.ps1 -OwnerId $ownerId
```

任务名是 `MultiTrading QQQ 0DTE Quote Collector`，默认每 5 分钟运行一次，首次触发对齐到下一个 5 分钟刻度。任务通过 `wscript.exe` 无窗口包装器启动 PowerShell watchdog，避免任务执行时出现短暂终端闪窗；电脑休眠或券商连接断开时，任务注册成功也不等于行情完整。

watchdog 首选命令行校验进程；Windows 权限无法读取命令行时，会改用 owner-scoped PID、Python 可执行文件和最近的 runtime heartbeat 校验，并恢复 PID 文件，避免把仍在运行的 worker 判成不存在而重复启动。

部署者应在自己的 Windows 环境中验证任务状态、采集器心跳和最新行情记录。任务注册成功不代表行情完整；电脑休眠或券商连接断开时会造成采集缺口。

查看或停止：

```powershell
.\scripts\qqq_0dte_quote_collector_watchdog.ps1 -Mode status -OwnerId $ownerId
.\scripts\qqq_0dte_quote_collector_watchdog.ps1 -Mode stop -OwnerId $ownerId
.\scripts\unregister_qqq_0dte_quote_collector_task.ps1 -StopWorker
```

卸载脚本支持 `-WhatIf`。停止使用 stop-file 并等待 worker 自己退出，不强制结束其他 Python 进程。

## 与现有工作流的关系

这次升级不改变订单提交、实盘 worker 或策略参数。它只增强行情证据、质量判断和调度包装；每日复盘仍是只读研究，影子交易和实盘验证必须在连续数据达到质量闸门后分阶段开启。owner-scoped 采集器使用独立的配置、PID、stop-file 和 runtime 目录，API 生命周期清理、Python 桌面启动器和 Go 客户端启动器都会跳过这类由 watchdog 管理的采集器，避免重启应用时误停计划任务。

当前工作区曾出现过旧 runtime 文件显示 `worker_running=true`、但 PID 和数据库没有同步更新的情况。后续诊断以 PID/命令行、heartbeat 和数据库最新分钟为准；旧 runtime 文件只能作为历史状态线索。
