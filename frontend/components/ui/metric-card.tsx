import type { ReactNode } from "react";

type MetricCardProps = {
  label: string;
  value: ReactNode;
  detail?: ReactNode;
  tone?: "default" | "cyan" | "emerald" | "amber" | "rose";
};

const toneClass = {
  default: "border-slate-700/70",
  cyan: "border-cyan-400/25",
  emerald: "border-emerald-400/25",
  amber: "border-amber-400/25",
  rose: "border-rose-400/25",
};

export function MetricCard({ label, value, detail, tone = "default" }: MetricCardProps) {
  return <div className={`metric-card min-w-0 border ${toneClass[tone]}`}><div className="field-label truncate">{label}</div><div className="mt-1 truncate text-xl font-semibold text-slate-100">{value}</div>{detail ? <div className="mt-1 truncate text-[11px] text-slate-500">{detail}</div> : null}</div>;
}
