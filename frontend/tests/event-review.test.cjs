const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const React = require('react'), {renderToStaticMarkup} = require('react-dom/server'), ts = require('typescript');
const source = fs.readFileSync(path.join(__dirname,'../app/auto-trading/etf-pairs/event-review.tsx'),'utf8');
const exportsMap={}; vm.runInNewContext(ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,jsx:ts.JsxEmit.ReactJSX}}).outputText,{exports:exportsMap,require:id=>id.startsWith('@/')?{}:id==='./major-events'?{MajorEventsCard:()=>null}:require(id)});
const render=(data,period=1)=>renderToStaticMarkup(React.createElement(exportsMap.ReviewBody,{data,period}));
test('empty archive offers no historical results',()=>assert.match(render({rows:[]}),/还没有评分快照/));
test('distinguishes missing and pending and shows matching denominators',()=>{
 const g={mature:3,directional:2,hits:1,always_up_hits:0,mean_return_pct:-2}; const groups=Object.fromEntries(['single','mixed','aligned','none'].map(k=>[k,{1:g,3:g}]));
 const t='2026-11-23T18:00:00Z';const data={rows:[{generated_at:t,entry_at:t,ends:{1:t,3:t},panel:{score:50},returns:{1:{status:'missing',pct:null},3:{status:'pending',pct:null}}}],groups};
 assert.match(render(data),/50%（1\/2）/);assert.match(render(data),/0%（0\/2）/);assert.match(render(data),/缺指数行情/);assert.match(render(data,3),/未到期/);
});
