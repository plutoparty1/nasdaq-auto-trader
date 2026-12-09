'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/app.js'), 'utf8');
const evidence = {estimate_source: 'broker_observed_estimate', estimated: true, commission_pct: .36,
  minimum_fee_usd: .02, sell_tax_pct: .02, sell_charge_floor_usd: .01, evidence_trade_count: 9,
  evidence_checked_at: '2026-11-17T00:00:00Z', effective_to: '2026-12-17'};

async function app(fee_profile = evidence) {
  const elements = new Map();
  const query = selector => {
    if (!elements.has(selector)) elements.set(selector, {
      innerHTML: '', textContent: '', open: false, classList: {add() {}, remove() {}},
      showModal() {this.open = true;}, close() {this.open = false;},
    });
    return elements.get(selector);
  };
  const requests = [];
  const context = vm.createContext({structuredClone, clearTimeout() {}, setTimeout() {}, setInterval() {},
    document: {querySelector: query, querySelectorAll: () => [], addEventListener() {}},
    window: {POCKET_RUNTIME: {local: true, token: 'fixture'}, addEventListener() {}},
    location: {hash: '#overview'},
    fetch: async (url, options) => {
      requests.push({url, method: options.method, body: options.body ? JSON.parse(options.body) : undefined});
      if (url === '/api/report') return {ok: false};
      return {ok: true, json: async () => structuredClone(url === '/api/confirm'
        ? {...context.fixture, automatic: {enabled: true}} : context.fixture)};
    },
    fixture: {},
  });
  const run = expression => vm.runInContext(expression, context);
  run(source);
  context.fixture = {...run('structuredClone(empty)'), connected: true, on: false,
    automatic: {enabled: false, expired_at: '2026-11-17T00:45:47Z'}, can_confirm: true,
    review_digest: 'reviewed-funding-plan', fee_profile, net_cost_policy: {entry_rule: 'positive_after_cost'},
    effective_limits: {entry_blockers: ['budget_cannot_afford_minimum_share']}};
  await new Promise(resolve => setImmediate(resolve));
  return {run, requests, query};
}

test('the existing review has observed estimate and expense gate before one explicit renewal', async () => {
  const browser = await app();
  assert.equal(browser.requests.filter(r => r.method === 'POST').length, 0, 'page load cannot submit an action');
  await browser.run("act('start', {disabled:false})");
  assert.deepEqual(browser.requests.filter(r => r.method === 'POST'), [{url: '/api/start', method: 'POST', body: {}}]);
  const dialog = browser.query('#dialog-body').innerHTML;
  assert.match(dialog, /증권사 정산 내역 기반 추정 · 편도 0\.36% · 건당 최소 \$0\.02/);
  assert.match(dialog, /매도 제비용<\/span><b>예상 비용에 별도 반영 · 예상 하한 \$0\.01/);
  assert.match(dialog, /정산 거래 9건 · 확인.*한국시간/);
  assert.match(dialog, /공식 적용 요율이나 앞으로 실제 청구될 금액으로 확인된 값은 아닙니다/);
  assert.match(dialog, /예상 총비용 > 0일 때만 매수 · 실제 수수료 자료 48시간 이내 필요/);
  assert.match(dialog, /현재 조건에서는 신규 매수를 보류합니다/);
  assert.equal((dialog.match(/data-action="confirm"/g) || []).length, 1);
  assert.match(dialog, /검토한 조건으로 자동운용 갱신/);
  await browser.run("act('confirm', {disabled:false})");
  assert.deepEqual(browser.requests.filter(r => r.url === '/api/confirm'), [
    {url: '/api/confirm', method: 'POST', body: {review_digest: 'reviewed-funding-plan', accepted: true}},
  ]);
});

test('connection and settings cite the same estimate rather than a confirmed rate', async () => {
  const browser = await app();
  for (const html of [browser.run('connection()'), browser.run('settings()')]) {
    assert.match(html, /정산 내역 기반 추정/);
    assert.match(html, /정산 거래 9건/);
    assert.match(html, /0\.36%.*\$0\.02/);
    assert.match(html, /실제 청구될 금액으로 확인된 값은 아닙니다/);
  }
  assert.match(browser.run('connection()'), /실제 수수료 자료 입력/);
});

test('optional evidence is not fabricated when missing or malformed', async () => {
  const browser = await app({...evidence, evidence_trade_count: null, evidence_checked_at: '<bogus>', sell_charge_floor_usd: null});
  browser.run('reviewDialog()');
  const html = browser.query('#dialog-body').innerHTML;
  assert.match(html, /매도 제비용<\/span><b>예상 비용에 별도 반영<\/b>/);
  assert.doesNotMatch(html, /추정치 산출 근거|예상 하한|Invalid Date|bogus/);
});

test('manual estimate and unknown fee keep their existing rendering', async () => {
  const manual = await app({estimated: true, commission_pct: .25, minimum_fee_usd: 0, sell_tax_pct: 0});
  manual.run('reviewDialog()');
  const dialog = manual.query('#dialog-body').innerHTML;
  assert.match(dialog, /수수료는 사용자 요청에 따른 추정값이며 실제 청구액과 다를 수 있습니다/);
  assert.doesNotMatch(dialog, /증권사 정산 내역 기반 추정/);
  assert.match(manual.run('connection()'), /예상 비용 적용 중/);
  const unknown = await app(null);
  assert.match(unknown.run('connection()'), /계좌별 적용 수수료를 확인해야 실거래를 켤 수 있습니다/);
  assert.doesNotMatch(unknown.run('settings()'), /증권사 정산 내역 기반 추정/);
});
