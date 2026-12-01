const categories = {policy: "总统讲话与政策", fed: "美联储", company: "公司与管理层", conflict: "地缘冲突", instrument: "标的相关新闻"} as const;
const directions = {positive: "偏利好", negative: "偏利空", watch: "仅观察"} as const;
type Category = keyof typeof categories;
type Channel = {positive: number; negative: number; watch: number; vote: number | null};
const evidenceLabels = {none: "无方向依据", single: "仅单类信号", aligned: "多类同向", mixed: "利多利空并存"} as const;
type MajorEvent = {symbol?: string; category: keyof typeof categories; direction: keyof typeof directions; source: string; title: string; url: string; published_at: string; quote: string | null; reason: string};
export type MajorEvents = {scope?: {family: string; target: string; pair: string[]}; channels?: Record<Category, Channel>; evidence_state?: keyof typeof evidenceLabels; as_of: string; days: number; scanned: number; scored_categories: number; assessed: boolean; score: number | null; events: MajorEvent[]; unavailable: string[]; sources: string[]};

export function MajorEventsCard({data}: {data: MajorEvents}) {
  const {score, events, channels, evidence_state: state} = data;
  // Older archived panels only existed for the semiconductor pair.
  const scope = data.scope ?? {family: "semiconductor", target: "NYSE 半导体指数", pair: ["SOXL.US", "SOXS.US"]};
  const observe = scope.family === "unmapped";
  const active = channels ? (Object.keys(channels) as Category[]).filter(k => channels[k].vote != null) : [];
  const positive = score != null && score > 50, negative = score != null && score < 50;
  const lean = positive ? "偏利好" : negative ? "偏利空" : "正负票抵消";
  return <section aria-label="重大事件影响" className="mt-3 min-w-0 space-y-2 rounded-lg border border-slate-800 p-3 text-xs">
    <div className="flex flex-wrap items-baseline justify-between gap-2"><h3 className="text-sm font-semibold">重大事件影响</h3><strong className="text-cyan-200">{score == null ? "暂不评分" : `${score} / 100 · ${lean}`}{score != null && state && `（${evidenceLabels[state]}）`}</strong></div>
    {state === "single" && active.length === 1 && <p className="text-amber-200">只有「{categories[active[0]]}」参与计分，其他类别没有方向依据。</p>}
    {state === "mixed" && <p className="text-amber-200">样本中同时有利好和利空事件。净分反映类别票数，不表示风险已消失。</p>}
    <p className="text-slate-300">{scope.pair.join(" / ")} · {scope.target} · 近 {data.days} 天取得 {data.scanned} 条样本。{observe ? "未确认共同基准，只观察各 ETF 相关事件，不合并评分。" : `评估该标的未来 1–5 个交易日的方向，不是两只 ETF 各自的收益预测。${data.scored_categories}/${channels ? Object.keys(channels).length : 4} 类有方向依据。`}</p>
    {data.unavailable.length > 0 && <p className="text-amber-200">未取得条目的来源：{data.unavailable.join("、")}。不代表期间没有事件。</p>}
    {!observe && score == null && <p className="text-amber-200">{!data.scanned ? "没有取得窗口内的有效条目。" : !data.assessed ? "AI 未返回可用的事件分析。" : "本次样本没有足以判断方向的事件。"}不以 50 分代替缺失。</p>}
    {channels && !observe && <details><summary className="cursor-pointer text-slate-300">查看各类事件如何投票</summary><ul className="my-2 space-y-1">
      {(Object.entries(channels) as [Category, Channel][]).map(([k,c]) => <li key={k}><strong>{categories[k]}</strong>：{c.vote == null ? (c.watch ? "仅观察，不投票" : "无计分依据") : c.vote > 0 ? "+1 票" : c.vote < 0 ? "−1 票" : "0 票（类内分歧）"}{(c.positive + c.negative + c.watch > 0) && <span className="ml-2 text-slate-400">利好 {c.positive} · 利空 {c.negative} · 观察 {c.watch}</span>}</li>)}
    </ul></details>}
    {events.length > 0 && <ul className="divide-y divide-slate-800">{events.map(e=><li key={e.url} className="space-y-1 py-2">
      <p><strong>{categories[e.category]}{e.symbol ? ` · ${e.symbol}` : ""} · {directions[e.direction]}</strong> · <a href={e.url} target="_blank" rel="noreferrer" className="break-words text-cyan-300 underline">{e.title}</a></p>
      <p>{e.reason}</p><p className="text-slate-400">{e.source} · {new Date(e.published_at).toLocaleString()}（本地时间）</p>
      {e.quote && <details><summary className="cursor-pointer text-slate-400">核对原文摘录</summary><blockquote className="my-1 border-l border-slate-700 pl-2">{e.quote}</blockquote></details>}
    </li>)}</ul>}
    <details className="text-slate-400"><summary className="cursor-pointer">来源与计分规则</summary><p className="my-1">跟踪：{data.sources.join("、")}。每个订阅最多取 4 条，不是全市场实时快讯。</p>{!observe && <p>每类一票：偏利好 +1、偏利空 −1、同类正负并存 0，仅观察不投票。分数 = 50 + 25 × 有依据类别的平均票值。这是样本内的方向指标；类别同向不等于预测更准，分数不是胜率或 ETF 预期收益。</p>}</details>
  </section>;
}