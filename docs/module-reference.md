# 模块说明 / Module Reference

本文按当前公开仓库的代码结构说明各模块职责、主要入口和协作关系。目录中的模块会随项目演进；新增功能时请同步更新本说明。

This guide describes the responsibilities, entry points, and interactions of the modules in the current public repository. Modules may change as the project evolves; update this guide when adding major functionality.

## 项目范围与运行链路 / Scope and Runtime Flow

本仓库提供可自行部署的行情、研究、回测、券商连接和交易工作站，包括券商账户配置、模拟交易与实盘交易功能。产品层的用户身份认证、设备会话、产品许可、订阅和支付实现不属于本公开源码范围。`.env`、本机账户数据、密钥、订单记录和运行数据库属于部署者的本地运行数据，不应提交。

The repository provides a self-hosted workstation for market data, research, backtesting, broker connections, and trading. It includes broker account configuration, paper trading, and live trading. Product-level user identity, device sessions, product licensing, subscriptions, and payment implementations are outside this public source scope. `.env` files, local account data, secrets, order records, and runtime databases belong to the operator's local environment and must not be committed.

```mermaid
flowchart LR
  Config[配置 / config] --> API[FastAPI / api]
  UI[Next.js 前端 / frontend] <--> API
  API --> Services[业务服务 / services]
  Services --> Providers[行情源与券商 / providers and brokers]
  Strategies[研究、策略与 workers / research, strategies, workers] --> Services
  MCP[MCP 工具入口 / MCP tools] --> Services
  API <-->|HTTP 行情请求与响应 / quote requests and responses| Cloud[QQQ 云端只读行情采集 / read-only QQQ collector]
  Scripts[启动与运维脚本 / scripts] --> API
  Tests[测试 / tests] -.验证.-> API
  Tests -.verify.-> UI
```

常见的数据与执行路径是：本机配置进入 API；前端通过 API 访问行情、研究和交易功能；策略或 worker 生成研究结果、交易信号或执行请求；服务层校验账户上下文、交易限制和安全条件，再调用相应券商适配器。MCP 为兼容 AI 客户端提供另一种工具入口。QQQ 云端采集器单独运行，只向主应用提供行情数据。

A typical data and execution path starts with local configuration loaded by the API. The frontend calls the API for market data, research, and trading. Strategies or workers produce research results, signals, or execution requests; the service layer validates account context, trading limits, and safety conditions before calling a broker adapter. MCP provides an additional tool interface for compatible AI clients. The QQQ cloud collector runs separately and supplies market data to the main application.

## 中文模块说明 / Chinese Module Guide

### `api/`：后端应用与交易领域代码

