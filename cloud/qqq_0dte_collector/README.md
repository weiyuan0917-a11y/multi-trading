# QQQ 0DTE Cloud Collector

独立、只读的 QQQ / QQQ 0DTE 行情采集网关。它只创建 Longbridge `QuoteContext`，不创建 `TradeContext`，不提交订单，也不需要交易权限。

## EC2 部署目录

默认部署到：

```bash
/home/ubuntu/multitrading-collector
```

## 手动配置凭据

在 EC2 上编辑：

```bash
nano ~/multitrading-collector/.env
```

填入行情权限所需的 Longbridge/LongPort 配置：

```bash
LONGPORT_APP_KEY=...
LONGPORT_APP_SECRET=...
LONGPORT_ACCESS_TOKEN=...
```

期权采集默认关闭。确认权限和基础行情通了以后再开启：

```env
COLLECTOR_ENABLE_OPTIONS=1
COLLECTOR_OPTION_POLL_SECONDS=15
COLLECTOR_OPTION_COLLECT_START_HHMM_ET=09:25
COLLECTOR_OPTION_COLLECT_END_HHMM_ET=16:05
COLLECTOR_OPTION_STRIKE_WINDOW=12
```

`COLLECTOR_OPTION_STRIKE_WINDOW=12` 表示每轮围绕 QQQ 现价选择 12 个最近行权价，并采集对应 Call/Put，最多约 24 个 0DTE 合约。

## 启动

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now multitrading-qqq-collector
sudo systemctl status multitrading-qqq-collector --no-pager
```

## 推荐：HTTPS 数据访问（不依赖 VPN / SSH 隧道）

采集器始终只监听云端 `127.0.0.1:8011`。通过 Caddy 在公网 `443` 提供 HTTPS，Caddy 再反代到本机采集器。

1. 在域名 DNS 中添加一条 A 记录，指向 EC2 的 Elastic IP。没有正式域名时，可临时使用 `<Elastic-IP>.sslip.io`。
2. 在云端 `.env` 生成并设置长随机令牌：`COLLECTOR_READ_TOKEN=...`，然后重启采集器。
3. 在 EC2 安全组中仅开放 TCP `80` 和 `443`；不要开放 `8011`。
4. 在 EC2 执行：

```bash
cd ~/multitrading-collector
./setup_public_https.sh collector.example.com
```

5. 本地开发端 `.env` 配置同一令牌和 HTTPS 地址：

```env
QQQ_CLOUD_COLLECTOR_BASE_URL=https://collector.example.com
QQQ_CLOUD_COLLECTOR_READ_TOKEN=与云端_COLLECTOR_READ_TOKEN_完全相同
```

验证：

```powershell
curl.exe -H "X-Api-Key: <令牌>" https://collector.example.com/health
```

## 推荐：AWS Systems Manager 运维

SSM 用于进入服务器和执行维护命令，不需要公网 SSH 或 VPN。先安装并登录 AWS CLI，然后在本机执行：

```powershell
.\cloud\qqq_0dte_collector\setup_ssm_iam.ps1 -InstanceId i-你的实例ID -Region ap-southeast-1
```

随后在 AWS 控制台的 **Systems Manager -> Fleet Manager / Session Manager** 打开会话，并首次执行：

```bash
cd ~/multitrading-collector
./bootstrap_ssm.sh
```

实例显示为 SSM Managed node 后，关闭 EC2 安全组的公网 TCP `22` 入站规则。SSH 密钥和 22 端口仅保留为应急恢复手段。

## 应急：本机通过 SSH 隧道访问

先在 Windows PowerShell 开隧道：

```powershell
ssh -i D:\AWS\multitrading-qqq-collector.pem -N -L 8011:127.0.0.1:8011 ubuntu@54.151.136.106
```

然后本机访问：

```powershell
curl http://127.0.0.1:8011/health
curl "http://127.0.0.1:8011/internal/longport/quote?symbol=QQQ.US"
curl "http://127.0.0.1:8011/internal/longport/history-bars?symbol=QQQ.US&days=60&kline=1m"
```

`1m` 历史 K 线会自动按日期分段拉取、合并去重，避免单次 Longbridge 请求只返回约 1000 根分钟线。可用 `COLLECTOR_HISTORY_CHUNK_DAYS` 调整分段天数，默认 `0` 表示自动。

后台循环默认只维护 3 天 `1m` 短窗口缓存：

```env
COLLECTOR_BACKGROUND_HISTORY_DAYS=3
COLLECTOR_BACKGROUND_HISTORY_KLINE=1m
```

60/180 天长窗口仍可通过 `/internal/longport/history-bars` 或 `/collector/fetch` 按需拉取，但不会在后台每分钟自动刷新，避免大量分段请求触发 Longbridge 限频。

长窗口 `1m` 缓存默认至少 30 分钟才会在按需请求时刷新一次，可用 `COLLECTOR_LONG_HISTORY_REFRESH_SECONDS` 调整。

## QQQ 0DTE 期权采集

开启 `COLLECTOR_ENABLE_OPTIONS=1` 后，服务会启动独立期权轮询线程，不再被 QQQ 长窗口历史 K 线补缓存阻塞。

期权采集链路：

1. 获取 QQQ 实时报价。
2. 选择美东当天到期的 QQQ 期权链。
3. 按现价附近的行权价窗口选取 Call/Put。
4. 每轮写入快照 JSONL。
5. 同时聚合每个期权合约的 1 分钟 K 线。

主要输出文件：

```text
data/option_symbols/<expiry>__QQQ_US__0dte.json
data/option_quotes/<expiry>__QQQ_US__0dte_quotes.jsonl
data/option_klines/<expiry>__QQQ_US__0dte__1m.json
```

手动触发一次期权快照：

```powershell
curl -X POST "http://127.0.0.1:8011/collector/options/snapshot?symbol=QQQ.US"
```

查看最新 0DTE 期权报价：

```powershell
curl "http://127.0.0.1:8011/collector/options/latest?symbol=QQQ.US"
```

查看期权合约列表和每个合约最新 1m K 线摘要：

```powershell
curl "http://127.0.0.1:8011/collector/options/klines?symbol=QQQ.US"
```

查看某个期权合约的 1m K 线：

```powershell
curl "http://127.0.0.1:8011/collector/options/klines?symbol=QQQ.US&option_symbol=QQQ260609C720000.US"
```

主项目后续可配置：

```env
LONGPORT_GATEWAY_BASE_URL=http://127.0.0.1:8011
```
