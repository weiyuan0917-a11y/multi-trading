# MultiTrading

<p align="center">
  <img src="assets/windows/multitrading-logo-source.png" alt="MultiTrading logo" width="160" />
</p>

MultiTrading is a self-hosted platform for market data, quantitative research, backtesting, and automated trading. The public source includes broker connectors, account configuration, simulation workflows, and live-trading routes. It is intended to run under the operator's control on their own machine or server.

The project includes market-data collection, stock and options research, strategy development, backtests, risk controls, worker processes, a web interface, and MCP tools. Supported features depend on the configured data providers and broker SDKs.

## Windows installer / Windows 一键安装

**Download / 下载：** [MultiTradingSetup-V2.0.1.exe](https://github.com/weiyuan0917-a11y/multi-trading/releases/download/V2.0.1/MultiTradingSetup-V2.0.1.exe) · [V2.0.1 release page / 发布页面](https://github.com/weiyuan0917-a11y/multi-trading/releases/tag/V2.0.1)

### 中文

1. 下载上方的 Windows x64 安装包并双击运行，按安装向导完成安装。
2. 从桌面快捷方式或 Windows 开始菜单启动 MultiTrading。安装包已包含应用运行所需组件，普通用户无需单独安装 Python、Node.js 或 npm。
3. 首次使用时按应用提示登录或注册；账号鉴权和订阅验证需要联网。
4. 在应用设置中配置行情数据源和券商账户。建议先使用模拟环境核对配置，再启用实盘交易。券商凭据应妥善保存在本机，不要上传或提交到代码仓库。

### English

1. Download the Windows x64 installer above, open it, and follow the setup wizard.
2. Launch MultiTrading from the desktop shortcut or Windows Start menu. The installer bundles the components required to run the application; a separate Python, Node.js, or npm installation is not required for normal use.
3. On first launch, sign in or create an account when prompted. Account authentication and subscription verification require an internet connection.
4. Configure market-data providers and broker accounts in the application settings. Check your configuration in a simulated environment before enabling live trading. Keep broker credentials on your own machine and out of the source repository.

## Run locally

Use Python 3.11 or newer and Node.js. From the repository root:

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt
    .venv\Scripts\python scripts/run_api.py

In another terminal:

    cd frontend
    npm install
    npm run dev

The API and web interface use local loopback addresses by default. Keep broker credentials and provider keys in an untracked local .env file or the operating system's secret store. Do not commit account data, tokens, logs, runtime state, or generated build output.

Before enabling a broker connection, review that provider's trading environment and order permissions. Verify settings in a simulation account first. Live orders may be submitted or cancelled by the running application; keep the API bound to localhost unless you have added network access controls appropriate for your deployment.

## Configuration

Copy .env.example to .env and fill only the settings required for your providers. The example contains blank values. The repository ignores local environment files and runtime account data.

Backend startup options are documented in scripts/README.md. Frontend dependencies and commands are in frontend/package.json. Optional integrations may require additional packages or provider-side setup.

## Modules / 模块说明

The repository is organized around a local API, a web interface, reusable trading and research services, and optional integrations. The table below describes the main modules in both Chinese and English; the [detailed module reference](docs/module-reference.md) lists their responsibilities and interactions in more depth.

| Module | 中文功能说明 | English description |
| --- | --- | --- |
| `api/main.py` | FastAPI 应用入口，加载本机配置、装配 HTTP 路由，并提供健康检查、运行控制及部分行情和研究集成接口。 | FastAPI application entry point. It loads local settings, mounts HTTP routers, and exposes health, runtime-control, and selected market-data and research integration endpoints. |
| `api/routers/` | HTTP 接口层，按市场行情、新闻、回测、期权、自动交易、策略研究、QQQ 日报、费用风控、通知、审计、本机设置和采集器运维组织 API。 | HTTP interface layer organized around market data, news, backtests, options, automated trading, strategy research, QQQ reports, fees and risk, notifications, audit, local setup, and collector operations. |
| `api/services/` | 可复用的业务层：选择券商账户并管理本地券商凭据，执行权限、风险和下单保护，查询订单；还负责行情、策略计划与版本、恢复、审计、通知、缓存及 worker 运行状态。 | Reusable business layer for broker-account selection and local broker credentials, permissions, risk and order safeguards, order queries, market data, strategy plans and versions, recovery, audit, notifications, caching, and worker runtime state. |
| `api/brokers/` | 统一券商接口、能力注册和适配器，支持 Longbridge、Futu OpenD、Tiger、Fosun 与 uSmart；具体能力由适配器和券商 SDK 决定。 | Shared broker interfaces, capability registry, and adapters for Longbridge, Futu OpenD, Tiger, Fosun, and uSmart. Available features depend on each adapter and broker SDK. |
| `api/engine/` 与策略模块 | 提供策略执行管线、入场/离场规则、仓位 sizing 和安全 guard；领域策略覆盖自动交易、Factor Lab、ETF 配对、QQQ 0DTE/1DTE、期权价差和基本面研究，并由 worker 执行或调度。 | Provides strategy pipelines, entry and exit rules, position sizing, and safety guards. Domain modules cover automated trading, Factor Lab, ETF pairs, QQQ 0DTE/1DTE, options spreads, and fundamental research, with workers for execution and scheduling. |
| `frontend/` | Next.js 工作站页面：仪表盘、行情与新闻、研究和因子实验、回测、期权、交易、策略计划、自动交易、通知、运行监控和本机券商设置；`components/` 与 `lib/` 提供共享 UI 和 API 客户端。 | Next.js workstation for dashboards, markets and news, research and factor experiments, backtests, options, trading, strategy plans, automation, notifications, runtime monitoring, and local broker setup. `components/` and `lib/` provide shared UI and API clients. |
| `mcp_server/` | 提供 MCP 工具入口：券商 MCP 暴露交易相关工具，community MCP 提供行情、期权研究、简单回测和纸面交易；并包含回测、费用、风险、期权和 QQQ 策略共用逻辑。 | Provides MCP tool entry points: broker MCP exposes broker-related tools, while community MCP offers quotes, options research, simple backtests, and paper trading. The directory also contains shared backtesting, fee, risk, options, and QQQ strategy logic. |
| `cloud/qqq_0dte_collector/` | 独立的 QQQ 行情网关，采集实时行情、历史 K 线和 0DTE 期权快照；只使用行情连接，不创建交易连接、不提交订单。 | Standalone QQQ market-data gateway for live quotes, historical bars, and 0DTE option snapshots. It uses quote access only; it does not create a trading connection or submit orders. |
| `config/` 与 `.env.example` | 加载本机运行参数、券商和行情源配置、交易设置及通知偏好；示例文件仅提供空值模板，真实凭据留在本机。 | Loads local runtime settings, broker and market-data configuration, trading settings, and notification preferences. The example file contains blank templates; real credentials stay local. |
| `scripts/` | 启动 API/前端，执行本地检查、行情与策略预检、采集器计划任务维护、缓存修复和发布边界扫描。 | Starts the API and frontend; runs local checks, market-data and strategy preflights, collector task maintenance, cache repair, and public-release boundary scans. |
| `tests/` 与 `frontend/tests/` | 覆盖 API、券商适配器、交易安全、策略、回测、MCP、worker、云采集器及前端关键交互的回归验证。 | Regression coverage for APIs, broker adapters, trade safety, strategies, backtests, MCP, workers, the cloud collector, and key frontend behavior. |
| `data/`、`assets/`、`docs/` 及根目录文件 | `data/` 是本地运行数据目录，真实账户和缓存不入库；`assets/` 存放图标；`docs/` 存放架构、研究和验收资料；依赖清单、贡献指南、许可证和第三方声明位于仓库根目录。 | `data/` holds local runtime data; real accounts and caches are not committed. `assets/` stores icons, `docs/` stores architecture, research, and acceptance records, and the repository root contains dependency manifests, contribution guidance, licenses, and third-party notices. |

Typical flow: local settings feed the API; the frontend, workers, and MCP tools call API or shared services; services route market-data and trading requests to public providers or broker adapters. QQQ cloud collection supplies read-only market data to the main application.

典型调用链：本机配置加载到 API；前端、worker 和 MCP 工具调用 API 或共享服务；服务层再将行情和交易请求交给公共数据源或券商适配器。QQQ 云采集器只向主应用提供只读行情数据。

## Documentation / 文档

See [docs/module-reference.md](docs/module-reference.md) for a detailed Chinese and English guide to the repository modules, their responsibilities, and how they work together. The existing feature matrix is in [docs/功能实现矩阵.md](docs/功能实现矩阵.md).

## Security and release checks

Before publishing changes, run:

    ./scripts/check-community-boundary.ps1 -Strict
    python -m pytest -q tests

The release check rejects excluded identity and commercial-service modules, local account data, installer artifacts, and detected credential values. It does not inspect Git history, so rotate any credential that may have been committed in an earlier revision.

See docs/community-pro-boundary.md and docs/community-hardening-checklist.md for the public repository scope and release checklist. Report security issues through the private contact channel listed in SECURITY.md.

## License

Copyright 2026 Multi-Trading contributors. Source code is released under Apache License 2.0; see LICENSE. Project names and logos remain subject to NOTICE and TRADEMARKS.md. Third-party software notices are in THIRD_PARTY_NOTICES.md.
