import type { FactorLabSnapshot } from "./factor-lab-types";

export function signalPlanIssue(snapshot: FactorLabSnapshot): string | null {
  const plan = snapshot.shadow_plan;
  const check = plan.data_check;
  if (!check || !["closed_cross_section_v1", "closed_cross_section_v2"].includes(check.version)) return "旧快照未经过完整日线检查，请重新运行实验后再发布或冻结组合。";
  if (plan.reason === "no_validated_factors") return "没有通过筛选且具有正权重的因子，当前无法生成目标计划。";
  if (plan.status !== "shadow_only" || check.status !== "ready") return "数据或候选数量不足，已暂停生成可发布目标；不会缩小股票池并自动提高剩余标的权重。";
  if (plan.target_positions.length !== snapshot.config.top_k) return "目标数量与本次实验的 Top K 不一致，请重新运行实验。";
  return null;
}

export function FactorSignalQuality({ snapshot, configuredTopK }: { snapshot: FactorLabSnapshot; configuredTopK: number }) {
  const check = snapshot.shadow_plan.data_check;
  const issue = signalPlanIssue(snapshot);
  const missing = Array.from(new Set([...(check?.missing_symbols || []), ...(check?.invalid_factor_symbols || [])]));
  return <div className={`mt-4 rounded-md border p-3 text-xs leading-relaxed ${issue ? "border-amber-400/25 text-amber-200" : "border-slate-700/70 text-slate-400"}`} aria-label="信号数据检查">
    <p>本次实验 Top K：{snapshot.config.top_k ?? "--"} · 计划标的：{snapshot.shadow_plan.target_positions.length}
      {check ? ` · 扫描：${check.scanned_count ?? check.universe_count} · 候选上限：${check.candidate_limit ?? "--"} · 有效：${check.available_count} · 信号日：${check.as_of}` : ""}</p>
    <p className="mt-1">日线按交易所收盘后 15 分钟确认，全部股票使用同一信号日；正权重因子的计算窗口必须完整。</p>
    {configuredTopK !== snapshot.config.top_k ? <p className="mt-1">左侧 Top K 已改为 {configuredTopK}，尚未应用到当前快照；需要重新运行实验。</p> : null}
    {issue ? <p role="alert" className="mt-1">{issue}</p> : null}
    {check?.liquidity_excluded_symbols?.length ? <p className="mt-1 break-words">已按信号日前可得的 20 日平均成交额筛选候选，未进入候选上限：{check.liquidity_excluded_symbols.join("、")}。</p> : null}
    {missing.length ? <p className="mt-1 break-words">候选中缺少当日日线、完整计算窗口或有效因子值：{missing.join("、")}。系统会从扫描池中继续回补；有效候选不足 Top K 时才会暂停。</p> : null}
  </div>;
}
