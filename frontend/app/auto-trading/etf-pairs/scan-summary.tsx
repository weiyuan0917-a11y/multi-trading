type PairMap = Record<string, Record<string, unknown>>;
type Runtime = { state?: string; trades_today?: number; last_score_long?: number; last_score_short?: number };
type LegScore = {history_bar_closed_at?: string; history_reused?: boolean; symbol?: string; strategy?: string; total_return_pct?: number; est_cost_pct?: number; max_drawdown_pct?: number; sharpe_ratio?: number; score_components?: {net_return?: number; drawdown?: number; sharpe?: number}; composite_score?: number; base_score?: number; final_score?: number; entry_signal?: boolean};
type ScoreTrace = {long?: LegScore; short?: LegScore; min_score?: number; min_score_gap?: number; neutral_band?: number; required_bars?: number; backtest_days?: number; kline?: string};
type ShadowTrace = {
  status: string; direction?: string; session?: string; symbol?: string; proxy?: string;
  direction_end?: string; entry_end?: string; proxy_close?: number; ma20?: number; ma60?: number;
  close?: number; previous_high?: number; entry_ma20?: number; comparison?: string; record?: string;
};
type OrderIssue = {key:string;symbol:string;oid?:string;error:string;last_ok?:string};
const checkError:Record<string,string> = {lookup_inconclusive:'未找到唯一匹配订单',identity_mismatch:'订单标的、方向或身份不一致',quantity_mismatch:'回报数量不一致',fill_unverified:'成交明细未核实',order_lookup_failed:'订单或成交明细查询失败'};
const inventoryStage:Record<string,string> = {today_orders:'当日委托查询',history_orders:'历史活动委托查询',positions:'持仓查询',order_data:'委托数据解析',inventory_shape:'回报格式检查',account_context:'账户连接或上下文'};
const stopEnd:Record<string,string> = {not_submitted:'未提交',filled:'已成交',canceled:'已撤销',cancelled:'已撤销',partialwithdrawal:'部分成交后撤销',rejected:'已拒绝',expired:'已过期'};
type StopTrace = {symbol:string; trigger:string; stop_state:string; done:number; cancelling:number; error?:string};
type Decision = {pair_symbols?: {long: string; short: string}; stop_notice?:string;recovery?: {inventory_error?:string;inventory_stage?:string;inventory_error_code?:string;last_inventory_ok?:string;issues?:OrderIssue[];stop?:StopTrace;exit_only?: boolean; checked_at?: string; pending?: boolean; positions?: Record<string,{quantity:number;account_quantity?:number;available_quantity?:number;open_sell_quantity?:number;opened_at?:string}>}; decision_at?: string; controller_reason?: string; entry_strategy?: string; exit_strategy?: string; action?: string; held_symbol?: string; mtf_entry?: ShadowTrace; mtf_shadow?: ShadowTrace; score_details?: ScoreTrace; score_gap?: number; guards?: {market_time?: string; confirmation?: {side?: string; bars?: number; required?: number}}; pair_id?: string; reason?: string; result?: string; state?: string; score_long?: number; score_short?: number; errors?: {long?: string; short?: string}};
type Scan = {dry_run_mode?: boolean; scan_time?: string; scan_duration_ms?: number; scan_round_market?: string; scan_round_in_day?: number; created_signals?: number; skipped?: unknown; ok?: boolean; reason?: string; pair_trading?: {pair_count?: number; execution_mode?: string; runtime?: Record<string, Runtime>; states?: Record<string,string>}; decision_log?: Decision[]};
const modes: Record<string,string> = {shadow:'影子观察（不下单）',paper:'模拟交易',manual:'人工确认',small_auto:'小额自动'};
const markets: Record<string,string> = {us:'美股',hk:'港股',cn:'A 股'};
const states: Record<string,string> = {flat:'空仓',long_leg:'持有多头 ETF',short_leg:'持有反向 ETF',kill_switch:'风控暂停',error:'状态异常'};
export const modeLabel=(v?:string)=>modes[v ?? ''] ?? '执行模式未知';
export const marketLabel=(v?:string)=>markets[v?.toLowerCase() ?? ''] ?? '市场未知';
export const stateLabel=(v?:string)=>states[v ?? ''] ?? '持仓状态未知';
export function pairName(id:string|undefined,pairs:PairMap){const p=id ? pairs[id] : undefined;return p?.long_symbol && p?.short_symbol ? `${p.long_symbol} / ${p.short_symbol}` : id ? `配对 ${id}` : '本轮整体检查';}
// Controller snapshots can retain removed pair IDs. A position belongs to the
// pair and symbols that were actually checked in this worker scan.
export function PairPositions({ pairs, scan }: { pairs: PairMap; scan?: Scan }) {
  const decisions = Array.isArray(scan?.decision_log) ? scan.decision_log : [];
  const unavailable = scan?.ok === false || scan?.skipped === true || decisions.some(
    row => !row.pair_id && row.reason?.startsWith('positions_unavailable')
  );
  const mode = scan?.pair_trading?.execution_mode;
  const simulated = mode === 'paper' || (mode === 'small_auto' && scan?.dry_run_mode === true);
  const entries = Object.entries(pairs);
  return <section className="panel space-y-3 p-5">
    <h2 className="text-lg font-semibold">配对持仓状态</h2>
    {scan?.scan_time && <p className="text-xs text-slate-400">最近扫描 · {timeLabel(scan.scan_time)}（本地时间）</p>}
    {entries.length === 0 && <p className="text-sm text-slate-400">当前没有已配置的配对。</p>}
    {entries.map(([id, pair]) => {
      const row = decisions.find(item => item.pair_id === id);
      const long = pair.long_symbol ?? pair.long;
      const short = pair.short_symbol ?? pair.short;
      const matched = typeof long === 'string' && typeof short === 'string' &&
        (row?.pair_symbols ? row.pair_symbols.long === long && row.pair_symbols.short === short :
          row?.score_details?.long?.symbol === long && row?.score_details?.short?.symbol === short);
      let position = '待核对';
      if (!unavailable && matched && row && !row.reason?.startsWith('positions_unavailable') && !row.recovery?.inventory_error) {
        if (row.reason === 'pair_order_unconfirmed') position = '委托待核对';
        else if (row.held_symbol === long || row.held_symbol === short) position = `持有 ${row.held_symbol}`;
        else if (row.state === 'flat' && !row.held_symbol) position = '空仓';
      }
      return <div key={id} className="flex justify-between gap-3 border-b border-slate-800 pb-2 text-sm">
        <span className="text-slate-300">{String(long || '待配置')} / {String(short || '待配置')}</span>
        <span className={position.endsWith('待核对') ? 'text-amber-300' : 'text-cyan-200'}>{simulated && !position.endsWith('待核对') ? `模拟 · ${position}` : position}</span>
      </div>;
    })}
  </section>;
}
const reasons: Record<string,string> = {
  pair_order_unconfirmed:'正在核对券商订单与成交，已暂停此配对的新委托。', pair_active_order:'券商仍有活动委托，等待订单终态。',
  pair_position_mismatch:'成交记录与券商持仓或可用数量不一致，请核对后再交易。',pair_external_position:'账户有同代码持仓，缺少对应的配对成交记录，请人工核对。',pair_exit_only:'配对已移除，仅管理原持仓。',
  mtf_unsupported:'此策略仅支持 SOXL / SOXS 或 TQQQ / SQQQ，当前配对不开仓。', mtf_no_entry:'双周期顺势突破尚无有效入场信号。', mtf_stale:'候选信号与当前已收盘 K 线或标的不匹配，已跳过。',
  mtf_confirmation:'突破已出现，等待更多连续收盘的 5 分钟 K 线确认。', mtf_breakout:'方向、突破及确认均已满足。', 'pair_trading:mtf_breakout':'方向、突破及确认均已满足。',
  mtf_already_used:'同一根 5 分钟 K 线已处理，不重复发信号。', mtf_claim_unavailable:'无法安全确认是否已处理该信号，已阻止提交。',
  score_threshold_not_met:'未开仓：领先一方的得分或领先分差未达到开仓门槛。',strong_lead_gap_not_met:'未开仓：两边分差未达到强势领先策略的要求。',neutral_band:'未开仓：两边得分接近，没有明确方向。',confirmation_pending:'暂不开仓：等待后续扫描确认同一方向。',long_score_leads:'多头 ETF 满足策略开仓条件。',short_score_leads:'反向 ETF 满足策略开仓条件。',before_session_start:'尚未到允许开仓的时段。',session_end_no_new_entry:'已过本轮允许开仓的时段。',new_entries_stopped:'已到停止开新仓时间。',holding_leg:'继续持有当前 ETF。',cooldown:'仍在冷却期，暂不开仓。',pair_disabled:'此配对未启用。',etf_pair_strategy_disabled:'配对策略未启用。',etf_pair_strategy_disabled_or_empty:'配对策略未启用，或没有可扫描的配对。',etf_pair_dedicated_worker_required:'请使用独立配对后台任务扫描。',scan_already_in_progress:'上一轮扫描仍在进行，本轮跳过。',max_trades_per_day:'已到每日交易次数上限。',pair_daily_loss_limit:'已触发配对当日亏损上限。',force_flat_session_end:'已到策略规定的平仓时间。',exit_confirmation_pending:'等待平仓信号确认。',hard_stop:'触发止损条件。',take_profit:'触发止盈条件。',time_stop:'已到最长持仓时间。',one_leg_invariant_violation:'同时检测到两边持仓，已暂停交易。',position_value_limit_or_price_unavailable:'仓位额度不足或价格不可用。',ml_filter_block:'信号未通过模型过滤。',missing_strategy_row:'缺少策略数据。',zero_quantity:'可交易数量为零。',scan_failed:'扫描失败，请检查后台状态。',
};
export function reasonLabel(code?:string){
  if(!code) return '本轮未提供具体原因。';
  if(reasons[code]) return reasons[code];
  const quote=/^quote_guard:(?:(long|short)_)?(missing_price|stale|wide_spread)$/.exec(code);
  if(quote) return `${quote[1]==='long'?'多头 ETF':quote[1]==='short'?'反向 ETF':'持仓 ETF'}${({missing_price:'缺少有效价格',stale:'报价已过期',wide_spread:'买卖价差过大'} as Record<string,string>)[quote[2]]}，本轮不交易。`;
  if(code === 'pair_stop_wait_terminal') return '等待券商确认止损单终态，未另行提交卖单。';
  if(code === 'pair_stop_exit_resume') return '已核实止损单终态，继续按剩余持仓平仓。';
  if(code.startsWith('positions_unavailable:')) return '无法确认账户持仓，已暂停交易。';
  if(code.startsWith('opposite_signal_switch_pending:')) return '出现反向信号，策略要求先平仓再考虑换向。';
  if(code.startsWith('guard_block:')) return '未通过交易风控检查。';
  if(/^(pair_exception|signal_exception):/.test(code)) return '处理配对或交易信号时发生异常。';
  return /[\u4e00-\u9fff]/.test(code) ? code : '后台返回了未翻译的原因，请查看原始记录。';
}
const results:Record<string,string>={shadow_only:'影子观察，不下单',held:'维持持仓',skipped:'未执行交易',blocked:'已拦截',pending:'等待处理',simulated:'模拟执行',executed:'已执行',filled:'已成交',submitted:'已提交，未确认成交',failed:'执行失败',submission_unknown:'提交状态待核实',kill:'风控暂停'};
const score=(v:unknown,err?:string)=>!err && typeof v==='number' && Number.isFinite(v) ? v.toFixed(2) : '资料不足';
function timeLabel(v?:string){const date=v?new Date(v):null;return date && Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN',{hour12:false}) : '未提供';}
const finite = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n);
const num = (n: unknown, digits = 2, suffix = '') => finite(n) ? `${n.toFixed(digits)}${suffix}` : '—';
const points = (n: unknown) => finite(n) ? `${n > 0 ? '+' : ''}${num(n)}` : '—';

