# MultiTrading 多策略交易与研究平台

<p align="center">
  <img src="assets/windows/multitrading-logo-source.png" alt="MultiTrading logo" width="150" />
</p>

> **从行情数据 → 量化研究 → 策略回测 → 风险控制 → 券商执行，构建可在本机运行的交易工作站。**<br>
> **From market data → quantitative research → backtesting → risk controls → broker execution, in a workstation you run locally.**

MultiTrading 面向希望在自己的电脑或服务器上运行研究和交易工具的用户，提供行情采集、股票与期权研究、策略开发、回测、自动化交易、Web 工作站和 MCP 工具。可用功能取决于你配置的数据源、券商账户、适配器和对应 SDK。

MultiTrading is a self-hosted workstation for market-data collection, stock and options research, strategy development, backtesting, automated trading, a web interface, and MCP tools. Available features depend on your configured data providers, broker accounts, adapters, and their SDKs.

---

## 📥 Windows 一键下载安装

> **[⬇️ 下载 MultiTradingSetup-V2.0.1.exe（Windows x64）](https://github.com/weiyuan0917-a11y/multi-trading/releases/download/V2.0.1/MultiTradingSetup-V2.0.1.exe)**<br>
> [查看 V2.0.1 Release 页面](https://github.com/weiyuan0917-a11y/multi-trading/releases/tag/V2.0.1)
>
> - ✅ Windows x64 安装包，按向导即可完成安装。
> - ✅ 安装包已包含应用运行所需组件；普通用户无需另行安装 Python、Node.js 或 npm。
> - ✅ 首次启动时可按提示登录或注册；账号鉴权和订阅验证需要联网。
> - ✅ 安装后在应用设置中配置行情数据源和券商账户。

### 安装步骤

1. 从上方链接下载 `MultiTradingSetup-V2.0.1.exe`，双击运行并完成安装向导。
2. 从桌面快捷方式或 Windows 开始菜单启动 MultiTrading。
3. 首次使用时登录或注册账号，并确保设备可以访问账号与订阅服务。
4. 在应用设置中填写所需的数据源和券商配置。建议先连接模拟环境并确认权限，再启用实盘交易。

### Installation

1. Download `MultiTradingSetup-V2.0.1.exe` from the link above, open it, and follow the setup wizard.
2. Launch MultiTrading from the desktop shortcut or Windows Start menu.
3. Sign in or create an account on first use. Internet access is required for account authentication and subscription verification.
4. Configure your market-data providers and broker account in the application. Verify permissions in a simulated environment before enabling live trading.

---

## ✨ 核心功能 / Core Features

| 功能 | 中文说明 | English |
| --- | --- | --- |
| 行情与新闻 | 接入已配置的数据源，查看行情、历史数据和新闻；具体覆盖范围由服务商决定。 | View quotes, historical data, and news from configured providers. Coverage depends on each provider. |
| 股票与期权研究 | 提供研究工作流、期权分析、策略计划和 QQQ 相关研究工具。 | Research workflows for stocks and options, strategy plans, and QQQ-related analysis tools. |
| 策略与回测 | 构建和检查策略，运行回测；可用策略和数据范围取决于本地配置。 | Develop and inspect strategies, then run backtests. Strategy and data coverage depends on local configuration. |
| 自动化交易与风控 | 提供交易工作流、费用与风险控制、订单查询、审计及 worker 调度能力。 | Trading workflows with fee and risk controls, order queries, audit records, and worker scheduling. |
| 券商适配器 | 统一接入 Longbridge、Futu OpenD、Tiger、Fosun 与 uSmart；每个适配器的能力和权限各有差异。 | Shared integration for Longbridge, Futu OpenD, Tiger, Fosun, and uSmart. Capabilities and permissions vary by adapter. |
| Web 工作站与 MCP | 通过 Next.js 工作站和 MCP 工具访问研究、行情及交易相关功能。 | Access research, market-data, and trading features through the Next.js workstation and MCP tools. |
| QQQ 行情采集器 | 独立采集 QQQ 行情、历史 K 线及 0DTE 期权快照；该采集器只读取行情，不提交订单。 | A standalone collector for QQQ quotes, historical bars, and 0DTE option snapshots. It reads market data and does not submit orders. |


## 📅 财经预告滚动播报

控制台提供财经预告滚动条，集中展示未来 48 小时或未来一周内的重要可预见事件，包括宏观经济数据公布、央行活动和公司财报。支持美国、香港及全球市场范围，并可按个人持仓筛选相关事件。

事件来源包括 Longbridge 行情/资讯接口，以及纽约联储、美国经济分析局（BEA）、美联储、Nasdaq 和公司投资者关系日历。每条事件展示市场、预计时间、事件类别和来源状态；时间为来源提供的预告时间，来源延迟或暂不可用时会显示更新时间状态。

可在设置中开启持仓相关事件和声音提醒；声音提醒仅在启用后播放。财经预告 API：`GET /market/finance-calendar?scope=global&window=48h`，支持 `window=7d`，美国财报关注标的可通过 `CALENDAR_EARNINGS_SYMBOLS` 配置。

---

## 🗂️ 项目结构 / Project Structure

```text
api/                       FastAPI 应用与 HTTP 路由 / FastAPI app and HTTP routers
api/services/              业务服务 / Shared business services
api/brokers/               券商接口和适配器 / Broker interfaces and adapters
api/engine/                策略执行与风控 / Strategy execution and risk controls
frontend/                  Next.js Web 工作站 / Next.js web workstation
mcp_server/                MCP 服务及共用研究逻辑 / MCP servers and shared research logic
cloud/qqq_0dte_collector/  QQQ 只读行情采集器 / Read-only QQQ market-data collector
config/                    本机运行配置 / Local runtime configuration
scripts/                   启动、运维和发布检查 / Startup, operations, and release checks
tests/                     后端与前端回归验证 / Backend and frontend regression coverage
docs/                      架构、模块和功能文档 / Architecture, module, and feature documentation
assets/                    图标与品牌资源 / Icons and brand assets
```

---

## 🚀 本地开发 / Run from Source

源码开发环境需要 **Python 3.11+** 和 **Node.js**。在仓库根目录运行 API：

Source development requires **Python 3.11+** and **Node.js**. Start the API from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts\run_api.py
```

在另一个终端启动 Web 工作站：

Start the web workstation in a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

API 和 Web 界面默认使用本机回环地址。后端启动参数见 [`scripts/README.md`](scripts/README.md)，前端依赖与脚本见 [`frontend/package.json`](frontend/package.json)。

The API and web interface use local loopback addresses by default. See [`scripts/README.md`](scripts/README.md) for backend startup options and [`frontend/package.json`](frontend/package.json) for frontend dependencies and commands.

---

## ⚙️ 配置 / Configuration

复制 `.env.example` 为 `.env`，只填写当前数据源或集成所需的配置。示例文件不包含真实凭据；本机 `.env`、账户数据和运行状态不应提交到仓库。

Copy `.env.example` to `.env` and fill in only the settings required by your providers or integrations. The example contains no live credentials. Do not commit local `.env` files, account data, or runtime state.

券商密钥应保存在本机未跟踪配置或操作系统凭据存储中。启用券商连接前，请检查交易环境、账户权限和订单权限；先用模拟账户验证配置。实盘订单可能由正在运行的应用提交或取消，请将 API 保持在 localhost，除非部署环境已配置合适的网络访问控制。

Keep broker credentials in untracked local configuration or the operating system's secret store. Before connecting a broker, review its trading environment and account and order permissions; verify the setup with a simulated account first. The running application can submit or cancel live orders. Keep the API bound to localhost unless your deployment has appropriate network access controls.

---

## 🧩 模块说明 / Module Guide

下表概述主要目录的职责。更完整的模块边界、调用关系和协作方式见[中英文模块参考](docs/module-reference.md)。

The table summarizes the main module responsibilities. See the [Chinese and English module reference](docs/module-reference.md) for details about boundaries, call paths, and how the modules work together.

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

**典型调用链 / Typical flow:** 本机配置加载到 API；前端、worker 和 MCP 工具调用 API 或共享服务；服务层将行情和交易请求交给公共数据源或券商适配器。QQQ 云采集器向主应用提供只读行情数据。<br>
Local settings feed the API; the frontend, workers, and MCP tools call APIs or shared services; services route market-data and trading requests to providers or broker adapters. The QQQ cloud collector supplies read-only market data to the main application.

---

## 📚 文档 / Documentation

- [模块参考（中文 / English）](docs/module-reference.md)：模块职责、边界和协作关系。
- [功能实现矩阵](docs/功能实现矩阵.md)：功能范围及实现状态。
- [QQQ 0DTE 采集器运维指南](docs/qqq-0dte-collector-operations.md)：采集器运行与维护。
- [后端启动说明](scripts/README.md)：本地 API 启动选项。

---

## 🔐 安全与发布检查 / Security and Release Checks

发布公开代码前可运行：

Before publishing source changes, run:

```powershell
./scripts/check-community-boundary.ps1 -Strict
python -m pytest -q tests
```

发布检查会扫描受排除的身份与商业服务模块、本机账户数据、安装包产物及检测到的凭据值。它不检查 Git 历史；如果凭据曾在早期提交中出现，请立即轮换。

The release check scans for excluded identity and commercial-service modules, local account data, installer artifacts, and detected credential values. It does not inspect Git history; rotate any credential that may have appeared in an earlier commit.

更多范围和检查细节见 [`docs/community-pro-boundary.md`](docs/community-pro-boundary.md) 与 [`docs/community-hardening-checklist.md`](docs/community-hardening-checklist.md)。安全问题请通过 [`SECURITY.md`](SECURITY.md) 中列出的私密渠道报告。

See [`docs/community-pro-boundary.md`](docs/community-pro-boundary.md) and [`docs/community-hardening-checklist.md`](docs/community-hardening-checklist.md) for scope and release guidance. Report security issues through the private channel listed in [`SECURITY.md`](SECURITY.md).

---

## 📄 许可证 / License

Copyright 2026 Multi-Trading contributors. Source code is released under the Apache License 2.0; see [`LICENSE`](LICENSE). Project names and logos remain subject to [`NOTICE`](NOTICE) and [`TRADEMARKS.md`](TRADEMARKS.md). Third-party software notices are in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
