const {test}=require('node:test'),assert=require('node:assert/strict'),ts=require('typescript'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const React=require('react'),{renderToStaticMarkup}=require('react-dom/server');
const result={};const src=fs.readFileSync(path.join(__dirname,'../app/auto-trading/etf-pairs/scan-summary.tsx'),'utf8');vm.runInNewContext(ts.transpileModule(src,{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,target:ts.ScriptTarget.ES2020}}).outputText,{exports:result,require});
const render=(scan)=>renderToStaticMarkup(React.createElement(result.ScanSummary,{scan,pairs:{p:{long_symbol:'TSLL.US',short_symbol:'TSLQ.US'}}})).split('查看原始扫描记录')[0];
test('position evidence works without strategy scores', () => {
  const pair = {long_symbol:'SOXL.US',short_symbol:'SOXS.US'};
  const card = row => renderToStaticMarkup(React.createElement(result.PairPositions, {
    pairs:{current:pair},scan:{decision_log:[row]}
  }));
  const mtf = {pair_id:'current', state:'flat', pair_symbols:{long:pair.long_symbol,short:pair.short_symbol}};
  assert.match(card(mtf),/空仓/);
  assert.match(card({...mtf,state:undefined,reason:'pair_order_unconfirmed'}),/委托待核对/);
  assert.match(card({...mtf,pair_symbols:{long:'TQQQ.US',short:'SQQQ.US'}}),/待核对/);
});
test('renders the screenshot summary and identifies older scores',()=>{const v=render({scan_round_market:'us',scan_round_in_day:10,pair_trading:{execution_mode:'small_auto',runtime:{p:{state:'flat',trades_today:0,last_score_long:0.4}}}});for(const text of ['美股','今日第 10 轮','小额自动','空仓','今日交易 0 次','TSLL.US / TSLQ.US','非本轮决策','多头 0.40 / 反向 资料不足'])assert.ok(v.includes(text),text);assert.doesNotMatch(v,/small_auto|last_score_long/);});
test('research direction is not execution',()=>{const v=render({decision_log:[{pair_id:'p',reason:'long_score_leads',result:'shadow_only',score_long:.7,score_short:0,errors:{short:'error'}}]});assert.match(v,/满足策略开仓条件/);assert.match(v,/影子观察，不下单/);assert.match(v,/反向 资料不足/);assert.doesNotMatch(v,/已成交/);});
test('explains quote guards and incomplete scans',()=>{assert.match(result.reasonLabel('quote_guard:short_stale'),/反向 ETF报价已过期/);assert.match(render({skipped:true,reason:'scan_already_in_progress'}),/上一轮扫描仍在进行/);});

test('shows actual leg contributions, floor, effective gap and confirmations separately',()=>{
 const leg={symbol:'TSLL.US',strategy:'trend_test',total_return_pct:10,est_cost_pct:2,max_drawdown_pct:8,sharpe_ratio:1,score_components:{net_return:8,drawdown:-4,sharpe:5},composite_score:9,base_score:.71095,entry_signal:true,final_score:.75};
 const html=renderToStaticMarkup(React.createElement(result.ScanSummary,{pairs:{},scan:{decision_log:[{pair_id:'p',reason:'confirmation_pending',score_long:.75,score_short:0,errors:{short:'score_empty'},guards:{confirmation:{side:'long',bars:1,required:2}},score_details:{kline:"5m",long:leg,short:{symbol:'TSLQ.US'},min_score:.7,min_score_gap:.15,neutral_band:.05,required_bars:2}}]}})).split('查看原始扫描记录')[0];
 for(const text of ['本轮策略 K 线 5m','方向确认：多头 1 / 2 次','实际分差 资料不足','要求 ≥ 0.15','入场评分明细','净收益贡献 +8.00','回撤贡献 -4.00','夏普贡献 +5.00','保底提高至 0.75','0.75000','TSLQ.US','资料不足，本轮没有可解释的有效评分']) assert.ok(html.includes(text),text);
});
test('old records never invent contributions',()=>{assert.match(render({decision_log:[{pair_id:'p',score_short:.99999}]}),/本轮记录未保存评分明细/);});

test('shows live stage and elapsed time before the first scan completes', () => {
 const progress = {stage:'backtest', market:'us', elapsed_seconds:23, kline:'5m', symbol:'SOXS.US', strategy:'macd', index:2, total:8};
 const html = renderToStaticMarkup(React.createElement(result.ActiveScan, {progress}));
 for (const text of ['美股', '5m K 线', '已用 23 秒', 'SOXS.US', '回测策略', 'macd', '第 2/8 项']) assert.ok(html.includes(text), text);
});

test('shows whether each historical leg score was reused and the candle close', () => {
 const leg = {final_score:0.75, history_bar_closed_at:'2026-11-23T15:00:00Z'};
 const html = render({decision_log:[{pair_id:'p',score_details:{long:{...leg,history_reused:true},short:{...leg,history_reused:false}}}]});
 assert.match(html,/历史评分已复用 · K 线收盘/);
 assert.match(html,/历史评分本轮重算 · K 线收盘/);
});

