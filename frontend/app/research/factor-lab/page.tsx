import { FlaskConical, ShieldCheck } from "lucide-react";
import { FactorLabPanel } from "@/components/research/factor-lab-panel";
import { ModuleContextBar } from "@/components/ui/module-context-bar";
import { PageShell } from "@/components/ui/page-shell";
import { StatusBadge } from "@/components/ui/status-badge";

const researchLinks = [
  { href: "/research", label: "股票研究" },
  { href: "/research/factor-lab", label: "因子实验室", active: true },
  { href: "/backtest", label: "回测中心" },
  { href: "/tradingagents", label: "TradingAgents" },
  { href: "/agent-strategy-lab", label: "策略实验室" },
];

export default function FactorLabPage() {
  return (
    <PageShell>
      <ModuleContextBar title="研究与策略" links={researchLinks} />
      <header className="panel flex flex-wrap items-start justify-between gap-4 border-teal-400/20">
        <div className="flex min-w-0 items-start gap-3">
          <div className="mt-0.5 flex h-10 w-10 shrink-0 items-center justify-center rounded-md border border-teal-400/25 bg-teal-400/10 text-teal-200">
            <FlaskConical size={20} aria-hidden />
          </div>
          <div className="min-w-0">
            <h1 className="text-xl font-semibold text-white">因子实验室</h1>
            <p className="mt-1 text-sm text-slate-400">横截面因子筛选、样本外组合回测与目标仓位审阅</p>
          </div>
        </div>
        <StatusBadge tone="warning">
          <ShieldCheck size={13} aria-hidden />
          Shadow only
        </StatusBadge>
      </header>
      <FactorLabPanel />
    </PageShell>
  );
}
