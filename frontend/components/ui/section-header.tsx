import type { ReactNode } from "react";

type SectionHeaderProps = { title: string; description?: string; actions?: ReactNode };

export function SectionHeader({ title, description, actions }: SectionHeaderProps) {
  return <div className="flex flex-wrap items-start justify-between gap-3"><div className="min-w-0"><h2 className="section-title">{title}</h2>{description ? <p className="mt-1 text-xs leading-relaxed text-slate-500">{description}</p> : null}</div>{actions ? <div className="shrink-0">{actions}</div> : null}</div>;
}