const shadowStatus: Record<string, string> = {
  triggered:'已出现突破候选', no_breakout:'方向已确定，尚未突破', neutral:'方向不明确，本轮不选 ETF',
  direction_missing:'方向数据不足：需要 60 根有效 K 线，且最近一根已在当前时段收盘。',
  entry_missing:'入场数据不足：需要 20 根有效 K 线，且最近两根已连续收盘。',
  outside:'双周期顺势突破仅支持盘前和盘中，本轮跳过。', unsupported:'此配对不支持该策略。', source_unavailable:'本轮无法取得策略所需行情。',
};
const shadowCompare: Record<string, string> = {shadow_only:'仅影子策略给出入场候选', same:'与原策略开仓方向一致', opposite:'与原策略开仓方向相反', original_unknown:'原策略方向不可比较'};
function etClock(value: string) {
  const t = new Date(value);
  return Number.isNaN(t.getTime()) ? '—' : t.toLocaleTimeString('zh-CN', {timeZone:'America/New_York',hour:'2-digit',minute:'2-digit',hour12:false});
}
// Use evidence from this decision, never the browser clock or today's form settings.
function outsideSessionLabel(d: Decision, active: boolean) {
  const time = [d.guards?.market_time, d.decision_at].find((v): v is string =>
    typeof v === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/i.test(v) && Number.isFinite(Date.parse(v)));
  const clock = time ? `当前美东 ${etClock(time)}` : '';
  const reason = d.controller_reason ?? d.reason;
  // mtf_no_entry is reached only after the entry-window guards have passed.
  const window = active && reason === 'mtf_no_entry' ? '仍在配置的开仓窗口内'
    : reason === 'before_session_start' ? '尚未到配置的开仓时间'
    : reason === 'new_entries_stopped' || reason === 'session_end_no_new_entry' ? '已到停止新开仓时间' : '';
  const prefix = [clock, window].filter(Boolean).join('，');
  const weekend = time && ['Sat', 'Sun'].includes(new Intl.DateTimeFormat('en-US', {timeZone:'America/New_York', weekday:'short'}).format(new Date(time)));
  const detail = weekend ? '美东周末，双周期顺势突破不判断入场。' : active ? shadowStatus.outside : '双周期顺势突破仅支持盘前和盘中，本轮跳过影子观察。';
  return prefix ? `${prefix}；${detail}` : detail;
}
function ShadowPanel({s, decision, active = false, confirmation}: {s: ShadowTrace; decision: Decision; active?: boolean; confirmation?: NonNullable<Decision['guards']>['confirmation']}) {
  const session = s.session === 'premarket' ? '美东盘前' : s.session === 'regular' ? '美东常规时段' : '';
  return <section className="mt-2 space-y-1 rounded border border-slate-700 p-2 text-sm" aria-label={active ? "双周期顺势突破" : "多周期影子观察"}>
    <p className="font-semibold">{active ? "双周期顺势突破" : "15 分钟定方向 · 5 分钟找入场"} <span className="text-xs text-slate-400">{active ? "当前开仓策略 · 15 分钟方向 / 5 分钟突破" : "影子观察，不下单"}</span></p>
    <p>{s.status === 'outside' ? outsideSessionLabel(decision, active) : `${session ? `${session} · ` : ''}${shadowStatus[s.status] ?? '暂无观察结果'}`}</p>
    {s.direction_end && <p>{s.proxy} · {etClock(s.direction_end)} 美东收盘 {num(s.proxy_close)}，MA20 {num(s.ma20)}，MA60 {num(s.ma60)}。{s.symbol ? `观察 ${s.symbol}` : '不选方向'}</p>}
    {s.entry_end && <p>{s.symbol} · {etClock(s.entry_end)} 美东收盘 {num(s.close)}；突破要求：收盘同时高于前高 {num(s.previous_high)} 和 MA20 {num(s.entry_ma20)}。</p>}
    {s.comparison && <p className="text-cyan-200">{shadowCompare[s.comparison] ?? '未比较'}{s.record === 'new' ? ' · 首次记录' : s.record === 'existing' ? ' · 同一根 K 线已记录' : s.record === 'unavailable' ? ' · 记录保存失败' : ''}</p>}
    {active && confirmation && <p>同向突破确认：{confirmation.bars} / {confirmation.required} 根已收盘 5 分钟 K 线</p>}
    <p className="text-xs text-slate-400">{active ? '不使用历史回测分；是否提交仍取决于开仓时段、风控及执行模式。' : '不加减入场分，不拦截原策略。出现候选不代表通过开仓时段或风控。'}</p>
  </section>;
}
function EntryBreakdown({d, purpose = 'entry'}: {d: Decision; purpose?: 'entry' | 'exit'}) {
  const t = d.score_details, c = d.guards?.confirmation;
  const validGap = !d.errors?.long && !d.errors?.short && finite(d.score_gap);
  const reversalExitEnabled = d.exit_strategy !== 'risk_only';
  return <>
    {c && <p>方向确认：{c.side === 'short' ? '反向' : c.side === 'long' ? '多头' : '方向未知'} {c.bars} / {c.required} 次</p>}
    <details className="rounded border border-slate-700 px-3 py-2 text-sm">
      <summary className="cursor-pointer font-semibold text-cyan-200">{purpose === 'exit' ? '持仓反向退出参考' : '入场评分明细'}{t?.kline && <span className="ml-2 font-normal">本轮策略 K 线 {t.kline}</span>}</summary>
      {!t ? <p className="mt-2 text-slate-400">本轮记录未保存评分明细。可在下一次完成评分后查看。</p> : <>
        <p className="mt-2 text-slate-300">{purpose === 'exit' ? '反向分差' : '实际分差'} {validGap ? num(d.score_gap, 4) : '资料不足'} · 要求 ≥ {num(t.min_score_gap)} · 单腿最低分 {num(t.min_score)}</p>
        <p className="mt-2 text-slate-400">每条腿各选回测综合分最高的策略。回测窗口 {t.backtest_days ?? '—'} 天，K 线周期 {t.kline ?? '—'}；长桥和 DeepSeek 的研究分不计入此公式。{purpose === 'exit' && (reversalExitEnabled ? ' 这不是双周期开仓规则；仅作为信号反转平仓的参考分。' : ' 当前退出规则为纯风控，这些分数不触发反向平仓。')}</p>
        {(['long','short'] as const).map(side => {
          const l=t[side];
          return <section key={side} className="mt-3 space-y-1 border-t border-slate-800 pt-2 tabular-nums">
            <h4 className="font-semibold">{side==='long'?'多头':'反向'} · {l?.symbol ?? '—'}</h4>
            {d.errors?.[side] || !l || !finite(l.final_score) ? <p>资料不足，本轮没有可解释的有效评分。</p> : <>
              <p>{purpose === 'exit' ? '退出参考策略' : '入选策略'}：{l.strategy ?? '—'}</p>
              {l.history_bar_closed_at && <p className="text-slate-400">历史评分{l.history_reused ? '已复用' : '本轮重算'} · K 线收盘 {timeLabel(l.history_bar_closed_at)}（本地时间）</p>}
              <p>净收益贡献 {points(l.score_components?.net_return)} 分（回测收益 {num(l.total_return_pct,2,'%')}，估算成本 {num(l.est_cost_pct,2,'%')}）</p>
              <p>回撤贡献 {points(l.score_components?.drawdown)} 分（最大回撤 {num(l.max_drawdown_pct,2,'%')} × −0.5）</p>
              <p>夏普贡献 {points(l.score_components?.sharpe)} 分（夏普比率 {num(l.sharpe_ratio)} × 5）</p>
              <p>原始综合分 {num(l.composite_score)} → 换算基础分 {num(l.base_score,5)}</p>
              <p>{l.entry_signal ? (finite(l.base_score) && l.base_score < 0.75 ? '入场信号已触发：保底提高至 0.75' : '入场信号已触发：基础分已达 0.75，不再加分') : '入场信号未触发，不调整基础分'} · 最终分 <strong>{num(l.final_score,5)}</strong></p>
            </>}
          </section>;
        })}
        <p className="mt-3 text-xs text-slate-400">{purpose === 'exit' ? '双周期顺势突破仍是本配对的开仓策略。' : '基础分 = 1 / (1 + exp(−原始综合分 / 10))，不是胜率。分差还需大于中性区 ' + num(t.neutral_band) + '；同向确认要求 ' + (t.required_bars ?? '—') + ' 次。时段、报价和风控是另外的条件，不给策略加分。'}</p>
      </>}
    </details>
  </>;
}

