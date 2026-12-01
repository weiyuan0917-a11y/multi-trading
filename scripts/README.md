# 本地启动与维护脚本

从仓库根目录运行。API 默认只监听本机 `127.0.0.1:8010`；前端使用本地开发服务器。

| 用途 | Windows PowerShell | macOS / Linux |
| --- | --- | --- |
| 启动 API | `./scripts/start-api.ps1` | `./scripts/start-api.sh` |
| 开发模式 API | `./scripts/start-api.ps1 -Dev` | `./scripts/start-api.sh --dev` |
| 启动前端 | `./scripts/start-frontend.ps1` | `./scripts/start-frontend.sh` |

也可以运行 `python scripts/run_api.py`。启动参数由 `backend_uvicorn_spec.py` 统一管理。日志写入已被 Git 忽略的 `logs/` 目录。不要将 API 端口直接暴露到不可信网络；需要远程访问时，使用你管理的安全网络和访问控制。

## 可选维护工具

- `scripts/verify-local.ps1`：运行本地项目检查。
- `python diagnose_mcp.py`：检查 MCP 服务配置。
- `scripts/register_qqq_0dte_quote_collector_task.ps1`：可选的 Windows 计划任务注册入口。先查看脚本帮助并使用 `-WhatIf` 预览；运行时必须显式提供本机 owner ID。任务配置、券商会话和生成的数据留在本机。
- `python -m scripts.option_strategy_real_preflight --owner <local-owner-id> --output output/preflight.json`：只读本地策略数据预检。
- `python -m scripts.option_strategy_broker_preflight --owner <local-owner-id> --probe --output output/broker-preflight.json`：可选的只读券商连接预检，不提交订单。
- `scripts/check-community-boundary.ps1 -Strict`：发布前扫描排除路径、个人运行数据、构建产物和密钥样式值。

不要把 `.env`、账户注册表、券商凭据、运行状态、订单日志或真实账户数据提交到仓库。使用 `.env.example` 了解所需变量，并在本机创建私有配置。
