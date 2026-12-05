const {test}=require('node:test'); const assert=require('node:assert/strict');
const ts=require('typescript'), React=require('react'), {renderToStaticMarkup}=require('react-dom/server');
const {readFileSync}=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const now=Date.parse('2026-12-04T12:00:00Z'); const url='https://example.org';
const ev=(changes={})=>({id:'jobs',title:'美国就业报告',day:'2026-12-04',start:new Date(now+18*60000).toISOString(),end:new Date(now+18*60000).toISOString(),precision:'exact',source:'纽约联储',url,stale:false,...changes});
const code=ts.transpileModule(readFileSync(path.join(__dirname,'../components/finance-calendar.tsx'),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,target:ts.ScriptTarget.ES2022}}).outputText;
const prefs = {};
const prefCode = ts.transpileModule(readFileSync(path.join(__dirname,'../lib/finance-calendar-preferences.ts'),'utf8'), {compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText;
vm.runInNewContext(prefCode,{exports:prefs,require:() => ({})});
function fixture(events, status, error, expanded, range, feedHours, holdings = {}) {
  const mod = {}, storage = new Map(), effects = [], keys = [];
  const states = [now, false, expanded, range, "ALL", false];
  let call;
  const react = { ...React, useId: () => 'panel', useEffect: fn => effects.push(fn), useState: () => {
    const index = call++;
    return [states[index], value => { states[index] = value; }];
  }};
  function swr(key) {
    keys.push(key);
    const hours = feedHours ?? (key?.endsWith('7d') ? 168 : 48);
    return { data: key && { events, status, market_status: {US:status, HK:status}, as_of: new Date(now).toISOString(),
      window_end: new Date(now + hours * 3600000).toISOString(), sources: {} }, error };
  }
  const localStorage = { getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v) };
  vm.runInNewContext(code, { exports: mod, window: { localStorage }, require: id =>
    id === 'react' ? react : id === 'swr' ? {default:swr} : id.endsWith('.css') ? {default:{}} : id.includes('preferences') ? {...prefs,useCalendarHoldings:()=>holdings,useCalendarSound:()=>({on:false})} : id.includes('local-agent') ? {} : require(id) });
  return { keys, effects, tree: () => { call = 0; return mod.FinanceCalendar(); } };
}
function render(events, status='ok', error=null, expanded=false, range='48h', feedHours) {
  return renderToStaticMarkup(fixture(events, status, error, expanded, range, feedHours).tree());
}
test('nearest is fixed, urgent and only multiple events expose pause',()=>{assert.match(render([ev()]),/18 分钟后/);assert.match(render([ev()]),/data-urgent="true"/);assert.doesNotMatch(render([ev()]),/暂停/);assert.match(render([ev(),ev({id:'amd',title:'AMD 财报',precision:'after'})]),/暂停/)});
test('unconfirmed and disconnected do not count down',()=>{assert.match(render([ev({precision:'after'})]),/预计 · 美东 12-04 盘后/);assert.doesNotMatch(render([ev()],'ok',Error()),/18 分钟后/);assert.match(render([],'delayed'),/更新延迟/);assert.match(render([]),/暂无已排期重大事件/)});
test('expanded timeline displays original time and source',()=>{const html=render([ev()],'ok',null,true);assert.match(html,/美东 12\/04 07:18/);assert.match(html,/纽约联储 ↗/)});

test('selecting a week updates the request, ticker and expanded list, and persists across mount', () => {
  const late = ev({start:new Date(now + 6*86400000).toISOString(), title:'第七天的财报'});
  const f = fixture([late], 'ok', null, true, null);
  const mount = () => { f.effects.length = 0; f.tree(); f.effects[0](); };
  mount();
  const initial = f.tree();
  assert.equal(f.keys.at(-1), '/market/finance-calendar?scope=global&window=48h');
  assert.doesNotMatch(renderToStaticMarkup(initial), /第七天的财报/);
  const findSelect = el => !React.isValidElement(el) ? null : el.type === 'select' ? el :
    React.Children.toArray(el.props.children).map(findSelect).find(Boolean);
  findSelect(initial).props.onChange({target:{value:'7d'}});
  const weekly = renderToStaticMarkup(f.tree());
  assert.equal(f.keys.at(-1), '/market/finance-calendar?scope=global&window=7d');
  assert.match(weekly, /未来一周 · 全球/);
  assert.match(weekly, /<span>第七天的财报<\/span>/);
  assert.match(weekly, /<b>第七天的财报<\/b>/);
  mount();
  assert.equal(findSelect(f.tree()).props.value, '7d');
});
test('older backend returning only 48 hours cannot report an empty week', () => {
  const html = render([], 'ok', null, false, '7d', 48);
  assert.match(html, /请更新本地服务/);
  assert.doesNotMatch(html, /暂无已排期/);
});

test('global view hides minor issuers, holdings view matches their qualified symbols', () => {
  const h = ev({id:'earn:700.HK', market:'HK',symbol:'00700.HK',featured:false,title:'公司公告'});
  const macro = ev({id:'hk-cpi', market:'HK', title:'香港 CPI'});
  const f = fixture([ev(), h, macro],'ok',null,true,'48h',48,{symbols:new Set(['700.HK'])});
  const find = (el, fn) => !React.isValidElement(el) ? null : fn(el) ? el : React.Children.toArray(el.props.children).map(x=>find(x,fn)).find(Boolean);
  assert.doesNotMatch(renderToStaticMarkup(f.tree()), /公司公告/);
  find(f.tree(), el => el.type === 'button' && el.props.children === '持仓相关').props.onClick();
  const html = renderToStaticMarkup(f.tree());
  assert.match(html, /持仓 · 中国香港 · 公司公告/);
  assert.match(html, /持仓市场 · 中国香港 · 香港 CPI/);
  assert.doesNotMatch(html, /美国就业报告/);
  find(f.tree(), el => el.props['aria-label'] === '播报市场').props.onChange({target:{value:'US'}});
  assert.doesNotMatch(renderToStaticMarkup(f.tree()), /公司公告/);
  assert.equal(prefs.normalizeSymbol('AAPL261218C150000.US'),'AAPL.US');
});
test('sound eligibility excludes stale, date-only, elapsed, and outside the five-minute window', () => {
  const time = ms => new Date(now+ms).toISOString();
  const event = ev({start:time(300000)});
  const keys = prefs.alertKeys([event,{...event,stale:true},{...event,precision:'before'}, {...event,start:time(0)},{...event,start:time(300001)}],now);
  assert.deepEqual(Array.from(keys), [`${event.id}/${event.start}`]);
});

test('sound is opt-in, only chimes once for simultaneous releases, and respects mute and connection', async () => {
  const slots = [], effects = [], mod = {}; let cursor, tones = 0;
  const hooks = {
    useRef(initial) {const i = cursor++; return slots[i] ??= {current:initial};},
    useState(initial) {const i = cursor++; slots[i] ??= initial; return [slots[i],v=>{slots[i]=v;}];},
    useEffect(fn) {effects.push(fn);}
  };
  class Audio {
    state = 'running'; currentTime = 0;
    async resume() {}
    createGain() {return {connect(){}, gain:{setValueAtTime(){},exponentialRampToValueAtTime(){}}};}
    createOscillator() {return {frequency:{setValueAtTime(){}},connect(){},start(){tones++;},stop(){}};}
  }
  vm.runInNewContext(prefCode,{exports:mod, require:id=>id==='react'?hooks:{},AudioContext:Audio});
  const event = ev({start:new Date(now+90000).toISOString()});
  function update(events, offline=false) {
    cursor=0; effects.length=0;
    const controls=mod.useCalendarSound(events,now,offline); effects.at(-1)(); return controls;
  }
  const controls=update([event]); assert.equal(tones,0);
  await controls.toggle(); assert.equal(tones,1); // audible enable confirmation
  const pair=[event,{...event,id:'second'}]; update(pair,true); assert.equal(tones,1);
  update(pair); update(pair); assert.equal(tones,2);
  await update(pair).toggle(); update([{...event,id:'third'}]); assert.equal(tones,2);
});