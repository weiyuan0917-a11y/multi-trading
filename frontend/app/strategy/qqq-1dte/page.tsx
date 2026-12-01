"use client";

import Link from "next/link";
import { useState } from "react";
import { PageShell } from "@/components/ui/page-shell";
import { CollapsiblePanel } from "@/components/ui/collapsible-panel";
import { MetricCard } from "@/components/ui/metric-card";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import { Qqq0dteLiveAutoPanel, qqq0dteStrategyDisplayName } from "../qqq-0dte/live-auto-panel";

export default function Qqq1dteStrategyPage() {
  const [workerStrategyVariant, setWorkerStrategyVariant] = useState<string | null>(null);

  return (
    <PageShell>
      <div className="panel border-cyan-500/20 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-cyan-950/20">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="page-title">QQQ 1DTE 自动期权交易</h1>
            <p className="mt-1 max-w-3xl text-sm leading-relaxed text-slate-400">按股票池独立轮询行情和期权链，生成下一交易日到期合约的日内开平仓信号。</p>
          </div>
          <StatusBadge tone="info">expiry_offset_days: 1</StatusBadge>
        </div>
        <div className="mt-4 grid grid-cols-2 gap-2 md:grid-cols-4">
          <MetricCard label="默认标的" value="QQQ.US" tone="cyan" />
          <MetricCard label="合约类型" value="1DTE" detail="下一可交易到期日" />
          <MetricCard label="行情周期" value="1 分钟" detail="RTH 日内轮询" />
          <MetricCard
            label="实际策略"
            value={workerStrategyVariant ? qqq0dteStrategyDisplayName({ strategy_variant: workerStrategyVariant }) : "读取中…"}
            detail={workerStrategyVariant ? `Worker 已加载 · ${workerStrategyVariant}` : "正在读取 data/qqq_1dte/live_worker_config.json"}
            tone="emerald"
          />
        </div>
      </div>
      <CollapsiblePanel title="1DTE 使用说明" description="日常只需调整下方策略配置；回测和参数矩阵仍复用 0DTE 验证接口。" tone="default">
        <div className="space-y-2 text-sm leading-relaxed text-slate-400">
          <p>回测、参数矩阵、合约解析与快照仍使用 <Link className="text-cyan-400 underline-offset-2 hover:underline" href="/auto-trading/options-0dte">QQQ 0DTE 策略页</Link> 的同一套 API。</p>
          <p>默认按 <span className="font-mono text-slate-300">expiry_offset_days: 1</span> 解析下一可交易到期日，也可在实盘配置中填写固定 <span className="font-mono text-slate-300">expiry_date</span>。</p>
        </div>
      </CollapsiblePanel>
      <SectionHeader title="实盘 Worker" description="配置、启停、信号过滤和交易记录集中在下方工作台。" />
      <Qqq0dteLiveAutoPanel
        liveVariant="1dte"
        pageSymbol="QQQ.US"
        pageKline="1m"
        strategyConfig={null}
        onWorkerStrategyVariantChange={setWorkerStrategyVariant}
      />
    </PageShell>
  );
}
