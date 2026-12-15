'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/app.js'), 'utf8');
const css = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/styles.css'), 'utf8');

async function browser() {
  const elements = new Map();
  const query = selector => {
    if (!elements.has(selector)) elements.set(selector, {
      textContent: '', innerHTML: '', open: false, disabled: false,
      classList: {add() {}, remove() {}}, contains() {return false;}, showModal() {this.open = true;}, close() {this.open = false;},
    });
    return elements.get(selector);
  };
  const context = vm.createContext({
    structuredClone, clearTimeout() {}, setTimeout() {}, setInterval() {},
    location: {hash: '#overview'},
    document: {querySelector: query, querySelectorAll: () => [], addEventListener() {}},
    window: {POCKET_RUNTIME: {local: true, token: 'mock-token'}, addEventListener() {}},
    fetch: async url => ({ok: true, json: async () => structuredClone(context.fixtures[url] || context.stateIn || {})}),
    fixtures: {}, stateIn: {},
  });
  vm.runInContext(source, context);
  await new Promise(resolve => setImmediate(resolve));
  const run = expression => vm.runInContext(expression, context);
  const populate = next => {
    context.stateIn = next;
    run('state={...structuredClone(empty), ...stateIn}');
  };
  return {run, populate};
}

const ready = {
  status: 'ok', source: 'ledger', stale: false, pnl_basis: 'net', fees_known: true,
  count: 20, wins: 7, losses: 13, win_rate_pct: 35, avg_win_usd: 0.39, avg_loss_usd: -0.48,
  expectancy_usd: -0.17, realized_usd: -3.43, realized_krw: -4586, gross_usd: -1.99,
  fees_usd: 1.44, fees_krw: 1926, fee_share_of_abs_net_pct: 42, fee_share_of_abs_gross_pct: 72.4,
  unrealized_usd: 0.85, unrealized_krw: 1190, unrealized_status: 'known', unrealized_stale: false,
  positions_count: 2, krw_basis: 'per_trade', message: '실현손익 장부의 완결 거래입니다.',
  callouts: [{code: 'fee_share_of_loss', text: '수수료가 순손실의 42%입니다.'}, {code: 'stops_all_losses', text: '손절 7건은 모두 손실입니다.'}],
  exit_groups: [{key: 'stop', label: '손절', count: 7, net_usd: -5.07, sample_limited: true}],
  stops: {count: 7, all_losses: true, trades: [{exit_date: '2026-12-10', symbol: 'XERS', basis_usd: -0.66, fee_usd: 0.09, actual_over_planned: 0.89, reasons: ['fixed_stop_loss']}]},
};

test('overview shows ledger figures, stops, positions, and signals', async () => {
  const app = await browser();
  app.populate({
    connected: true, stale: false,
    positions: [{symbol: 'SPYM', qty: 1, entry: 80, value: 81, pnl: 1}],
    decisions: [{symbol: 'SPYM', action: 'hold', status: 'watching', explanation: '매수 조건을 기다립니다.'}],
    strategy_modes: {active_etf_core_mode: false, active_phase1_guard: true},
  });
  app.run('performanceLoaded=true;performanceError="";performanceView=' + JSON.stringify(ready));
  const html = app.run('overview()');
  assert.match(html, /data-testid="performance-board"/);
  assert.match(html, /data-state="ready"/);
  assert.match(html, /실현 손익/);
  assert.match(html, /평가 손익/);
  assert.match(html, /42\.0<small>%/);
  assert.match(html, /35\.0<small>%/);
  assert.match(html, /평균 이익/);
  assert.match(html, /평균 손실/);
  assert.match(html, /id="stop-history"/);
  assert.match(html, /XERS/);
  assert.match(html, /fixed_stop_loss/);
  assert.match(html, /data-code="stops_all_losses"/);
  assert.match(html, /id="signal-status"/);
  assert.match(html, /Phase 1 켜짐/);
  assert.match(html, /SPYM/);
  assert.match(html, /실제 보유 종목/);
  assert.doesNotMatch(source, /-3\.43/);
});

test('loading, empty, error, and stale states stay explicit', async () => {
  const app = await browser();
  app.populate({connected: false, positions: [], decisions: []});
  app.run('performanceLoaded=false');
  assert.match(app.run('performanceBoard()'), /data-state="loading"/);
  app.run('performanceLoaded=true;performanceView={status:"empty",message:"장부가 없습니다.",unrealized_status:"unavailable",unrealized_usd:null,unrealized_krw:null}');
  assert.match(app.run('performanceBoard()'), /data-state="empty"/);
  assert.match(app.run('performanceBoard()'), /계좌 보유를 조회하지 않았습니다/);
  app.run('performanceView={status:"error",message:"형식 오류"};performanceError=""');
  assert.match(app.run('performanceBoard()'), /data-state="error"/);
  assert.match(app.run('performanceBoard()'), /다시 읽기/);
  app.run('performanceError="연결 실패";performanceView=null');
  assert.match(app.run('performanceBoard()'), /연결 실패/);
  app.run('performanceError="";performanceView=' + JSON.stringify({...ready, stale: true}));
  assert.match(app.run('performanceBoard()'), /data-stale="true"/);
  assert.match(app.run('performanceBoard()'), /이전 기록/);
  app.populate({connected: true, stale: true, decisions: [], positions: []});
  assert.match(app.run('signalStatus()'), /data-stale="true"/);
  assert.match(app.run('signalStatus()'), /최근 판단 기록이 없습니다/);
});

test('insight cards stack on a narrow screen', () => {
  assert.match(css, /@media\(max-width:650px\)\{[^}]*\.insight-grid\{grid-template-columns:1fr/);
  assert.match(css, /@media\(max-width:900px\)\{\.insight-grid\{grid-template-columns:1fr 1fr\}/);
});
