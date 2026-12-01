const {test}=require('node:test');
const assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path'), vm=require('node:vm'), ts=require('typescript');
const model={}; vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(__dirname,'../app/auto-trading/etf-pairs/pair-market-data.ts'),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText,{exports:model});
const {marketSymbol,barsFor,validQuote,candleTime}=model;
test('normalizes pair inputs and rejects the old market after switching',()=>{assert.equal(marketSymbol(' tsll ', 'us'),'TSLL.US');assert.equal(marketSymbol('tslq.us','us'),'TSLQ.US');assert.equal(marketSymbol('','us'),'');assert.equal(marketSymbol('SOXL.US','hk'),'');assert.equal(marketSymbol('510300.SH','cn'),'510300.SH');assert.equal(marketSymbol('02800.hk','hk'),'2800.HK');});
test('rejects mismatched symbol/period, malformed and duplicate candles',()=>{const bar={date:'2026-11-20T15:00:00',open:2,low:1,high:3,close:2}; const chart={symbol:'SOXL.US',period:'1m',items:[bar,{...bar,close:2.5},{...bar,date:'2026-11-20T14:59:00',high:1}]};assert.equal(barsFor(chart,'SOXS.US','1m').length,0);assert.equal(barsFor(chart,'SOXL.US','5m').length,0);const result=barsFor(chart,'SOXL.US','1m');assert.equal(result.length,1);assert.equal(result[0].close,2.5);});
test('a stale unavailable snapshot, depth-only frame or invalid price is not a live price',()=>{for(const q of [{available:false,last:31},{available:true,bid:31},{available:true,last:0},{available:true,last:NaN}]) assert.equal(validQuote(q),false);assert.equal(validQuote({available:true,last:31}),true);});
test('intraday UTC converts to market time (including DST); daily bars retain the trading date',()=>{assert.equal(candleTime('2026-11-20T14:30:00','us','1m'),'2026-11-20 09:30:00');assert.equal(candleTime('2026-07-20T13:30:00Z','us','5m'),'2026-07-20 09:30:00');assert.equal(candleTime('2026-11-20T01:30:00','hk','1m'),'2026-11-20 09:30:00');assert.equal(candleTime('2026-11-20T00:00:00','us','1d'),'2026-11-20');});function closeSeries(n) { return Array.from({length:n}, (_, i) => ({close:i+1})); }
test('MA20/60 start at the first full window without looking ahead',()=>{
  const {ma20,ma60}=model.pairChartWindow(closeSeries(61));
  assert.ok(ma20.slice(0,19).every(v=>v===null)); assert.equal(ma20[19],10.5); assert.equal(ma20[20],11.5);
  assert.ok(ma60.slice(0,59).every(v=>v===null)); assert.equal(ma60[59],30.5); assert.equal(ma60[60],31.5);
});
test('both averages align with the visible candles and retain off-screen warm-up',()=>{
  const {bars,ma20,ma60}=model.pairChartWindow(closeSeries(200));
  assert.equal(bars.length,80); assert.equal(ma20.length,80); assert.equal(ma60.length,80);
  for(let i=0;i<80;i++){assert.equal(ma20[i],bars[i].close-9.5);assert.equal(ma60[i],bars[i].close-29.5);}
});
test('empty and short histories do not generate invented averages',()=>{
  assert.equal(model.pairChartWindow([]).ma60.length,0);
  const short=model.pairChartWindow(closeSeries(20)); assert.equal(short.ma20.at(-1),10.5); assert.equal(short.ma60.at(-1),null);
});
