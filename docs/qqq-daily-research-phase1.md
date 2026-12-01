# QQQ 0DTE 每日研究档案：第一期

本期把每天已有的行情、机会和交易证据保存成可追溯的研究样本。入口：**期权 Agent Strategy Lab → QQQ 0DTE → 交易复盘 → 每日研究档案**。

## 使用

- 本地 API 运行期间，归档器每分钟检查一次，在美东标的常规收盘 20 分钟后生成档案。交易日历处理休市、夏令时和提前收盘；研究窗口截止标的收盘，不包含其后 ETF 期权可能继续交易的时段。
- 自动归档独立于交易 Worker。启用状态可在页面切换；首次只归档最近已完成交易日，之后补齐停机期间的交易日，每轮最多五天。关机期间不会执行，重新启动本地 API 后补录。
- 页面可以选择历史交易日手动归档。默认读取已有版本；“重新归档”重新读取数据，内容变化后产生新的不可变版本，旧版本保留。
- 可查看特征、机会、被过滤及缺失样本、决策原因、确认成交配对、数据来源，并导出当前报告 JSON。
- 历史手动归档仅使用已有本地资料。自动归档会通过现有市场数据读取接口尝试补齐近期标的分钟线；失败仍生成缺失档案，不能把数据获取失败解释成无机会或无交易。

## 数据与计算口径

| 数据 | 来源与处理 |
| --- | --- |
| QQQ 期权 | 本地 `option_quote_snapshots`，严格限定 QQQ.US、当日到期、纽约常规时段。SQLite 只读访问。 |
| 标的分钟线 | 既有分钟缓存及 `data/qqq_0dte/underlying_research/YYYY-MM-DD.json`。现有标准化行情读取结果被动保存，自动归档还会尝试收盘后读取。只保存已完成分钟，保留首次接收时间。 |
| 决策 | 按本地配置归档日研究、tail 和 worker instance 历史；共享旧日志需能明确匹配到目标账户。保留跳过、失败及无操作记录，按事实去重。 |
| 成交 | 只认可可确认的成交事实；提交订单或限价不能冒充成交价。按同账户、同合约、同日多头入场进行 FIFO 配对。 |
| 版本 | 保存事件实际携带的策略版本和配置指纹，不用当前配置反推历史。 |

每五分钟形成一组特征，并为 Call、Put 分别按当时已知现价选择最近行权价；选约规则及平局规则固定。对每个选中合约检查 15 分钟报价路径，保留失败和亏损样本。最后不足 15 分钟的样本也保留并说明原因。

特征使用当时已经收到、从开盘连续完整的分钟线前缀，允许最后完整分钟距观察时点最多 120 秒，并保留实际截止时间与延迟。量比与前一交易日的相同截止分钟比较。收盘后才收到的历史分钟线可以补充全天行情证据，不能倒填成当时已知的盘中特征；旧缓存没有接收时间的部分标为重建数据。

机会标签按一张标准合约计算：买 ask、卖 bid，默认每边手续费 $0.65、每股每边滑点 $0.01；这些是固定研究假设，不是当前券商费率。要求正向双边报价、数量、来源、乘数、价差与连续性检查通过。报价缺失不回退成 last 或理论价。

这些相互重叠的窗口是**研究标签**，不能相加成组合日收益；最大浮盈、最大浮亏和观察窗口上限都使用事后路径。它们不是完整影子成交，也不是每天可实现的最大收益。

实际交易毛收益仅覆盖已配对的确认成交。费用不完整时净收益为 `null`，页面显示“—”；没有日志不等于已证明无交易。不能把部分成交历史当成完整账户日损益。

## 可追溯存储与接口

- 研究档案：`data/qqq_0dte/daily_research/<owner>/<交易日>/<内容SHA256>.json`。`latest.json` 仅是最新版本指针；旧内容文件保留。线程锁、进程锁及原子替换防止并发覆盖。
- 自动归档设置：`data/owners/<owner>/qqq_0dte/daily_research/automation.json`。
- `GET /agent-strategy-lab/daily-research?limit=30`：档案列表及自动归档状态。
- `POST /agent-strategy-lab/daily-research/archive`：`{"session_date":"2026-09-17","refresh":false}`，只接受已完成交易日。
- `GET /agent-strategy-lab/daily-research/2026-09-17?revision=1`：读取版本。
- `GET /agent-strategy-lab/daily-research/2026-09-17/export`：导出 JSON。
- `POST /agent-strategy-lab/daily-research/automation`：`{"enabled":true}`。
- `GET /agent-strategy-lab/daily-research/walk-forward?end_date=2026-09-17&train_sessions=20&test_sessions=5&min_samples=5`：只读滚动研究，不会归档、改参数或提交订单。

