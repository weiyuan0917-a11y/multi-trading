"use client";

import { ResearchPanel } from "@/components/research/research-panel";
import { ShadowJournalCard } from "@/components/shadow-journal-card";
import { PageShell } from "@/components/ui/page-shell";
import { ModuleContextBar } from "@/components/ui/module-context-bar";

export default function ResearchPage() {
  return (
    <PageShell>
      <ModuleContextBar title="研究与策略" links={[{ href: "/research", label: "股票研究", active: true }, { href: "/research/factor-lab", label: "因子实验室" }, { href: "/backtest", label: "回测中心" }, { href: "/tradingagents", label: "TradingAgents" }, { href: "/agent-strategy-lab", label: "策略实验室" }]} />
      <div className="panel border-indigo-500/20 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-indigo-950/30">
        <h1 className="text-2xl font-bold tracking-tight text-white">股票研究中心</h1>
        <p className="mt-1 text-sm text-slate-300">
          Research、策略矩阵、ML 矩阵与 A/B 报告；参数与 Auto Trader 保存的配置一致。
        </p>
      </div>
      <ShadowJournalCard
        assetClass="stock"
        title="股票交易日志 / 影子账户分析"
        description="只分析股票成交记录；支持 CSV 历史导入，也支持只读读取当前券商股票订单。这里不启动 worker，也不会提交或撤销订单。"
      />
      <ResearchPanel />
    </PageShell>
  );
}
