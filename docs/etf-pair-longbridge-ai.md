# ETF 配对：长桥 AI 评分

在「自动交易 → ETF 配对交易」填写一组 ETF，点击该组「长桥 AI 评分」。不需要先启用策略或 Worker。研究请求只包含这两个公开标的，不发送本地账户、仓位、订单或持仓成本。点击会使用长桥登录账户的 AI 服务及额度，可能在长桥侧留下研究会话。

- 基本面、市场情绪、流动性分别按持有该 ETF 的方向打 0–100 分。三项均有分数时才计算综合分（简单平均）。来源为 AI 引用，并非系统独立核验。不可用时不补分。
- 每个本地用户、市场和有序标的组合缓存 15 分钟；未缓存的请求最长等待 90 秒。只按需运行，不参与策略执行或历史回测。
- 安装支持 `longbridge --format json agent chat chatbot "..."` 的官方 Longbridge Terminal（本项目验证 CLI v0.31.2 命令格式）。在「系统设置 → 密钥配置 → LongbridgeAI 授权」点击「授权长桥 AI」，在官方页面确认后，设置页会自动刷新登录状态。也可用运行 API 的系统用户执行 `longbridge auth login`。账户需有 LongbridgeAI 访问权限。
- 可用 `ETF_PAIR_AI_CLI` 指定可执行文件的绝对路径；否则优先使用后端 Python 同目录的 `longbridge-pair-ai.exe`（Unix 为 `longbridge-pair-ai`），再查找 PATH 中的 `longbridge`。独立安装时请使用同一可执行文件登录。
- CLI 使用本机 OAuth 会话，不等于网页登录。设置 `ETF_PAIR_AI_OWNER_ID` 绑定该会话所属本地用户；缺省使用 `LOCAL_AGENT_OWNER_ID`。两者皆未设置时仅允许本机管理员/owner。环境配置更改后重启后端。