上述接口根据本机配置确定数据范围；请求正文不能越权选择其他 owner。设置 `QQQ_DAILY_RESEARCH_AUTOSTART=false` 可以关闭 API 内的归档线程。

## 机会关联与 Walk-Forward

Worker 在每个已评估的分钟槽位额外写入 `strategy_decision` 事件。事件保留当时的入场/退出条件、策略参数、意图、决策日志、仓位前状态、是否允许交易，以及可识别的拒绝原因；记录失败不会中断策略或订单流程。影子入场和退出使用相同的关联字段，并记录影子仓位变化，但不调用下单、合约解析或券商交易接口。

每条策略尝试有自己的 `opportunity_id`，同一市场分钟槽位还有稳定的 `market_slot_id`；退出事件可通过已落盘的 `parent_opportunity_id` 回到入场生命周期。日报保留这些显式关系，并只允许三种成交关联：成交自身携带的机会 ID、已落盘决策与同账户/券商/订单号的精确映射、或已落盘的父机会 ID。不会按相近时间猜测关联。

日报市场样本与盘中事件还共享 `market_snapshot_id`：它由交易日、标的和已完成分钟 bar 的观察边界（bar 开始后一分钟，UTC）生成，不含账户或策略参数。日报的五分钟特征与 Call/Put 样本携带该 ID；关联视图只在 ID 完全一致时显示日报样本。其它分钟槽位没有对应的五分钟样本时会显示为空，不会取时间上最近的一条。

页面的“机会 → 决策 → 影子 → 成交”区域展示已关联证据和缺口。早于该升级生成的档案没有这些事件，重新归档也只能读取当日仍存在的本地历史，不能补造未记录的盘中条件。

walk-forward 只读取内容寻址的日报版本。它仅把同时满足“精确机会归属、确认 FIFO 平仓、费用完整、净收益已知”的成交作为收益标签；其余记录会显示为未标注及原因。候选只在训练窗口中按已记录的策略变体、白名单参数或布尔入场条件做描述性分组，随后在更晚的完整测试窗口统计。结果不自动发布候选、不改变 shadow 或实盘行为，也不读取当前 Worker 配置。

## 验收记录

矩阵：`docs/financial-report-acceptance-matrix.json` 中 `qqq-daily-*` 用例。原有非财报研究边界保留；行业 KPI、IR、财报一致预期和分析师评级不属于本次功能，未新增此类推断。

| 用例 | 自动验证 |
| --- | --- |
| 交易日、DST、半日市与收盘宽限 | `tests/test_qqq_daily_research_scheduler.py` |
| 已完成分钟、首次观察保留、时区未知拒绝 | `tests/test_qqq_daily_research_capture.py` |
| 特征不读取未来、固定选约、双边报价与逐合约缺口 | `tests/test_qqq_daily_research_market.py` |
| owner 隔离、去重、未确认订单、缺费、不可变版本 | `tests/test_qqq_daily_research_service.py` |
| 数据范围、请求越权字段、导出 | `tests/test_qqq_daily_research_router.py` |
| 机会 ID、影子/真实成交、日报市场快照的精确关联 | `tests/test_qqq_0dte_live_worker_entry_fill.py`、`tests/test_qqq_daily_research_market.py`、`tests/test_qqq_daily_research_service.py` |
| 仅历史档案的 walk-forward 研究与样本外隔离 | `tests/test_qqq_0dte_opportunity_walk_forward.py` |
| 页面字段契约、缺失值、机会筛选 | 前端类型检查及组件渲染检查 |

验证命令：

```powershell
.venv/Scripts/python.exe -m pytest -q tests/test_qqq_daily_research_capture.py tests/test_qqq_daily_research_scheduler.py tests/test_qqq_daily_research_router.py tests/test_qqq_daily_research_service.py tests/test_qqq_daily_research_market.py -p no:cacheprovider --basetemp tmp/pytest-daily-research-acceptance
cd frontend
cmd /c npm run lint
```

2026-09-18 验收结果：

