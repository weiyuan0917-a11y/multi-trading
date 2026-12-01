"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { localAgentGet } from "@/lib/local-agent-api";

type AccountItem = {
  account_id: string;
  broker_provider: string;
  is_default: boolean;
  status: string;
  manual_disconnected?: boolean;
  quote_ready?: boolean;
  trade_ready?: boolean;
};

type AccountsResponse = { default_account_id?: string | null; accounts?: AccountItem[] };
type SetupConfig = { values?: Record<string, string> };

function routeTitle(pathname: string | null) {
  const path = String(pathname || "");
  if (path.startsWith("/auto-trading/options-0dte")) return "QQQ 0DTE";
  if (path.startsWith("/auto-trading/options-1dte")) return "股票期权日内交易";
  if (path.startsWith("/auto-trading/options-swing")) return "股票期权中长线交易";
  if (path.startsWith("/auto-trading/stocks")) return "股票自动交易";
  if (path.startsWith("/auto-trading")) return "自动交易";
  if (path.startsWith("/dashboard")) return "总览";
  if (path.startsWith("/market")) return "市场分析";
  if (path.startsWith("/signals")) return "信号中心";
  if (path.startsWith("/backtest")) return "回测中心";
  if (path.startsWith("/research")) return "股票研究中心";
  if (path.startsWith("/tradingagents")) return "TradingAgents";
  if (path.startsWith("/strategy-plans")) return "期权策略中心";
  if (path.startsWith("/trade")) return "交易面板";
  if (path.startsWith("/options")) return "期权交易";
  if (path.startsWith("/notifications")) return "通知中心";
  if (path.startsWith("/setup")) return "系统设置";
  if (path.startsWith("/workflow")) return "全局工作流";
  return "控制台";
}

function Pill({ label, value, active }: { label: string; value: string; active: boolean }) {
  return (
    <div className="topbar-pill">
      <span className={`h-2 w-2 rounded-full ${active ? "bg-emerald-400" : "bg-slate-500"}`} />
      <span className="text-slate-500">{label}</span>
      <span className="max-w-[9rem] truncate text-slate-100">{value}</span>
    </div>
  );
}

export function TopBar() {
  const pathname = usePathname();
  const [accounts, setAccounts] = useState<AccountsResponse | null>(null);
  const [setupConfig, setSetupConfig] = useState<SetupConfig | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      const [accountResult, configResult] = await Promise.allSettled([
        localAgentGet<AccountsResponse>("/setup/accounts", { cacheTtlMs: 0, retries: 0 }),
        localAgentGet<SetupConfig>("/setup/config", { cacheTtlMs: 0, retries: 0 }),
      ]);
      if (cancelled) return;
      if (accountResult.status === "fulfilled") setAccounts(accountResult.value);
      if (configResult.status === "fulfilled") setSetupConfig(configResult.value);
    };
    void load();
    const timer = window.setInterval(() => void load(), 30000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  const account = (accounts?.accounts || []).find((item) => item.account_id === accounts?.default_account_id)
    || (accounts?.accounts || []).find((item) => item.is_default)
    || accounts?.accounts?.[0];
  const connected = Boolean(account && !account.manual_disconnected && account.quote_ready && account.trade_ready);
  const values = setupConfig?.values || {};
  const dryRun = String(values.live_trading_dry_run || values.trade_dry_run || "").toLowerCase() === "true";
  const disabled = String(values.live_trading_disabled || values.trade_kill_switch || "").toLowerCase() === "true";
  const mode = disabled ? "已禁用" : dryRun ? "模拟" : "交易配置";

  return (
    <header className="topbar">
      <div className="flex min-w-0 flex-1 items-center gap-3">
        <img src="/brand/multitrading-mark.svg" alt="" aria-hidden className="hidden h-9 w-9 shrink-0 md:block" />
        <div className="min-w-0">
          <div className="text-xs font-medium text-slate-500">MultiTrading</div>
          <div className="truncate text-base font-semibold text-slate-100">{routeTitle(pathname)}</div>
        </div>
      </div>
      <div className="hidden min-w-0 flex-1 items-center justify-center gap-2 xl:flex">
        <Pill label="券商" value={account?.broker_provider || "未配置"} active={connected} />
        <Pill label="账户" value={account?.account_id || "未选择"} active={connected} />
        <Pill label="交易模式" value={mode} active={connected && !disabled} />
      </div>
      <div className="flex items-center gap-2">
        <Link className="topbar-icon-btn" href="/notifications" aria-label="通知中心" title="通知中心">通知</Link>
        <Link className="topbar-icon-btn" href="/setup" aria-label="交易连接设置" title="交易连接设置">设置</Link>
      </div>
    </header>
  );
}