test('shows shadow direction, closed candle breakout, and duplicate as observations only', () => {
 const v=render({decision_log:[{pair_id:'p',mtf_shadow:{status:'triggered',session:'premarket',proxy:'SOXX.US',symbol:'SOXL.US',direction_end:'2026-11-24T09:15:00Z',entry_end:'2026-11-24T09:15:00Z',proxy_close:100,ma20:99,ma60:98,close:41,previous_high:40,entry_ma20:39,comparison:'shadow_only',record:'existing'}}]});
 for(const t of ['影子观察，不下单','美东盘前','04:15','SOXX.US','SOXL.US','前高 40.00','仅影子策略给出入场候选','同一根 K 线已记录']) assert.ok(v.includes(t),t);
});
test('distinguishes missing data from no breakout and omits panel in older records',()=>{
 const view=status=>render({decision_log:[{pair_id:'p',mtf_shadow:{status}}]});
 assert.match(view('direction_missing'),/方向数据不足/);assert.match(view('entry_missing'),/入场数据不足/);
 assert.match(view('no_breakout'),/尚未突破/);assert.doesNotMatch(render({decision_log:[{pair_id:'p'}]}),/多周期影子观察/);
});

test('selected breakout replaces historical score trace with direction and confirmation evidence',()=>{
 const v=render({decision_log:[{pair_id:'p',reason:'mtf_confirmation',guards:{confirmation:{bars:1,required:2}},mtf_entry:{status:'triggered',symbol:'SOXS.US'}}]});
 for(const t of ['当前开仓策略','双周期顺势突破','突破已出现','1 / 2 根已收盘']) assert.ok(v.includes(t),t);
 assert.doesNotMatch(v,/影子观察，不下单|策略分（0–1）|入场评分明细/);
 assert.match(render({decision_log:[{pair_id:'p',reason:'mtf_unsupported',mtf_entry:{status:'unsupported'}}]}),/SOXL \/ SOXS 或 TQQQ \/ SQQQ，当前配对不开仓/);
});

test('labels MTF-held legacy strategy scores as reversal-exit references, not entry strategy',()=>{
 const leg={symbol:'SQQQ.US',strategy:'rsi',total_return_pct:-1,est_cost_pct:2,max_drawdown_pct:25,sharpe_ratio:.08,score_components:{net_return:-3,drawdown:-12.5,sharpe:.4},composite_score:-15.1,base_score:.18,final_score:.18,entry_signal:false};
 const html=render({decision_log:[{pair_id:'p',entry_strategy:'soxx_15m_etf_5m_v1',exit_strategy:'signal_reversal',state:'short_leg',action:'hold',controller_reason:'holding_leg',reason:'holding_leg',result:'held',score_long:.1,score_short:.18,score_gap:.08,score_details:{kline:'5m',backtest_days:120,min_score:.65,min_score_gap:.1,neutral_band:.05,required_bars:1,long:{...leg,symbol:'TQQQ.US'},short:leg}}]});
 for(const text of ['持仓反向退出参考分（0–1）','持仓反向退出参考','退出参考策略：rsi','这不是双周期开仓规则','双周期顺势突破仍是本配对的开仓策略']) assert.ok(html.includes(text),text);
 assert.doesNotMatch(html,/入选策略：rsi|入场评分明细|策略分（0–1）/);
});

test('outside MTF session explains the recorded New York time and the actual window decision', () => {
 const view=(reason,extra={})=>render({decision_log:[{pair_id:'p',reason,mtf_entry:{status:'outside'},...extra}]});
 const winter=view('mtf_no_entry',{guards:{market_time:'2026-11-23T19:25:53-05:00'}});
 assert.match(winter,/当前美东 19:25，仍在配置的开仓窗口内；双周期顺势突破仅支持盘前和盘中，本轮跳过。/);
 assert.doesNotMatch(winter,/尚无有效入场信号/);
 const cutoff=view('new_entries_stopped',{decision_at:'2026-07-15T23:30:00Z'});
 assert.match(cutoff,/当前美东 19:30，已到停止新开仓时间/); assert.doesNotMatch(cutoff,/仍在配置的开仓窗口内/);
 assert.match(view('before_session_start',{decision_at:'2026-11-23T08:50:00Z'}),/当前美东 03:50，尚未到配置的开仓时间/);
 assert.match(view('mtf_no_entry',{decision_at:'2026-11-21T16:00:00Z'}),/美东周末，双周期顺势突破不判断入场/);
 assert.doesNotMatch(view('cooldown',{decision_at:'2026-11-23T19:25:53'}),/当前美东|仍在配置的开仓窗口内/);
 const shadow=render({decision_log:[{pair_id:'p',decision_at:'2026-11-24T00:25:53Z',reason:'confirmation_pending',mtf_shadow:{status:'outside'}}]});
 assert.match(shadow,/本轮跳过影子观察/); assert.doesNotMatch(shadow,/仍在配置的开仓窗口内/);
});