- **PASS：166 项相关测试**，覆盖上述五个新增测试文件，以及 `test_agent_strategy_lab_service.py`、`test_api_fosun_history_bars.py`、`test_worker_instance_registry.py`、`test_workflow_router.py`、`test_qqq_0dte_quote_collector.py`。Python 编译检查、前端 `tsc --noEmit` 与组件渲染检查通过。
- **PASS：矩阵结构校验**，8 个用例覆盖全部要求的维度。五个 `qqq-daily-*` 用例通过；`non-financial-research-boundary` 通过，本功能没有推断公司财报、IR、预期或分析师资料。
- **WAIVED：`audit-evidence-chain-and-export`、`backtest-assumption-provenance` 的完整原有验收**，本期没有改动其实现；保留矩阵用例，但不声称本次重新验证了完整 MCP 审计导出链。
- **BLOCKED：仓库全量测试**，`scripts/verify-local.ps1 -SkipFrontend` 的收集阶段遇到环境中 `jsonschema_specifications` 依赖 JSON 文件的 UTF-8 BOM 解析错误。相关范围通过不能替代全仓绿灯。
- Windows 新目录并发回归及额外 50 轮、400 次并发归档压力检查通过，每轮仅创建一个版本。保留路径逃逸、symlink/junction 拒绝检查。
- 主应用进程内接口 smoke 通过：隔离测试数据下可列出五日档案、读取和导出一致内容，缺费净收益保留 `null`。测试没有启动 API 生命周期或交易 Worker。

2026-09-19 机会关联第一阶段验收结果：

- **PASS：127 项核心回归**，覆盖 Worker 机会事件、日报市场/归档、路由和只读 walk-forward；另有 **92 项** 采集、调度、市场、归档和实例注册回归通过。
- **PASS：Python 编译检查、前端 `tsc --noEmit` 和验收矩阵**；矩阵现有 10 个用例，覆盖显式关联、无未来窗口选择和不写回策略配置。
- **运行态说明：** 新版 `dist/Backend.exe` 已完成隔离启动与 OpenAPI 路由验证，但当前 `8010` 仍是升级前启动的进程，尚未加载新路由；本次未停止或重启正在运行的 API、Worker 或 watchdog。受控重启后，新的记录链路才会开始写入。

相关回归的复现命令：

```powershell
$env:QQQ_DAILY_RESEARCH_AUTOSTART='false'
$env:LOCAL_DEVICE_AUTH_ENABLED='false'
.venv/Scripts/python.exe -m pytest -q tests/test_qqq_daily_research_capture.py tests/test_qqq_daily_research_scheduler.py tests/test_qqq_daily_research_router.py tests/test_qqq_daily_research_service.py tests/test_qqq_daily_research_market.py tests/test_agent_strategy_lab_service.py tests/test_api_fosun_history_bars.py tests/test_worker_instance_registry.py tests/test_workflow_router.py tests/test_qqq_0dte_quote_collector.py -p no:cacheprovider --basetemp tmp/pytest-daily-final-regression-01
.venv/Scripts/python.exe -m compileall -q api tests
.venv/Scripts/python.exe C:/Users/17852/.codex/skills/financial-report-acceptance/scripts/validate_matrix.py --matrix docs/financial-report-acceptance-matrix.json
```

部分采集器配置测试使用隔离环境变量，以兼容旧测试夹具中的 owner 约定；产品配置没有修改。

## 首批档案

已用本地已有资料生成 2026-09-11、09-14、09-15、09-16、09-17 五个交易日的第一版档案，并逐一回读核对内容哈希；共保留 780 个固定机会窗口，包含报价估算、被过滤及缺失样本。自动归档设置已启用，归档进度记至 09-17。

五天当前都缺少可用的 QQQ 标的分钟线，数据质量均为 `partial`；基于这些分钟线的 VWAP、同时间量比等指标仍为空。后续运行将保留首次观察的分钟行情，不能把后来补到的数据伪装成过去实时已知数据。09-17 的本地记录识别出 2 条确认成交、1 组配对，毛收益 $16；费用不完整，净收益为空，且不代表完整账户当日收益。

这次只初始化本地研究档案及其独立自动归档设置。自动归档线程将在本地 API 加载新代码后运行；本次未重启交易服务，未生成新的客户安装包或部署云端，因此没有可报告的部署版本或部署健康检查。

DOWNGRADE：旧报价的采集周期时间不证明交易所报价或实际接收时间；部分 IV/Greeks 缺少单位和计算来源，只保留原值；部分交易日的分钟线、双边报价或费用缺失。所有缺口随档案和导出保留，不能晋升为可靠盈利结论。

本期不实现自动生成或发布策略、不实现完整前瞻影子撮合。源码接入 API 启停生命周期；现有已启动进程须加载新代码才会运行新归档器。客户安装包与云端部署不在本次范围。
