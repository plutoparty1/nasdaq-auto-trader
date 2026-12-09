'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/app.js'), 'utf8');
const expiry = '2026-11-17T00:45:47Z';
const budget = {status: 'available', minimum_entry_price_usd: 5, new_buy_capacity_below_minimum: true,
                max_entry_including_fee_usd: 1.31};
const expiryState = {connected: true, on: false, automatic: {enabled: false, expired_at: expiry}, account_budget: budget};

async function browser() {
  const calls = [], elements = new Map();
  const query = selector => {
    if (!elements.has(selector)) elements.set(selector, {
      textContent: '', innerHTML: '', open: false, disabled: false,
      classList: {add() {}, remove() {}}, contains() {return false;}, showModal() {this.open = true;}, close() {this.open = false;},
    });
    return elements.get(selector);
  };
  const context = vm.createContext({structuredClone, clearTimeout() {}, setTimeout() {}, setInterval() {},
    audit: calls, location: {hash: '#overview'},
    document: {querySelector: query, querySelectorAll: () => [], addEventListener() {}},
    window: {POCKET_RUNTIME: {local: true, token: 'mock-token'}, addEventListener() {}},
    fetch: async (url, options) => {
      calls.push({url, method: options.method, body: options.body ? JSON.parse(options.body) : undefined});
      if (url === '/api/report') return {ok: false};
      return {ok: true, json: async () => structuredClone(context.fixtures[url] || context.stateIn || {})};
    },
    fixtures: {}, stateIn: {},
  });
  const run = expression => vm.runInContext(expression, context);
  run(source);
  // Let initialization finish. Every network request here is captured by fake fetch.
  await new Promise(resolve => setImmediate(resolve));
  const populate = next => {
    context.stateIn = next;
    run('state={...structuredClone(empty), ...stateIn}');
  };
  return {run, calls, populate, context, query};
}

test('expiry and cash capacity are separate; review is offered but authorization is off', async () => {
  const app = await browser();
  app.populate(expiryState);
  const card = app.run('statusCard()'), buttons = app.run('controls()');
  assert.match(card, /자동운용 꺼짐 · 기간 만료/);
  assert.match(card, /한국시간.*끝났습니다/);
  assert.match(card, /신규 매수 보류.*\$1\.31.*\$5\.00/);
  assert.match(card, /aria-checked="false"/);
  assert.doesNotMatch(card, /보유 종목 매도 감시 중/);
  assert.match(buttons, /data-action="start">자동운용 갱신 조건 확인/);
  assert.doesNotMatch(app.run('operatingProgress()'), /다음 평가<\/span><b>자동운용 꺼짐/);
  assert.match(app.run('operatingProgress()'), /기간 갱신 필요/);
});

test('sell monitoring is presented only when running with entries explicitly disabled', async () => {
  const app = await browser();
  const automatic = {enabled: true, entries_enabled: false, entry_blockers: ['pocket_loss_or_period_limit']};
  app.populate({...expiryState, on: true, automatic});
  const card = app.run('statusCard()');
  assert.match(card, /보유 종목 매도 감시 중/);
  assert.match(card, /신규 매수를 보류하고.*승인된 매도 조건/);
  assert.match(card, /계좌 손실 한도/);
  assert.match(card, /aria-checked="true"/);
  assert.match(app.run('controls()'), /data-action="off">실거래 끄기/);
  assert.match(app.run('confirmationToast()'), /신규 매수는 보류/);

  app.populate({...expiryState, on: false, automatic});
  assert.match(app.run('statusCard()'), /자동운용 예약 · 정규장 대기/);
  assert.doesNotMatch(app.run('statusCard()'), /보유 종목 매도 감시 중/);
  app.populate({...expiryState, on: true, automatic: {...automatic, entries_enabled: undefined}});
  assert.match(app.run('statusCard()'), /실거래 평가 중/);
  assert.doesNotMatch(app.run('statusCard()'), /보유 종목 매도 감시 중/);
});

test('stale status never asserts either current sell monitoring or expiration', async () => {
  const app = await browser();
  app.populate({...expiryState, stale: true, on: true, automatic: {entries_enabled: false, expired_at: expiry}});
  const card = app.run('statusCard()');
  assert.match(card, /상태 미확인/);
  assert.doesNotMatch(card, /보유 종목 매도 감시 중|기간 만료|\$1\.31/);
});