- `api/main.py` 是 FastAPI 应用组合入口，加载配置、初始化公共组件并挂载各路由。它也保留了一些直接定义的基础和集成接口，例如健康/版本与进程控制、OpenBB 外部研究、TradingAgents 对话和任务，以及 Longbridge 行情网关请求。新增 HTTP API 时，路由通常放在 `api/routers/`，业务规则放在 `api/services/` 或相应领域模块中。
- `api/routers/` 将 HTTP 请求映射到后端能力。主要路由包括：`market_data.py` 与 `market_news.py`（行情、市场数据源和新闻）；`dashboard_market.py`（仪表盘市场摘要）；`backtest.py` 与 `backtests.py`（回测分析和任务）；`options_trade.py`（期权分析及交易接口）；`auto_trader.py` 与 `auto_trading.py`（自动交易配置、运行控制和状态）；`agent_strategy_lab.py`、`workflow.py`、`qqq_0dte_strategy.py` 与 `qqq_daily_research.py`（策略研究、工作流、QQQ 策略和日报）；`fees_risk.py`（费用与风险配置）；`notifications.py`（通知）；`audit.py`（审计）；`setup.py`（本机运行与券商连接设置）；`cloud_collector_status.py` 和 `qqq_0dte_quote_collector.py`（行情采集器状态与控制）。`local_context.py` 为本机请求提供运行上下文。
- `api/services/` 承载可复用的业务逻辑。其职责按主题包括：券商客户端、账户选择与账户路由；订单查询、交易权限、下单安全、费用和风险；公共行情源、市场新闻、行情缓存与历史数据；策略工作区、计划、版本、发布控制和故障恢复；自动交易运行状态、进程管理与 worker 注册；期权合约、Greeks、价差执行；基本面、ETF 配对、QQQ 研究和采集证据；审计与通知。路由负责协议和请求/响应转换，服务负责业务编排。
- `api/services/account_registry.py` 管理部署者本机的券商账户注册和连接生命周期；`credential_vault.py` 保护券商凭据；`account_routing.py` 与券商上下文服务按运行请求选择券商账户。它们处理券商接入配置，不属于产品用户身份或订阅功能。
- `api/brokers/` 定义统一券商接口、能力描述、注册表和适配器，覆盖 Longbridge、Futu OpenD、Tiger、Fosun 与 uSmart。调用方通过统一服务层访问各券商的行情、账户、订单和交易能力，具体可用能力受适配器与券商 SDK 支持范围影响。
- `api/engine/` 提供策略执行管线的基础构件：输入和输出类型、入场规则、离场规则、仓位 sizing、安全 guard 以及 `pipeline.py` 编排。它供策略运行逻辑组合使用。
- `api/` 根目录中的领域模块包含自动交易、研究、策略与 worker 实现。主要族群包括 `auto_trader*.py`（自动交易和研究任务）、`factor_lab*.py`（因子实验、基本面、风险、仓位、纸面和实盘执行）、`etf_pair_*.py`（ETF 配对扫描、回放、组合和运行 worker）、`qqq_0dte*`（QQQ 0DTE 策略、行情采集和实盘 worker）、`*spread*`（信用价差与铁鹰策略 worker）、`stock_options_swing_worker.py`（股票期权摆动策略），以及 `fundamental_*.py`（基本面快照、评分和策略筛选）。共享运行态和进程协调分别由 `runtime_bridge.py`、`longport_history_gate.py`、`worker_instance_registry` 等模块支持。
- `api/services/worker_instance_registry.py` 管理后台 worker 的实例注册与运行协调；`runtime_bridge.py` 汇总自动交易、ETF worker 和运行进程状态；`longport_history_gate.py` 协调历史行情请求优先级。
- `api/schemas_*.py` 集中定义 API 请求、响应及配置数据结构；`research_data_provider.py`、`market_data.py` 提供研究和行情数据访问适配；`perf_metrics.py` 汇总性能指标。

### `frontend/`：Next.js 网页工作站

- `frontend/app/` 使用 Next.js App Router 实现页面。`/dashboard` 展示市场概况；`/market` 和 `/news` 提供行情分析与新闻；`/signals` 展示信号；`/research` 与 `/research/factor-lab` 支持股票研究和因子实验；`/backtest` 用于策略回测；`/options` 用于期权分析；`/trade` 提供交易操作界面。
- 自动化与策略页面包括 `/auto-trading` 下的股票、ETF 配对、期权摆动、QQQ 0DTE/1DTE 和运行操作子页面，另有 `/auto-trader`、`/strategy/qqq-0dte`、`/strategy/qqq-1dte`、`/strategy-plans`、`/agent-strategy-lab`、`/tradingagents` 与 `/workflow`，分别展示自动交易、策略运行、计划管理、Agent 辅助研究和工作流。
- 运维与本机设置页面包括 `/setup`、`/operations`、`/notifications` 和 `/admin/cloud-monitor`，用于本机配置（包括券商连接设置）、运行状态、通知设置和云采集器监控。
- `frontend/components/` 保存页面共享的导航、应用框架、表格、图表、表单和策略工作区组件。`frontend/lib/` 集中处理 API 请求、类型定义、缓存、数据转换和图表/策略辅助逻辑。`frontend/app/local-agent/[[...path]]/route.ts` 提供到本地后端的请求代理。TypeScript 类型检查和开发/构建命令定义在 `frontend/package.json`。

### `mcp_server/`：MCP 工具与共享分析能力

- `broker_mcp_server.py` 是券商 MCP 的兼容启动入口；主要实现位于 `longport_mcp_server.py`。它把券商、市场、账户、订单或策略相关操作暴露为 MCP 工具，供兼容的 AI 客户端调用。
- `community_mcp_server.py` 是研究用途的 MCP 入口，提供行情、期权研究、简单回测和纸面交易工具。
- `market_mcp_tools.py`、`notification_mcp_tools.py`、`mcp_extensions.py`、`trade_journal.py` 与 `alert_manager.py` 提供市场、通知、扩展工具、交易日志和告警支持。`backtest_engine.py`、`options_service.py`、`risk_manager.py`、`fee_model.py`、`strategies.py`、`synthetic_option_pricing.py` 与 `ml_common.py` 提供回测、期权、风险、费用、策略、定价和机器学习共用逻辑。
- `mcp_server/strategy_qqq_0dte/` 集中放置 QQQ 0DTE/1DTE 策略核心，包括市场状态识别、确认信号、关键价位、成交量信号、合约筛选和定价、退出规则、状态快照、实盘运行器、订单管理适配、价差策略及回测/监控能力。API 与 worker 负责调用这些领域能力。