export function ScanSummary({scan,returnedAt,pairs}:{scan:Scan;returnedAt?:string;pairs:PairMap}){
  const cfg=scan.pair_trading;const decisions=Array.isArray(scan.decision_log)?scan.decision_log:[];
  return <div className="space-y-2 text-sm text-slate-300">
    <p>{marketLabel(scan.scan_round_market)}{typeof scan.scan_round_in_day==='number' && ` · 今日第 ${scan.scan_round_in_day} 轮`} · {timeLabel(returnedAt || scan.scan_time)}（本地时间）{typeof scan.scan_duration_ms === "number" && ` · 耗时 ${(scan.scan_duration_ms / 1000).toFixed(1)} 秒`}</p>
    {scan.skipped===true || scan.ok===false ? <p className="text-amber-300">本轮未完成配对评估：{reasonLabel(scan.reason)}</p> : <>
      <p>{modeLabel(cfg?.execution_mode)}{typeof cfg?.pair_count==='number' && ` · 扫描 ${cfg.pair_count} 组配对`}{typeof scan.created_signals==='number' && ` · 产生 ${scan.created_signals} 个交易信号`}</p>
            {decisions.length===0 && <>
        <p>本轮未返回配对决策，无法判断是否达到开仓条件。</p>
        {Object.entries(cfg?.runtime ?? {}).map(([id,r])=><div key={id} className="border-t border-slate-800 pt-2">
          <p>{pairName(id,pairs)} · {stateLabel(r.state ?? cfg?.states?.[id])}{typeof r.trades_today==='number' && ` · 今日交易 ${r.trades_today} 次`}</p>
          <p>上次记录的策略分（非本轮决策）：多头 {score(r.last_score_long)} / 反向 {score(r.last_score_short)}</p>
        </div>)}
      </>}
      {decisions.map((d,i)=>{const rt=d.pair_id ? cfg?.runtime?.[d.pair_id] : undefined;const state=d.state || rt?.state || (d.pair_id && cfg?.states?.[d.pair_id]);const mtfSelected=d.entry_strategy==='soxx_15m_etf_5m_v1';const mtfHeld=mtfSelected && !d.mtf_entry && (state==='long_leg' || state==='short_leg' || d.result==='held' || Boolean(d.held_symbol));return <div key={`${d.pair_id}-${i}`} className="space-y-1 break-words border-t border-slate-800 pt-2">
        <p className="font-semibold">{pairName(d.pair_id,pairs)}{state && ` · ${stateLabel(state)}`}</p>
        {d.recovery && <div className="text-sm text-slate-300">
          <p>持仓核对{d.recovery.checked_at && ` · ${new Date(d.recovery.checked_at).toLocaleString()}（本地时间）`}{d.recovery.exit_only && ' · 仅管理退出'}{d.recovery.pending && ' · 等待订单核实'}</p>
          {d.recovery.inventory_error && <p>账户核对失败 · {inventoryStage[d.recovery.inventory_stage ?? ''] ?? d.recovery.inventory_stage ?? d.recovery.inventory_error}{d.recovery.inventory_error_code && `（${d.recovery.inventory_error_code}）`} · 上次成功：{d.recovery.last_inventory_ok ? new Date(d.recovery.last_inventory_ok).toLocaleString() : '暂无记录'}</p>}
          {d.recovery.issues?.map(o => <p key={o.key}>逐单核对 · {o.symbol} · {o.oid || '券商单号待确认'} · {checkError[o.error] || '订单状态待核实'} · 上次成功：{o.last_ok ? new Date(o.last_ok).toLocaleString() : '暂无记录'}</p>)}
          {d.recovery.stop && <p>券商止损 · {d.recovery.stop.symbol} · 触发价 {d.recovery.stop.trigger} · {d.recovery.stop.done ? `已结束（${stopEnd[d.recovery.stop.stop_state] ?? d.recovery.stop.stop_state}）` : d.recovery.stop.error ? '状态不明，请核对券商回报' : d.recovery.stop.cancelling ? '正在核实撤单，不另行卖出' : d.recovery.stop.stop_state === 'working' ? '券商已确认，等待触发' : '尚未核实生效'} · 仅美股常规时段，盘前、盘后及夜盘不触发</p>}
          {d.stop_notice && <p>{d.stop_notice}</p>}
          {Object.entries(d.recovery.positions ?? {}).map(([symbol, p]) => <p key={symbol}>{symbol} · 策略 {p.quantity} 股 / 账户 {p.account_quantity ?? '—'} 股 · 可卖 {p.available_quantity ?? '—'} 股 · 已挂卖单 {p.open_sell_quantity ?? '—'} 股{p.opened_at && ` · 原成交 ${new Date(p.opened_at).toLocaleString()}（本地时间）`}</p>)}
        </div>}

        {!(d.mtf_entry?.status === 'outside' && d.reason === 'mtf_no_entry') && <p>{reasonLabel(d.reason)}</p>}
        {d.pair_id && !d.mtf_entry && !mtfSelected && <p>策略分（0–1）：多头 {score(d.score_long,d.errors?.long)} / 反向 {score(d.score_short,d.errors?.short)}</p>}
        {d.pair_id && !d.mtf_entry && !mtfSelected && <EntryBreakdown d={d} />}
        {d.pair_id && mtfHeld && <p>持仓反向退出参考分（0–1）：多头 {score(d.score_long,d.errors?.long)} / 反向 {score(d.score_short,d.errors?.short)}</p>}
        {mtfHeld && d.score_details && <EntryBreakdown d={d} purpose="exit" />}
        {d.mtf_entry && <ShadowPanel s={d.mtf_entry} decision={d} active confirmation={d.guards?.confirmation} />}
        {d.mtf_shadow && <ShadowPanel s={d.mtf_shadow} decision={d} />}
        <p className="text-slate-400">{d.result && `处理结果：${results[d.result] ?? '请核对原始记录'}`}{typeof rt?.trades_today==='number' && `　今日交易 ${rt.trades_today} 次`}</p>
      </div>})}
    </>}
    <details className="text-xs text-slate-400"><summary className="cursor-pointer">查看原始扫描记录</summary><pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-all">{JSON.stringify(scan,null,2)}</pre></details>
  </div>;
}


export type PairScanProgress = {
  stage: string; market: string; elapsed_seconds: number; kline?: string;
  symbol?: string; strategy?: string; index?: number; total?: number;
};
const progressLabels: Record<string, string> = {
  prepare: "准备扫描", positions: "核对持仓", history: "读取历史 K 线",
  backtest: "回测策略", entry: "检查入场信号", quotes: "读取配对报价",
  decision: "评估配对并处理信号", summary: "汇总扫描结果",
};
export function ActiveScan({ progress }: { progress: PairScanProgress }) {
  const { stage, market, elapsed_seconds, kline, symbol, strategy, index, total } = progress;
  return <div role="status" className="space-y-1 text-sm">
    <p className="text-cyan-200">扫描中 · {marketLabel(market)}{kline && ` · ${kline} K 线`} · 已用 {elapsed_seconds} 秒</p>
    <p className="text-slate-300">{[symbol, progressLabels[stage] ?? "扫描中", strategy, index && total && `第 ${index}/${total} 项`].filter(Boolean).join(" · ")}</p>
  </div>;
}