test('renewal reviews limits without sending confirm; only the next explicit action confirms', async () => {
  const app = await browser();
  app.populate(expiryState);
  const base = app.run('structuredClone(empty)');
  const review = {...base, ...expiryState, can_confirm: true, review_digest: 'review-only',
    effective_limits: {entry_blockers: ['budget_cannot_afford_minimum_share', 'pocket_loss_or_period_limit']}};
  app.context.fixtures['/api/start'] = review;
  app.context.fixtures['/api/confirm'] = {...review, automatic: {enabled: true, entries_enabled: false}, on: true};
  await app.run("act('start', {disabled:false})");
  assert.deepEqual(app.calls.filter(c => c.method === 'POST'), [{url: '/api/start', method: 'POST', body: {}}]);
  assert.match(app.query('#dialog-title').textContent, /갱신 조건/);
  assert.match(app.query('#dialog-body').innerHTML, /현재 조건에서는 신규 매수를 보류/);
  assert.match(app.query('#dialog-body').innerHTML, /승인 자체가 보유분을 즉시 매도하는 주문은 아닙니다/);
  assert.match(app.query('#dialog-body').innerHTML, /data-action="confirm"[^>]*>검토한 조건으로 자동운용 갱신/);
  await app.run("act('confirm', {disabled:false})");
  assert.deepEqual(app.calls.filter(c => c.method === 'POST').at(-1),
    {url: '/api/confirm', method: 'POST', body: {review_digest: 'review-only', accepted: true}});
  assert.match(app.query('#toast').textContent, /신규 매수는 보류/);
});

test('a rejected renewal has no confirm control and shows the current reason', async () => {
  const app = await browser();
  app.populate({...expiryState, can_confirm: false, blockers: ['계좌 확인 필요']});
  app.run('reviewDialog()');
  assert.match(app.query('#dialog-title').textContent, /갱신할 수 없습니다/);
  assert.match(app.query('#dialog-body').innerHTML, /계좌 확인 필요/);
  assert.doesNotMatch(app.query('#dialog-body').innerHTML, /data-action="confirm"/);
  assert.equal(app.calls.filter(c => c.method === 'POST').length, 0);
});

test('stale fill history retains the rows and shows the last successful query', async () => {
  const app = await browser();
  app.populate({...expiryState, trade_history: {stale: true, checked_at: '2026-11-16T20:00:00Z'},
    trades: [{at: '2026-11-16T19:30:00Z', symbol: 'EXAMPLE', side: 'buy', qty: 1, price: 5.25}]});
  const report = app.run('activity()');
  assert.match(report, /최근 체결 조회를 갱신하지 못했습니다/);
  assert.match(report, /마지막 성공 조회.*한국시간/);
  assert.match(report, /EXAMPLE/);
  app.populate({...expiryState, trade_history: {stale: true, checked_at: ''}});
  assert.match(app.run('activity()'), /아직 최신 체결을 확인하지 못했습니다/);
  app.populate({...expiryState, trade_history: {stale: false, checked_at: expiry}});
  assert.match(app.run('activity()'), /마지막 성공 조회/);
  assert.doesNotMatch(app.run('activity()'), /갱신하지 못했습니다/);
});

test('unmonitored positions show a warning banner only when active and fresh', async () => {
  const app = await browser();
  const active = {active: true, symbols: ['AGNC', 'ANGO'], reason: 'binding_changed', since: '2026-11-12T15:00:00Z'};
  app.populate({...expiryState, automatic: {enabled: false, unmonitored_positions: active}});
  const card = app.run('statusCard()');
  assert.match(card, /role="alert"/);
  assert.match(card, /보유 종목을 감시하는 자동 세션이 꺼져 있습니다.*AGNC, ANGO/);
  assert.match(card, /설정·수수료·프로그램이 바뀌어 동의가 해제되었습니다/);
  assert.match(card, /주문을 내지 않습니다/);

  app.populate({...expiryState, automatic: {enabled: false, unmonitored_positions: {...active, active: false}}});
  assert.doesNotMatch(app.run('statusCard()'), /unmonitored-positions/);
  app.populate({...expiryState, automatic: {enabled: false}});
  assert.doesNotMatch(app.run('statusCard()'), /unmonitored-positions/);
  app.populate({...expiryState, stale: true, automatic: {enabled: false, unmonitored_positions: active}});
  assert.doesNotMatch(app.run('statusCard()'), /unmonitored-positions/);
  app.populate({...expiryState, automatic: {enabled: false, unmonitored_positions: {...active, symbols: ['<b>X</b>'], reason: 'unknown_new_code'}}});
  const escaped = app.run('statusCard()');
  assert.match(escaped, /&lt;b&gt;X&lt;\/b&gt;/);
  assert.match(escaped, /자동 세션이 실행 중이 아닙니다/);
});