### `cloud/`：独立行情采集服务

- `cloud/qqq_0dte_collector/` 是独立部署的 QQQ 与 QQQ 0DTE 行情网关，提供实时行情、历史 K 线和期权快照/分钟线采集。其实现只建立 Longbridge 行情上下文，不创建交易上下文，也不提交订单。
- `app.py` 是采集服务入口；目录内的部署脚本、HTTPS/反向代理设置、SSM 辅助脚本和 README 说明云主机部署与维护。主项目可通过配置连接该采集器，桌面端 worker 和研究服务再消费采集数据。

### `config/`：本机运行配置

- `env_loader.py` 负责加载环境变量；`live_settings.py` 汇总 API 与交易运行设置；`user_env_store.py` 提供按本机运行身份组织的环境设置读取；`notification_settings.py` 处理通知配置。
- 根目录 `.env.example` 是空值示例，说明券商、行情源、前端/API 地址等常见配置项。实际密钥和账户资料必须保存在本机忽略文件或系统密钥存储中。

### `scripts/`：启动、检查与运维

- `start-api.*`、`run_api.py` 与 `start-frontend.*` 启动本地服务；`backend_uvicorn_spec.py` 统一后端启动参数。
- `verify-local.ps1`、`smoke_options.py`、`pressure_test_30m.py` 和 `verify_worker_kline_fetch.py` 用于本地检查、冒烟验证、压测或行情抓取验证。
- `option_strategy_*preflight*.py`、`option_strategy_version_evidence.py` 与 `option_strategy_browser_fixture.py` 用于期权策略预检、版本证据和浏览器验收辅助。
- QQQ 行情采集器相关 PowerShell/VBS 脚本负责 watchdog、计划任务注册/移除和本地隧道；其余脚本用于缓存修复、环境诊断、图标生成和清理。
- `check-community-boundary.ps1 -Strict` 检查公开仓库边界、忽略的本机数据、安装包和明显的密钥样式值。脚本用途与调用方式见 `scripts/README.md`。

### `tests/` 与 `frontend/tests/`：回归验证

- 根目录 `tests/` 使用 pytest 验证 API、服务、券商适配器、交易安全、策略、回测、MCP、worker 和云采集器等行为。测试文件通常以被测模块或功能域命名。
- `frontend/tests/` 验证前端的策略工作区、行情数据、事件复盘和运行状态等关键逻辑。
- 测试是模块边界和行为的回归约束；新增或调整领域功能时，应优先更新对应功能域的验证。

### `data/`、`assets/`、`docs/` 与根目录支持文件

- `data/` 是本机生成的 K 线、账户配置、凭据、缓存、策略状态和交易记录等运行数据的默认位置。仓库只跟踪少量 `.gitkeep` 占位文件；实际数据由 `.gitignore` 排除。
- `assets/` 保存项目图标等静态资源。
- `docs/` 保存功能矩阵、架构与实现说明、研究方案、验收记录和运维文档。`docs/module-reference.md` 是本模块导览，`docs/功能实现矩阵.md` 提供功能与代码目录的速查。
- 根目录的 `requirements*.txt` 管理 Python 依赖；`frontend/package.json` 管理前端依赖与命令；`SECURITY.md`、`CONTRIBUTING.md`、`LICENSE`、`NOTICE`、`TRADEMARKS.md` 和第三方声明文件说明安全报告、贡献方式、许可与品牌边界。

## English Module Guide

### `api/`: Backend Application and Trading Domain

