"use client";

const MULTI_STRATEGY_VARIANT_OPTIONS = [
  { value: "morning_strangle_pro", label: "早盘宽跨 Pro" },
  { value: "opening_orb_retest_pro", label: "ORB 开盘区间回踩突破 Pro" },
  { value: "reaction_zone_pro", label: "反应区 Pro" },
  { value: "gamma_pro", label: "Gamma Pro" },
  { value: "morning_strangle", label: "早盘宽跨" },
  { value: "reaction_zone", label: "反应区" },
  { value: "gamma_scalping", label: "Gamma 剥头皮" },
  { value: "morning_double_strangle", label: "早盘双宽跨" },
  { value: "morning_directional", label: "早盘方向单" },
] as const;

const DEFAULT_MULTI_STRATEGY_VARIANTS = ["morning_strangle_pro", "reaction_zone_pro", "gamma_pro"];
const ALLOWED_MULTI_STRATEGY_VARIANTS = new Set<string>(MULTI_STRATEGY_VARIANT_OPTIONS.map((x) => x.value));

export const DEFAULT_MULTI_STRATEGY_VARIANTS_TEXT = DEFAULT_MULTI_STRATEGY_VARIANTS.join(",");

export function qqq0dteStrategyVariantLabel(value: unknown): string {
  const v = typeof value === "string" ? value.trim() : "";
  if (v === "oa_orb_credit_60m_0dte") return "Option Alpha 风格 ORB 60 分钟信用价差";
  return MULTI_STRATEGY_VARIANT_OPTIONS.find((x) => x.value === v)?.label || (v === "multi_strategy" ? "多策略优选" : v || "反应区");
}

export function parseMultiStrategyVariants(raw: string): string[] {
  const out: string[] = [];
  for (const part of String(raw || "").split(/[,，;；|、\s]+/)) {
    const value = part.trim().toLowerCase();
    if (!value || !ALLOWED_MULTI_STRATEGY_VARIANTS.has(value) || out.includes(value)) continue;
    out.push(value);
  }
  return out.length ? out : [...DEFAULT_MULTI_STRATEGY_VARIANTS];
}

type MultiStrategyVariantsControlProps = {
  value: string;
  onChange: (nextValue: string) => void;
  className?: string;
};

export function MultiStrategyVariantsControl({ value, onChange, className = "" }: MultiStrategyVariantsControlProps) {
  const variants = parseMultiStrategyVariants(value);
  const available = MULTI_STRATEGY_VARIANT_OPTIONS.filter((option) => !variants.includes(option.value));
  const commit = (next: string[]) => onChange(next.join(","));
  const move = (index: number, direction: -1 | 1) => {
    const nextIndex = index + direction;
    if (nextIndex < 0 || nextIndex >= variants.length) return;
    const next = [...variants];
    const [item] = next.splice(index, 1);
    if (!item) return;
    next.splice(nextIndex, 0, item);
    commit(next);
  };

  return (
    <div className={`space-y-2 ${className}`}>
      <div className="field-label">候选策略顺序</div>
      <div className="space-y-2 rounded-md border border-violet-500/25 bg-slate-950/35 p-2">
        {variants.map((variant, index) => (
          <div
            key={variant}
            className="flex min-h-9 flex-wrap items-center justify-between gap-2 rounded-md border border-slate-700/70 bg-slate-900/60 px-2 py-1.5"
          >
            <div className="flex min-w-0 items-center gap-2">
              <span className="inline-flex h-5 min-w-5 items-center justify-center rounded border border-violet-400/30 bg-violet-400/10 px-1 text-[11px] font-medium text-violet-100">
                {index + 1}
              </span>
              <span className="truncate text-sm text-slate-100">{qqq0dteStrategyVariantLabel(variant)}</span>
              <span className="truncate font-mono text-[11px] text-slate-500">{variant}</span>
            </div>
            <div className="flex shrink-0 items-center gap-1">
              <button
                type="button"
                className="btn-secondary px-2 py-1 text-[11px]"
                disabled={index === 0}
                onClick={() => move(index, -1)}
              >
                上移
              </button>
              <button
                type="button"
                className="btn-secondary px-2 py-1 text-[11px]"
                disabled={index === variants.length - 1}
                onClick={() => move(index, 1)}
              >
                下移
              </button>
              <button
                type="button"
                className="btn-secondary border-rose-500/35 px-2 py-1 text-[11px] text-rose-200"
                disabled={variants.length <= 1}
                onClick={() => commit(variants.filter((x) => x !== variant))}
              >
                移除
              </button>
            </div>
          </div>
        ))}
        <div className="flex flex-col gap-2 sm:flex-row">
          <select
            className="input-base min-w-0 flex-1 text-sm"
            value=""
            disabled={!available.length}
            onChange={(e) => {
              if (!e.target.value) return;
              commit([...variants, e.target.value]);
            }}
          >
            <option value="">{available.length ? "添加候选策略" : "已添加全部候选策略"}</option>
            {available.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn-secondary shrink-0 px-3 py-1.5 text-xs"
            onClick={() => commit([...DEFAULT_MULTI_STRATEGY_VARIANTS])}
          >
            恢复默认顺序
          </button>
        </div>
        <div className="break-all font-mono text-[11px] text-slate-500">multi_strategy_variants = {variants.join(",")}</div>
      </div>
    </div>
  );
}
