// Run with node tests/test_order_query_http_client.cjs; no browser/broker calls.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
const ts = require('../frontend/node_modules/typescript');
const filename = path.resolve(__dirname, '../frontend/lib/http-client.ts');
const compiled = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const mod = new Module(filename, module);
mod._compile(compiled, filename);
const { createJsonApiClient, JsonApiError } = mod.exports;

(async () => {
  const requests = [];
  global.fetch = async (url) => {
    requests.push(url);
    return new Response(JSON.stringify({ message: 'cooling down' }), { status: 429, headers: { 'Retry-After': '5' } });
  };
  const client = createJsonApiClient({ baseUrl: 'http://primary', fallbackBaseUrls: ['http://secondary'], includeAuthToken: false });
  await assert.rejects(client.get('/trade/orders?account_id=execution'), e => e instanceof JsonApiError && e.status === 429 && e.retryAfterSeconds === 5);
  await assert.rejects(client.get('/trade/orders?account_id=execution'), e => e.status === 429);
  assert.deepEqual(requests, ['http://primary/trade/orders?account_id=execution']);
  global.fetch = async (url) => {
    requests.push(url);
    return new Response(JSON.stringify({ orders: [] }), { status: 200 });
  };
  assert.deepEqual(await client.get('/trade/orders?account_id=other'), { orders: [] });
  assert.equal(requests.length, 2);
  console.log('PASS: 429 stops retries and fallback, honors cooldown, isolates accounts.');
})().catch(e => { console.error(e); process.exitCode = 1; });