- `api/main.py` is the FastAPI composition root. It loads configuration, initializes shared components, and mounts the HTTP routers. It also retains directly defined foundational and integration endpoints for health/version and process controls, OpenBB external research, TradingAgents chat and tasks, and Longbridge market-data gateway requests. New HTTP endpoints generally belong in `api/routers/`, while business rules belong in `api/services/` or the relevant domain module.
- `api/routers/` maps HTTP requests to backend capabilities. Major routers include `market_data.py` and `market_news.py` for quotes, providers, and news; `dashboard_market.py` for dashboard summaries; `backtest.py` and `backtests.py` for analysis and backtest jobs; `options_trade.py` for options research and trading; `auto_trader.py` and `auto_trading.py` for automated-trading configuration, runtime control, and status; `agent_strategy_lab.py`, `workflow.py`, `qqq_0dte_strategy.py`, and `qqq_daily_research.py` for strategy research and workflows; `fees_risk.py` for fees and risk settings; `notifications.py` for notifications; `audit.py` for audit records; `setup.py` for local runtime and broker connection setup; and `cloud_collector_status.py` plus `qqq_0dte_quote_collector.py` for collector status and control. `local_context.py` supplies local request context.
- `api/services/` contains reusable business logic grouped around broker clients, account selection and routing; order queries, trading permissions, order safety, fees, and risk; public market data, news, caching, and history; strategy workspaces, plans, versions, release control, and recovery; automated-trading runtime, process control, and worker registration; options contracts, Greeks, and spread execution; fundamentals, ETF pairs, QQQ research, and collection evidence; plus audit and notifications. Routers handle the HTTP boundary; services coordinate business behavior.
- `api/services/account_registry.py` manages operator-configured broker-account registration and connection lifecycle; `credential_vault.py` protects broker credentials; and `account_routing.py` plus broker-context services select the account for each run. These modules handle broker connection configuration, not product-user identity or subscriptions.
- `api/brokers/` defines the common broker contract, capability metadata, registry, and adapters for Longbridge, Futu OpenD, Tiger, Fosun, and uSmart. Callers use the shared service layer for supported market-data, account, order, and trading operations. Actual capabilities depend on each adapter and broker SDK.
- `api/engine/` provides reusable strategy-pipeline building blocks: input/output types, entry rules, exit rules, position sizing, safety guards, and orchestration in `pipeline.py`.
- Domain modules at the `api/` root implement research, strategies, and workers. Major groups include `auto_trader*.py` for automated trading and research jobs; `factor_lab*.py` for factor experiments, fundamentals, risk, sizing, paper and live execution; `etf_pair_*.py` for pair scanning, replay, portfolio management, and worker execution; `qqq_0dte*` for QQQ 0DTE strategy execution, quote collection, and live workers; `*spread*` for credit-spread and iron-condor workers; `stock_options_swing_worker.py` for stock-options swing trading; and `fundamental_*.py` for fundamental snapshots, scoring, and strategy selection. Shared runtime and process coordination are supported by modules such as `runtime_bridge.py`, `longport_history_gate.py`, and `worker_instance_registry`.
- `api/services/worker_instance_registry.py` manages background-worker registration and coordination; `runtime_bridge.py` summarizes automated-trading, ETF-worker, and process status; and `longport_history_gate.py` coordinates history-request priority.
- `api/schemas_*.py` define API request, response, and configuration structures. `research_data_provider.py` and `market_data.py` adapt research and quote sources, while `perf_metrics.py` collects performance metrics.

### `frontend/`: Next.js Web Workstation

- `frontend/app/` uses the Next.js App Router. `/dashboard` shows a market overview; `/market` and `/news` provide market analysis and news; `/signals` displays signals; `/research` and `/research/factor-lab` support equity research and factor experiments; `/backtest` runs strategy backtests; `/options` provides options analysis; and `/trade` exposes trading controls.
- Strategy and automation pages include stock, ETF-pair, options-swing, QQQ 0DTE/1DTE, and runtime-operation pages under `/auto-trading`, plus `/auto-trader`, `/strategy/qqq-0dte`, `/strategy/qqq-1dte`, `/strategy-plans`, `/agent-strategy-lab`, `/tradingagents`, and `/workflow`. They present automated trading, strategy runtime, plan management, agent-assisted research, and workflow operations.
- Local setup and operations pages include `/setup`, `/operations`, `/notifications`, and `/admin/cloud-monitor`, covering local configuration (including broker connections), runtime status, notifications, and cloud-collector monitoring.
- `frontend/components/` contains shared navigation, application shell, tables, charts, forms, and strategy-workspace components. `frontend/lib/` centralizes API requests, types, caching, data transforms, and chart/strategy helpers. `frontend/app/local-agent/[[...path]]/route.ts` proxies requests to the local backend. Development, build, and TypeScript-check commands are defined in `frontend/package.json`.

### `mcp_server/`: MCP Tools and Shared Analysis

- `broker_mcp_server.py` is a compatibility launcher for broker MCP; the main implementation is `longport_mcp_server.py`. It exposes broker, market, account, order, or strategy operations as tools for compatible AI clients.
- `community_mcp_server.py` is a research-oriented MCP entry point for quotes, options research, simple backtests, and paper-trading tools.
- `market_mcp_tools.py`, `notification_mcp_tools.py`, `mcp_extensions.py`, `trade_journal.py`, and `alert_manager.py` provide market and notification tools, extensions, trade journals, and alerts. `backtest_engine.py`, `options_service.py`, `risk_manager.py`, `fee_model.py`, `strategies.py`, `synthetic_option_pricing.py`, and `ml_common.py` provide shared backtesting, options, risk, fee, strategy, pricing, and machine-learning logic.
- `mcp_server/strategy_qqq_0dte/` contains the QQQ 0DTE/1DTE strategy core: regime detection, confirmation signals, key levels, volume signals, contract selection and pricing, exit rules, state snapshots, live runners, order-management adapters, spread strategies, and backtest/monitoring capabilities. The API and workers invoke this domain logic.

### `cloud/`: Standalone Market-Data Collector

- `cloud/qqq_0dte_collector/` is a separately deployed market-data gateway for QQQ and QQQ 0DTE. It collects live quotes, historical bars, options snapshots, and minute bars. It creates a Longbridge quote context only; it does not create a trading context or submit orders.
- `app.py` is the collector entry point. Deployment, HTTPS/reverse-proxy, and Systems Manager helper scripts plus the README document cloud-host setup and maintenance. The main application can connect to this service, and desktop workers and research services can consume its collected data.

### `config/`: Local Runtime Configuration

- `env_loader.py` loads environment variables; `live_settings.py` combines API and trading runtime settings; `user_env_store.py` reads environment settings organized by local runtime owner; and `notification_settings.py` manages notification preferences.
- The root `.env.example` provides blank examples for broker, market-data, and local API/frontend settings. Real secrets and account records belong in ignored local files or an operating-system secret store.

### `scripts/`: Startup, Checks, and Operations

- `start-api.*`, `run_api.py`, and `start-frontend.*` launch the local services. `backend_uvicorn_spec.py` centralizes backend startup options.
- `verify-local.ps1`, `smoke_options.py`, `pressure_test_30m.py`, and `verify_worker_kline_fetch.py` support local checks, smoke checks, load checks, and market-data fetch validation.
- `option_strategy_*preflight*.py`, `option_strategy_version_evidence.py`, and `option_strategy_browser_fixture.py` support options-strategy preflight, version evidence, and browser acceptance workflows.
- QQQ collector PowerShell/VBS scripts manage watchdogs, scheduled-task registration/removal, and local tunnels. Other scripts repair caches, diagnose environments, generate icons, or clean up local processes.
- `check-community-boundary.ps1 -Strict` checks repository scope, ignored local data, installer artifacts, and common credential-like values. Usage details are in `scripts/README.md`.

### `tests/` and `frontend/tests/`: Regression Coverage

- Root `tests/` uses pytest to check API and service behavior, broker adapters, trade safety, strategies, backtesting, MCP, workers, and the cloud collector. Test filenames generally identify the module or feature area under test.
- `frontend/tests/` covers key frontend behavior such as strategy workspaces, market data, event review, and runtime status.
- These tests act as regression constraints on module boundaries and behavior. When changing a domain feature, update the checks for that feature area.

### `data/`, `assets/`, `docs/`, and Root Support Files

- `data/` is the default location for locally generated bars, account configuration, credentials, caches, strategy state, and trade records. The repository tracks only a small number of `.gitkeep` placeholders; actual runtime data is excluded by `.gitignore`.
- `assets/` contains static resources such as project icons.
- `docs/` contains the feature matrix, architecture and implementation notes, research plans, acceptance records, and operations guides. This file is the module guide; `docs/功能实现矩阵.md` is a concise feature-to-code index.
- Root `requirements*.txt` files manage Python dependencies; `frontend/package.json` manages frontend dependencies and commands. `.github/` contains issue and pull-request templates. `SECURITY.md`, `CONTRIBUTING.md`, `LICENSE`, `NOTICE`, `TRADEMARKS.md`, and third-party notices cover security reports, contributions, licensing, and brand boundaries.
