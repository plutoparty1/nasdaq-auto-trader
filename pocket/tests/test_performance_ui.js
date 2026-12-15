'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/app.js'), 'utf8');
const css = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/styles.css'), 'utf8');
const pageHtml = fs.readFileSync(path.join(__dirname, '../nasdaq_auto_trader/web_assets/index.html'), 'utf8');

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
  period_from: '2026-09-23', period_to: '2026-12-10',
  count: 20, wins: 7, losses: 13, win_rate_pct: 35, avg_win_usd: 0.39, avg_loss_usd: -0.48, avg_win_krw: 522, avg_loss_krw: -634,
  expectancy_usd: -0.17, expectancy_krw: -229, payoff_ratio: 0.83, profit_factor: 0.45, gross_win_usd: 2.7492, gross_loss_usd: -6.1774, median_usd: -0.095, median_krw: -127, realized_usd: -3.43, realized_krw: -4586, gross_usd: -1.99,
  fees_usd: 1.44, fees_krw: 1926, avg_fee_usd: 0.072, fee_share_of_abs_net_pct: 42, fee_share_of_abs_gross_pct: 72.4, loss_fees_usd: 1.13, loss_fee_share_pct: 78.5,
  unrealized_usd: 0.85, unrealized_krw: 1190, unrealized_status: 'known', unrealized_stale: false,
  positions_count: 2, file: 'pnl_ledger.json', krw_basis: 'per_trade', message: '실현손익 장부의 완결 거래입니다.',
  callouts: [{code: 'fee_share_of_loss', text: '수수료가 순손실의 42%입니다.'}, {code: 'stops_all_losses', text: '손절 7건은 모두 손실입니다.'}, {code: 'trailing_all_wins', text: '트레일링은 이익입니다.'}, {code: 'same_day_all_losses', text: '당일 청산은 손실입니다.'}, {code: 'worst_month', text: '2026-11이 가장 낮습니다.'}],
  exit_groups: [{key: 'stop', label: '손절', count: 7, net_usd: -5.07, net_krw: -6800, sample_limited: true}],
  hold_groups: [{key: 'same_day', label: '당일 청산', count: 5, win_rate_pct: 0, net_usd: -2.54, fees_usd: 0.39, sample_limited: true}],
  months: [{key: '2026-10', label: '2026-10', count: 3, win_rate_pct: 33.3, net_usd: 0.2, net_krw: 270, fees_usd: 0.18, sample_limited: true},{key: '2026-11', label: '2026-11', count: 8, win_rate_pct: 37.5, net_usd: -3.53, net_krw: -4700, fees_usd: 0.51, sample_limited: true}],
  symbols: [{key: 'AGNC', label: 'AGNC', count: 1, win_rate_pct: 0, net_usd: -1.59, fees_usd: 0.07, sample_limited: true}],
  entry_signals: [{key: 'long_regime_up', label: 'long_regime_up', count: 16, win_rate_pct: 43.8, net_usd: -2.8, fees_usd: 0.96, sample_limited: false}],
  entry_scores: [{key: 's7_8', label: '7~8점', count: 7, win_rate_pct: 28.6, net_usd: -2.95, fees_usd: 0.2, sample_limited: true}],
  entry_combinations: [{key: 'ema_trend,long_regime_up', label: 'ema_trend, long_regime_up', count: 3, win_rate_pct: 0, net_usd: -2.94, fees_usd: 0.25, sample_limited: true}],
  stops: {count: 7, all_losses: true, net_usd: -5.07, trades: [{exit_date: '2026-12-10', symbol: 'XERS', basis_usd: -0.66, net_krw: -871, fee_usd: 0.09, actual_over_planned: 0.89, reasons: ['fixed_stop_loss']}]},
  extremes: {best: {symbol: 'WEN', exit_date: '2026-12-02', exit_label: '익절', exit_class: 'take_profit', net_usd: 1.3, net_krw: 1726}, worst: {symbol: 'AGNC', exit_date: '2026-11-17', exit_label: '손절', exit_class: 'stop', net_usd: -1.585, net_krw: -2118, share_of_abs_net_pct: 46.2}},
  losing_streak: {count: 5, from: '2026-11-17', to: '2026-11-20'},
  win_hold: {count: 7, days: 8.1}, loss_hold: {count: 9, days: 5},
};

test('decorative navigation marks are hidden from assistive tech', () => {
  assert.match(pageHtml, /<span aria-hidden="true">◫<\/span> 한눈에 보기/);
  assert.match(pageHtml, /href="#performance-board">손익으로 이동/);
  assert.match(css, /\.skip\+\.skip:focus\{left:148px\}/);
  assert.match(css, /@media print\{\.sidebar,\.topbar,#toast,\.to-top,\.skip\{display:none!important\}/);
  assert.match(pageHtml, /<span aria-hidden="true">≡<\/span> 비교/);
  assert.match(pageHtml, /class="status-dot" aria-hidden="true"/);
  assert.match(pageHtml, /class="small-icon" aria-hidden="true"/);
});

test('overview shows ledger figures, stops, positions, and signals', async () => {
  const app = await browser();
  app.populate({
    connected: true, stale: false,
    last_scan: '2026-12-15T00:30:00Z',
    positions: [{symbol: 'SPYM', qty: 1, entry: 80, value: 80.85, pnl: 0.85}],
    decisions: [{symbol: 'SPYM', action: 'hold', status: 'watching', explanation: '매수 조건을 기다립니다.'}],
    strategy_modes: {active_etf_core_mode: false, active_phase1_guard: true},
  });
  app.run('performanceLoaded=true;performanceError="";performanceView=' + JSON.stringify(ready));
  const html = app.run('overview()');
  assert.match(html, /data-testid="performance-board"/);
  assert.match(html, /class="sr-only">2026-09-23~2026-12-10 78일/);
  assert.equal(app.run('pageTitle()'), '나스닥 포켓 · 2026-09-23~2026-12-10');
  app.run('page="compare"');
  assert.equal(app.run('pageTitle()'), '나스닥 포켓 · 비교');
  app.run('page="settings"');
  assert.equal(app.run('pageTitle()'), '나스닥 포켓 · 예산 설정');
  app.run('page="overview"');
  assert.match(html, /data-state="ready"/);
  assert.match(html, /data-action="reload-insights" title="장부와 비교 파일을 다시 읽습니다\. 주문하지 않습니다\.">다시 읽기/);
  assert.match(html, /data-action="copy-headline" title="지금 장부의 손익 문장을 복사합니다\.">문장 복사/);
  assert.match(html, /data-action="download-performance" title="계산된 손익 요약을 JSON으로 저장합니다\. 주문하지 않습니다\.">요약 저장/);
  assert.match(html, /data-action="print-page" title="이 화면을 인쇄합니다\. 접힌 목록을 엽니다\.">인쇄/);
  assert.match(source, /window\.print\(\)/);
  assert.match(source, /beforeprint/);
  assert.match(source, /afterprint/);
  assert.match(html, /data-action="download-stops" title="지금 보이는 손절을 CSV로 저장합니다\.">손절 저장/);
  assert.match(source, /나스닥포켓-손절\.csv/);
  assert.match(app.run('stopCsv(performanceView)'), /^\uFEFF청산일,종목,보유일/);
  assert.match(app.run('stopCsv(performanceView)'), /2026-12-10,XERS/);
  assert.equal(app.run('stopCsv({stops:{trades:[]}})'), '');
  assert.equal(app.run('csvCell("=cmd")'), '"=cmd"');
  assert.equal(app.run('headlineText(performanceView)'), '2026-09-23~2026-12-10 78일 주당 1.8건 종목 1개 실현 -$3.43 (-4,586원), 평가 +$0.85 (+1,190원), 승률 35.0%, 기대값 -$0.17 (-229원), 수수료 비중 42.0% (건당 $0.07), 손익비 0.83, 이익합/손실합 0.45 (이익합 +$2.75, 손실합 -$6.18), 중앙값 -$0.10 (-127원), 최대 이익 WEN, 최대 손실 AGNC, 최장 연속 손실 5건, 이익 보유 8.1일, 손실 보유 5.0일, 최저 월 2026-11, 최고 월 2026-10, 손절 7건 (35%).');
  assert.equal(app.run('headlineText({status:"empty"})'), '');
  app.run('performanceView={...performanceView,scratches:2}');
  assert.match(app.run('headlineText(performanceView)'), /승률 35\.0%, 기대값 -\$0\.17 \(-229원\), 본전 2건, 수수료/);
  app.run('performanceView={...performanceView,scratches:0}');
  app.run('navigator={clipboard:{text:"",async writeText(value){this.text=value}}}');
  await app.run('act("copy-headline")');
  assert.equal(app.run('navigator.clipboard.text'), '2026-09-23~2026-12-10 78일 주당 1.8건 종목 1개 실현 -$3.43 (-4,586원), 평가 +$0.85 (+1,190원), 승률 35.0%, 기대값 -$0.17 (-229원), 수수료 비중 42.0% (건당 $0.07), 손익비 0.83, 이익합/손실합 0.45 (이익합 +$2.75, 손실합 -$6.18), 중앙값 -$0.10 (-127원), 최대 이익 WEN, 최대 손실 AGNC, 최장 연속 손실 5건, 이익 보유 8.1일, 손실 보유 5.0일, 최저 월 2026-11, 최고 월 2026-10, 손절 7건 (35%).');
  assert.match(source, /나스닥포켓-실현손익\.json/);
  assert.match(app.run('prettyJson(JSON.stringify({a:1}))'), /\n  "a": 1\n/);
  assert.equal(app.run('prettyJson("not-json")'), 'not-json');
  assert.match(html, /실현 손익/);
  assert.match(html, /title="매도금액에서 매수금액과 수수료를 뺀 값"/);
  assert.match(html, /<summary>이 숫자의 뜻<\/summary>/);
  assert.match(html, /종목 수는 완결 거래가 있는 종목 수입니다/);
  assert.match(html, /7일 미만이면 적지 않습니다/);
  assert.match(html, /이익은 초록과 \+이고, 손실은 붉은색과 −입니다/);
  assert.match(html, /청산 유형의 비율은 완결 거래 수 기준입니다/);
  assert.match(html, /손절 수수료 비중은 손절 수수료 합을 손절 합의 절대값으로 나눈 값입니다/);
  assert.match(html, /트레일링이 모두 이익일 때만 보여 줍니다/);
  assert.match(html, /20건 기준 · 승 7 · 패 13 · 평균 이익/);
  assert.doesNotMatch(html, /본전 0/);
  app.run('performanceView={...performanceView,scratches:2}');
  assert.match(app.run('performanceBoard()'), /승 7 · 패 13 · 본전 2 · 평균 이익/);
  app.run('performanceView={...performanceView,scratches:0}');
  assert.doesNotMatch(html, /저장된 비교</);
  app.run('comparisonView={status:"ok"}');
  assert.match(app.run('performanceBoard()'), /href="#compare">저장된 비교</);
  app.run('comparisonView={status:"partial"}');
  assert.match(app.run('performanceBoard()'), /저장된 비교</);
  app.run('comparisonView=null');
  assert.match(html, /본전도 분모에 들어갑니다/);
  assert.match(html, /data-jump="performance-board">실현손익 요약/);
  assert.match(html, /2026-09-23~2026-12-10 이 장부의 실현 -4,586원/);
  app.run('const savedGoal=performanceView;performanceView={status:"ok",pnl_basis:"net",realized_krw:null}');
  assert.equal(app.run('goalLedgerNote()'), '');
  app.run('performanceView=savedGoal');
  assert.match(html, /중앙값<\/span> \$-0\.10 \(-127원\)/);
  assert.match(html, /title="완결 거래를 손익 순으로 놓았을 때 가운데 값입니다\."/);
  assert.match(html, /기대값<\/span> \$-0\.17 \(-229원\)/);
  assert.match(html, /title="완결 거래 손익의 평균입니다\."/);
  assert.match(html, /평가 손익/);
  assert.match(html, /title="증권사 조회 평가손익입니다\. 실현손익 장부와 다른 시점일 수 있습니다\."/);
  assert.match(html, /42\.0<span class="unit">%/);
  assert.match(html, /title="수수료를 순손익의 절대값으로 나눈 값"/);
  assert.match(html, /손실 거래 \$1\.13 · 78\.5%/);
  assert.match(html, /건당 \$0\.07 \(96원\)/);
  assert.match(html, /35\.0<span class="unit">%/);
  assert.match(html, /title="이익 건수를 완결 거래 수로 나눈 값입니다\. 본전도 분모에 들어갑니다\."/);
  assert.match(html, /20건 기준 · 승 7 · 패 13 · 평균 이익 \$0\.39 \(\+522원\) · 평균 손실 \$-0\.48 \(-634원\)/);
  assert.doesNotMatch(html, /승률<\/span> <span class="pill amber">/);
  app.run('performanceView={...performanceView,sample_limited:true,count:3,wins:1,losses:2}');
  assert.match(app.run('performanceBoard()'), /승률<\/span> <span class="pill amber" title="완결 거래가 10건 미만입니다\.">표본 부족/);
  app.run('performanceView=' + JSON.stringify(ready));
  assert.match(html, /이익합\/손실합<\/span> 0\.45 · 이익합 \+\$2\.75 · 손실합 \$-6\.18/);
  assert.match(html, /title="평균 이익을 평균 손실의 절대값으로 나눈 값"/);
  assert.match(html, /title="이익 합을 손실 합의 절대값으로 나눈 값"/);
  assert.match(html, /class="card-actions"/);
  assert.match(css, /#performance-board>\.card-top\{align-items:flex-start\}/);
  assert.match(css, /\.compare-grid \.card-top h2\{white-space:nowrap\}/);
  assert.match(html, /class="share-bar"/);
  assert.doesNotMatch(html, /수수료가 순손익의 절대값보다 큽니다/);
  app.run('performanceView={...performanceView,fee_share_of_abs_net_pct:150,fees_known:true}');
  assert.match(app.run('performanceBoard()'), /수수료가 순손익의 절대값보다 큽니다/);
  app.run('performanceView=' + JSON.stringify(ready));
  assert.match(html, /가장 큰 이익/);
  assert.match(html, /WEN · 2026-12-02 · 익절/);
  assert.match(html, /가장 큰 손실/);
  assert.match(html, /AGNC · 2026-11-17 · 손절 · 순손실의 46\.2%/);
  assert.match(html, /data-symbol-focus="AGNC" aria-label="AGNC 손절 보기">이 종목 손절/);
  assert.doesNotMatch(html, /data-symbol-focus="WEN"/);
  assert.match(html, /가장 긴 연속 손실 5건 · 2026-11-17 ~ 2026-11-20/);
  assert.match(html, /기록된 보유일 평균 이익 8\.1일 \(7건\) · 손실 5\.0일 \(9건\)/);
  const only = app.run('extremeCards({extremes:{best:{symbol:"WEN",exit_date:"2026-12-02",exit_label:"익절",net_usd:1.3,net_krw:1726},worst:{symbol:"WEN",exit_date:"2026-12-02",exit_label:"익절",net_usd:1.3,net_krw:1726}}})');
  assert.match(only, /유일한 완결 거래/);
  assert.doesNotMatch(only, /가장 큰 손실/);
  assert.match(html, /width:42%/);
  assert.match(html, /평균 이익/);
  assert.match(html, /평균 손실/);
  assert.match(html, /손익비<\/span> 0\.83/);
  assert.match(html, /수수료 전 \$-1\.99/);
  assert.match(html, /2026-09-23 ~ 2026-12-10 · 78일 간격/);
  assert.match(html, /20건 · <span title="완결 거래가 있는 종목 수입니다\.">종목<\/span> 1개 · 주당 1\.8건/);
  assert.equal(app.run('perWeek({count:3,period_from:"2026-12-01",period_to:"2026-12-03"})'), '');
  assert.equal(app.run('spanDays("2026-09-23","2026-12-10")'), 78);
  assert.equal(app.run('spanDays("2026-12-10","2026-09-23")'), '');
  assert.match(html, /장부 기준/);
  assert.match(html, /pnl_ledger\.json/);
  assert.match(html, /확인 시각이 없습니다/);
  assert.match(html, /원화는 장부에 적힌 값입니다/);
  assert.match(html, /월별 실현손익/);
  assert.match(html, /2026-11/);
  assert.match(html, /class="month-bars"/);
  assert.match(css, /\.month-bars\{[^}]*grid-column:1\/-1/);
  assert.match(css, /\.breakdown-grid>\.jump-row\{grid-column:1\/-1\}/);
  assert.match(html, /class="neg"/);
  assert.match(html, /-4,700원/);
  assert.match(html, /당일 청산/);
  assert.match(html, />5 · 25%</);
  assert.match(html, />8 · 40%</);
  assert.match(html, />1 · 5%</);
  assert.match(html, /장기 이평 위\(long_regime_up\)<\/b> <span class="tiny" title="이 행은 10건 미만입니다.">표본 부족<\/span><\/td><td data-label="거래">3 · 15%/);
  assert.match(html, />7 · 35%</);
  assert.match(html, /장기 이평 위<\/span><\/b><\/td><td data-label="거래">16<\/td>/);
  assert.match(html, /AGNC/);
  assert.match(html, /data-label="종목"/);
  assert.match(html, /aria-label="AGNC \$-1\.59"/);
  assert.match(html, /종목별 실현손익 <span class="count">1<\/span>/);
  assert.match(html, /<caption class="sr-only">종목별 실현손익<\/caption>/);
  assert.match(html, /data-label="순손익"/);
  assert.match(css, /\.breakdown td::before\{content:attr\(data-label\)/);
  assert.match(html, /title="long_regime_up">장기 이평 위/);
  assert.equal(app.run('gloss("volume_confirmation 4건")'), '거래량 확인(volume_confirmation) 4건');
  assert.equal(app.run('gloss("custom_signal")'), 'custom_signal');
  assert.match(html, /7~8점/);
  assert.match(html, /신호 조합/);
  assert.match(html, /한 행에만/);
  assert.match(html, /여러 신호에 집계/);
  assert.match(html, /전체 대비 비율은 적지 않습니다/);
  assert.match(html, /id="stop-history"/);
  assert.match(html, /<caption class="sr-only">손절 이력<\/caption>/);
  assert.match(html, /<caption class="sr-only">실제 보유 종목<\/caption>/);
  assert.match(css, /\.sr-only\{position:absolute/);
  assert.match(pageHtml, /data-action="to-top">맨 위/);
  assert.match(source, /action==='to-top'/);
  assert.match(css, /@media\(max-width:650px\)\{\.to-top\{left:auto;right:16px;bottom:84px\}#toast\{bottom:132px\}/);
  assert.match(html, /data-jump="stop-history"/);
  assert.match(html, /data-jump="positions"/);
  assert.match(html, /data-jump="performance-board"/);
  assert.doesNotMatch(html, /href="#stop-history"/);
  assert.match(html, /data-label="종목"/);
  assert.match(html, /data-label="평가손익"/);
  assert.match(html, /\+\$0\.85 \(\+1\.1%\) · \+1,190원/);
  assert.doesNotMatch(html, /조회 시점이 다를 수 있습니다/);
  assert.match(html, /원가 대비입니다/);
  assert.match(html, /평가 조회/);
  assert.match(css, /#stop-history td::before,#positions td::before\{content:attr\(data-label\)/);
  assert.match(html, /XERS/);
  assert.match(html, /title="fixed_stop_loss">고정 손절/);
  assert.match(html, /aria-label="XERS 손절 \$-0\.66"/);
  assert.match(html, /손절 합계 -\$5\.07는 순손실 -\$3\.43보다 큽니다\. 다른 청산이 손절 합계의 32\.3%를 메웠습니다/);
  assert.match(html, /\$-0\.66 · -871원/);
  assert.match(app.run('stopCsv(performanceView)'), /손익KRW/);
  assert.match(app.run('stopCsv(performanceView)'), /"-0\.66","-871"/);
  app.run('symbolFocus="QQQ"');
  assert.equal(app.run('stopCsv(performanceView)'), '');
  assert.doesNotMatch(app.run('stopHistory(performanceView)'), /손절 저장/);
  app.run('symbolFocus=""');
  const named = app.run('reasonText(["atr_stop_loss","custom_exit"])');
  assert.match(named, /title="atr_stop_loss">ATR 손절/);
  assert.match(named, /title="custom_exit">custom_exit/);
  assert.match(app.run('stopCsv(performanceView)'), /fixed_stop_loss,고정 손절/);
  assert.match(app.run('stopCsv(performanceView)'), /사유표시/);
  assert.match(html, /data-code="stops_all_losses"/);
  assert.match(html, /손절 7 · 35% · \$-5\.07 · -6,800원/);
  assert.match(html, /비율은 완결 거래 수 기준입니다/);
  assert.match(html, /title="이 청산 유형은 10건 미만입니다\.">손절 7/);
  assert.doesNotMatch(html, /반을 넘습니다/);
  assert.match(app.run('exitMajority({count:10,exit_groups:[{key:"stop",label:"손절",count:6,net_usd:-1}]})'), /손절 60%로 완결 거래의 반을 넘습니다/);
  const chips = app.run('exitChips({count:10,exit_groups:[{key:"trailing",label:"트레일링",count:2,net_usd:1},{key:"stop",label:"손절",count:6,net_usd:-1}]})');
  assert.ok(chips.indexOf('손절') < chips.indexOf('트레일링'));
  assert.match(html, /다른 관찰 1/);
  assert.match(html, /<h3>먼저 볼 점 <span class="count">4<\/span><\/h3>/);
  app.run('const savedCalls=performanceView.callouts;performanceView={...performanceView,callouts:[]}');
  assert.doesNotMatch(app.run('performanceBoard()'), /먼저 볼 점/);
  app.run('performanceView={...performanceView,callouts:savedCalls}');
  assert.match(html, /data-code="worst_month"/);
  assert.match(html, /id="signal-status"/);
  assert.match(app.run('signalStatus()'), /조회 12\. 15\./);
  app.run('const realNow=Date.now;Date.now=()=>Date.parse("2026-12-15T06:00:00Z")');
  assert.match(app.run('signalStatus()'), /· 6시간 전/);
  assert.match(app.run('positionsTable()'), /증권사 조회 기준 · 6시간 전/);
  assert.match(app.run('performanceBoard()'), /평가 조회 .+ · 6시간 전/);
  app.run('Date.now=realNow');
  app.run('state.decisions=' + JSON.stringify(Array.from({length: 6}, (_, index) => ({symbol: 'S' + index, action: 'hold', status: 'watching', explanation: '대기'}))));
  assert.match(app.run('signalStatus()'), /최근 5건만 보여 줍니다\. 전체 6건은 <a href="#candidates">판단 기록<\/a>에 있습니다/);
  assert.doesNotMatch(app.run('signalStatus()'), />S0</);
  app.run('state.decisions=' + JSON.stringify([{symbol: 'SPYM', action: 'hold', status: 'watching', explanation: '매수 조건을 기다립니다.'}]));
  assert.match(html, /Phase 1 켜짐/);
  assert.match(html, /SPYM/);
  assert.match(html, /\(\+1\.1%\)/);
  assert.equal(app.run('positionReturn({pnl:1,value:81})'), ' (+1.3%)');
  assert.equal(app.run('positionReturn({pnl:-0.5,value:6.9})'), ' (-6.8%)');
  assert.equal(app.run('positionReturn({pnl:1})'), '');
  assert.match(html, /실제 보유 종목/);
  assert.doesNotMatch(html, /평가손익이 작은 종목부터/);
  app.populate({connected: true, positions: [{symbol: 'AAA', qty: 1, entry: 10, value: 12, pnl: 2}, {symbol: 'ZZZ', qty: 1, entry: 10, value: 8, pnl: -2}]});
  const held = app.run('positionsTable()');
  assert.ok(held.indexOf('ZZZ') < held.indexOf('AAA'));
  assert.match(held, /role="status">평가손익이 작은 종목부터 보여 줍니다/);
  assert.ok(html.indexOf('id="stop-history"') < html.indexOf('실제 보유 종목'));
  assert.ok(html.indexOf('실제 보유 종목') < html.indexOf('월별 실현손익'));
  assert.doesNotMatch(source, /-3\.43/);
});

test('loading, empty, error, and stale states stay explicit', async () => {
  const app = await browser();
  app.populate({connected: false, positions: [], decisions: []});
  app.run('performanceLoaded=false');
  assert.match(app.run('performanceBoard()'), /data-state="loading"/);
  assert.match(app.run('performanceBoard()'), /aria-busy="true"/);
  assert.equal((app.run('performanceBoard()').match(/insight-card skeleton/g) || []).length, 4);
  assert.match(css, /@keyframes skeleton-pulse/);
  assert.match(css, /prefers-reduced-motion:no-preference/);
  app.run('performanceLoaded=true;performanceView={status:"empty",message:"장부가 없습니다.",unrealized_status:"unavailable",unrealized_usd:null,unrealized_krw:null}');
  assert.match(app.run('performanceBoard()'), /data-state="empty" role="status"/);
  assert.match(app.run('performanceBoard()'), /손절 이력을 이 칸에 계산합니다/);
  app.run('comparisonLoaded=true;comparisonView={status:"empty"}');
  assert.match(app.run('performanceBoard()'), /저장된 비교 결과도 없습니다/);
  assert.match(app.run('performanceBoard()'), /href="#compare"/);
  app.run('comparisonView=null;comparisonLoaded=false');
  assert.match(app.run('performanceBoard()'), /다시 읽기/);
  assert.match(app.run('performanceBoard()'), /계좌 보유를 조회하지 않았습니다/);
  app.run('performanceView={status:"error",message:"형식 오류",detail:"pnl_identity"};performanceError=""');
  assert.match(app.run('performanceBoard()'), /data-state="error" role="alert"/);
  assert.match(app.run('performanceBoard()'), /이 오류에서는 손익 숫자를 만들지 않습니다/);
  assert.match(app.run('performanceBoard()'), /총손익, 수수료, 순손익이 서로 맞지 않습니다/);
  assert.match(app.run('performanceBoard()'), /<summary>오류 코드<\/summary>/);
  assert.match(app.run('performanceBoard()'), /pnl_identity/);
  assert.match(app.run('performanceBoard()'), /다시 읽기/);
  app.run('performanceError="연결 실패";performanceView=null');
  assert.match(app.run('performanceBoard()'), /연결 실패/);
  app.run('performanceError="";performanceView=' + JSON.stringify({...ready, krw_basis: 'fallback_fx', fx_krw: 1400}));
  assert.match(app.run('performanceBoard()'), /화면 환율 1,400\.00원/);
  assert.match(app.run('performanceBoard()'), /data-action="show-fx">원화 표시용 환율/);
  assert.match(source, /name="fx_krw"/);
  app.run('performanceError="";performanceView=' + JSON.stringify({...ready, source: 'fills', file: null, stale: false, pnl_basis: 'gross_before_fees'}));
  assert.match(app.run('performanceBoard()'), /체결 추정/);
  app.run('performanceView={...performanceView, scratches:2, status:"ok", pnl_basis:"net"}');
  assert.match(app.run('performanceBoard()'), /무 2/);
  app.run('performanceError="";performanceView=' + JSON.stringify({...ready, stale: true}));
  assert.match(app.run('performanceBoard()'), /data-stale="true"/);
  assert.match(app.run('performanceBoard()'), /이전 · 장부 기준/);
  assert.equal(app.run('ageLabel("2026-12-14T00:00:00Z", Date.parse("2026-12-15T06:00:00Z"))'), '30시간 전');
  assert.equal(app.run('ageLabel("2026-12-15T07:00:00Z", Date.parse("2026-12-15T06:00:00Z"))'), '확인 시각이 미래');
  assert.equal(app.run('ageLabel("2026-12-01T06:00:00Z", Date.parse("2026-12-15T06:00:00Z"))'), '14일 전');
  assert.equal(app.run('ageLabel("2026-12-13T07:00:00Z", Date.parse("2026-12-15T06:00:00Z"))'), '47시간 전');
  assert.equal(app.run('ageLabel("2026-12-13T06:00:00Z", Date.parse("2026-12-15T06:00:00Z"))'), '2일 전');
  app.run('const realNow=Date.now;Date.now=()=>Date.parse("2026-12-15T06:00:00Z");performanceView={...performanceView,stale:true,checked_at:"2026-12-14T00:00:00Z"}');
  assert.match(app.run('performanceBoard()'), /30시간 전 · 장부 기준/);
  assert.match(app.run('performanceBoard()'), /확인 .+ · 30시간 전/);
  assert.match(app.run('headlineText(performanceView)'), /손절 7건 \(35%\)\. \(30시간 전\)$/);
  app.run('page="overview"');
  assert.equal(app.run('pageTitle()'), '나스닥 포켓 · 2026-09-23~2026-12-10 · 이전 기록');
  app.run('Date.now=realNow');
  app.populate({connected: true, stale: true, decisions: [], positions: []});
  assert.match(app.run('signalStatus()'), /data-stale="true"/);
  assert.match(app.run('signalStatus()'), /최근 판단 기록이 없습니다/);
});

test('insight cards and the comparison view stack on a narrow screen', () => {
  assert.match(css, /@media\(max-width:650px\)\{[^}]*\.insight-grid,\.compare-grid\{grid-template-columns:1fr/);
  assert.match(css, /@media\(max-width:650px\)\{[\s\S]*\.month-bar\{grid-template-columns:minmax\(88px,max-content\) minmax\(0,1fr\)\}/);
  assert.match(css, /#stop-history tfoot td:empty,#positions tfoot td:empty\{display:none\}/);
  assert.match(css, /@media\(max-width:900px\)\{\.insight-grid\{grid-template-columns:1fr 1fr\}/);
  assert.match(css, /@media print\{\.sidebar,\.topbar,#toast,\.to-top,\.skip\{display:none!important\}/);
});

test('a stop that beat its plan is marked as a loss in the ratio column', async () => {
  const app = await browser();
  app.populate({connected: true});
  const html = app.run('stopHistory({stops:{count:1,all_losses:true,trades:[{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1.59,fee_usd:0.07,actual_over_planned:1.63,reasons:["fixed_stop_loss"]}]}})');
  assert.match(html, /data-label="실제\/계획" class="negative"/);
  assert.match(html, /title="계획보다 큰 손실"/);
  const held = app.run('stopHistory({stops:{count:1,all_losses:true,trades:[{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-0.66,fee_usd:0.09,hold_days:0,actual_over_planned:0.89,reasons:["fixed_stop_loss"]}]}})');
  assert.match(held, /data-label="보유">0일/);
  assert.match(held, /당일 1/);
  app.run('stopFilter="day"');
  const sameDay = app.run('stopHistory({stops:{count:2,all_losses:true,trades:[{symbol:"XERS",hold_days:0,basis_usd:-0.66,reasons:["fixed_stop_loss"]},{symbol:"AGNC",hold_days:6,basis_usd:-1.59,reasons:["fixed_stop_loss"]}]}})');
  assert.match(sameDay, /XERS/);
  assert.doesNotMatch(sameDay, /AGNC/);
  assert.match(sameDay, /aria-pressed="true"/);
  app.run('stopFilter="all"');
  app.run('stopFilter="over"');
  const filtered = app.run('stopHistory({stops:{count:2,all_losses:true,trades:[{symbol:"AGNC",actual_over_planned:1.63,reasons:["fixed_stop_loss"]},{symbol:"XERS",actual_over_planned:0.89,reasons:["fixed_stop_loss"]}]}})');
  assert.match(filtered, /aria-pressed="true"/);
  assert.match(filtered, /AGNC/);
  assert.doesNotMatch(filtered, /XERS/);
  app.run('stopFilter="all";symbolFocus="";monthFocus=""');
  const foot = app.run('stopHistory({stops:{count:2,all_losses:true,trades:[{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1.59,net_krw:-2118,fee_usd:0.07,actual_over_planned:1.63,reasons:["fixed_stop_loss"]},{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-0.66,net_krw:-871,fee_usd:0.09,actual_over_planned:0.89,reasons:["fixed_stop_loss"]}]}})');
  assert.match(foot, /<tfoot>/);
  assert.match(foot, /합계 2건/);
  assert.match(foot, /\$-2\.25 · -2,989원/);
  const official = app.run('stopHistory({stops:{count:2,all_losses:true,net_usd:-2.2,trades:[{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1.59,fee_usd:0.07,reasons:["fixed_stop_loss"]},{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-0.66,fee_usd:0.09,reasons:["fixed_stop_loss"]}]}})');
  assert.match(official, /\$-2\.20/);
  const feeShare = app.run('stopHistory({stops:{count:2,all_losses:true,net_usd:-2.25,trades:[{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1.59,fee_usd:0.1,reasons:["fixed_stop_loss"]},{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-0.66,fee_usd:0.05,reasons:["fixed_stop_loss"]}]}})');
  assert.match(feeShare, /title="손절 수수료 합을 손절 합의 절대값으로 나눈 값입니다\.">손절 수수료는 손절 합의 6\.7%입니다\. 건당 \$0\.08\./);
  assert.equal(app.run('stopFeeBit({stops:{count:2,net_usd:-2,trades:[{fee_usd:0.1},{fee_usd:0.1}]}})'), ', 손절 수수료 10.0%');
  assert.equal(app.run('stopFeeBit({stops:{count:7,net_usd:-5,trades:[{fee_usd:0.1}]}})'), '');
  assert.equal(app.run('stopFeeBit({stops:{fee_share_of_abs_net_pct:10.3,count:1,trades:[]}})'), ', 손절 수수료 10.3%');
  assert.equal(app.run('trailingFeeBit({trailing:{all_wins:true,fee_share_of_abs_net_pct:13.8}})'), ', 트레일링 수수료 13.8%');
  assert.equal(app.run('trailingFeeBit({trailing:{all_wins:false,fee_share_of_abs_net_pct:13.8}})'), '');
  assert.match(app.run('officialStopFee({stops:{count:7,net_usd:-5.0681,fee_usd:0.52,fee_share_of_abs_net_pct:10.3}})'), /손절 합의 10\.3%입니다\. 건당 \$0\.07/);
  assert.match(app.run('trailingFeeNote({trailing:{all_wins:true,count:5,fee_usd:0.2,fee_share_of_abs_net_pct:13.8}})'), /트레일링 합의 13\.8%입니다\. 건당 \$0\.04/);
  assert.equal(app.run('trailingFeeNote({trailing:{all_wins:false,count:5,fee_usd:0.2,fee_share_of_abs_net_pct:13.8}})'), '');
  app.run('stopFilter="over"');
  assert.equal(app.run('officialStopFee({stops:{count:7,fee_usd:0.52,fee_share_of_abs_net_pct:10.3}})'), '');
  app.run('stopFilter="all"');
  assert.doesNotMatch(official, /합계는 지금 보이는 손절입니다/);
  app.run('stopFilter="over"');
  const narrowed = app.run('stopHistory({stops:{count:2,all_losses:true,trades:[{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1.5,fee_usd:0.1,actual_over_planned:1.2,reasons:["fixed_stop_loss"]},{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-1.2,fee_usd:0.1,actual_over_planned:1.1,reasons:["fixed_stop_loss"]}]}})');
  assert.match(narrowed, /합계는 지금 보이는 손절입니다/);
  app.run('stopFilter="all"');
  assert.match(foot, /\$0\.16/);
  assert.match(css, /#stop-history tfoot td\{font-weight:700/);
  assert.match(css, /#stop-history \.section-title\{flex-wrap:wrap/);
  app.run('stopFilter="all";stopSort="pnl"');
  const byLoss = app.run('stopHistory({stops:{count:2,all_losses:true,trades:[{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-0.66,actual_over_planned:0.89,reasons:["fixed_stop_loss"]},{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1.59,actual_over_planned:1.63,reasons:["fixed_stop_loss"]}]}})');
  assert.ok(byLoss.indexOf('AGNC') < byLoss.indexOf('XERS'));
  assert.match(byLoss, /data-stop-sort="pnl" aria-pressed="true"/);
  assert.match(byLoss, /aria-sort="ascending"/);
  assert.match(byLoss, /손익이 작은 순입니다/);
  assert.match(byLoss, /<span class="count">2<\/span>/);
  assert.doesNotMatch(byLoss, /<span class="count">2\/2<\/span>/);
  app.run('stopSort="date";symbolFocus="AGNC";monthFocus="2026-11";stopFilter="over"');
  assert.match(app.run('stopHistory({stops:{count:1,trades:[{symbol:"AGNC",exit_date:"2026-11-17",basis_usd:-1,reasons:["fixed_stop_loss"]}]}})'), /role="status">보는 중: AGNC · 2026-11 · 계획 초과\./);
  app.run('symbolFocus="";monthFocus="";stopFilter="all";stopSort="date"');
  const calm = app.run('stopHistory({stops:{count:1,all_losses:true,trades:[{symbol:"XERS",exit_date:"2026-12-10",basis_usd:-0.66,fee_usd:0.09,actual_over_planned:0.89,reasons:["fixed_stop_loss"]}]}})');
  assert.doesNotMatch(calm, /data-label="실제\/계획" class="negative"/);
});

test('choosing a symbol hides the other stop rows', async () => {
  const app = await browser();
  app.populate({connected: true});
  app.run('performanceLoaded=true;performanceError="";performanceView=' + JSON.stringify(ready));
  assert.match(app.run('overview()'), /data-symbol-focus="AGNC"/);
  assert.match(source, /symbolFocus=next&&symbolFocus===next/);
  app.run('symbolFocus="XERS"');
  const focused = app.run('stopHistory(performanceView)');
  assert.match(focused, /XERS 손절 1건을 보여 줍니다\. 다른 종목은 숨겼습니다/);
  assert.match(focused, /<span class="count">1\/7<\/span>/);
  assert.match(focused, /data-symbol-focus="XERS" aria-pressed="true"/);
  assert.match(focused, /data-symbol-focus=""/);
  app.run('symbolFocus="QQQ"');
  assert.match(app.run('stopHistory(performanceView)'), /이 종목의 손절은 없습니다/);
  assert.match(css, /\.text-button\{border:0/);
  app.run('symbolFocus="XERS";monthFocus="2026-11";stopFilter="over";stopSort="pnl"');
  assert.match(app.run('stopHistory(performanceView)'), /필터 지우기/);
  await app.run('act("reset-stops")');
  assert.equal(app.run('[symbolFocus,monthFocus,stopFilter,stopSort].join("|")'), '||all|date');
  const bars = app.run('monthBars([{key:"2026-10",label:"2026-10",count:1,net_usd:1},{key:"2026-11",label:"2026-11",count:1,net_usd:-1}])');
  assert.match(bars, /data-month-focus="2026-11"/);
  assert.match(bars, /막대 길이는 순손익의 절대값입니다/);
  assert.match(bars, /2026-11 · 1건 <em class="tag">최근<\/em>/);
  assert.match(bars, /aria-label="2026-11 1건 \$-1\.00"/);
  assert.match(bars, /<em class="tag">최저<\/em>/);
  assert.match(bars, /2026-10 · 1건 <em class="tag">최고<\/em>/);
  assert.match(app.run('holdBars([{label:"당일",count:5,net_usd:-2,win_rate_pct:0},{label:"4~10일",count:3,net_usd:1,win_rate_pct:33.3}])'), /당일 · 5건/);
  assert.match(app.run('holdBars([{label:"당일",count:5,net_usd:-2,win_rate_pct:0},{label:"4~10일",count:3,net_usd:1,win_rate_pct:33.3}])'), /title="승률 33\.3%"/);
  assert.match(app.run('holdBars([{label:"당일",count:5,net_usd:-2,net_krw:-2700},{label:"4~10일",count:3,net_usd:1,net_krw:1400}])'), /-2,700원/);
  assert.match(app.run('holdBars([{label:"당일",count:5,net_usd:-2},{label:"4~10일",count:3,net_usd:1}])'), /막대 길이는 순손익의 절대값입니다/);
  assert.equal(app.run('holdBars([{label:"당일",count:5,net_usd:-2}])'), '');
  const down = app.run('monthBars([{key:"2026-10",label:"2026-10",count:1,net_usd:-1},{key:"2026-11",label:"2026-11",count:1,net_usd:-2}])');
  assert.doesNotMatch(down, /최고/);
  assert.match(down, /최저/);
  app.run('monthFocus="2026-11"');
  assert.match(app.run('breakdownRows([{key:"2026-11",label:"2026-11",count:1,net_usd:-1}],"월")'), /class="picked"/);
  app.run('monthFocus=""');
  app.run('monthFocus="2026-11"');
  const month = app.run('stopHistory({stops:{count:2,all_losses:true,trades:[{symbol:"AGNC",exit_date:"2026-11-17",actual_over_planned:1,reasons:["fixed_stop_loss"]},{symbol:"XERS",exit_date:"2026-12-10",actual_over_planned:1,reasons:["fixed_stop_loss"]}]}})');
  assert.match(month, /2026-11 손절 1건을 보여 줍니다\. 다른 달은 숨겼습니다/);
  assert.match(month, /AGNC/);
  assert.doesNotMatch(month, /XERS/);
  assert.match(month, /data-month-focus=""/);
  app.run('monthFocus=""');
});

test('several positions show a total of value and unrealized P&L', async () => {
  const app = await browser();
  app.populate({connected: true, positions: [
    {symbol: 'SPYM', qty: 1, entry: 80, value: 81.15, pnl: 1.15},
    {symbol: 'XERS', qty: 1, entry: 7.4, value: 6.9, pnl: -0.5},
  ]});
  app.run('state.settings.fx_krw=1400');
  const html = app.run('positionsTable()');
  assert.match(html, /합계 2종목/);
  assert.match(html, /\$88\.05/);
  assert.match(html, /\+\$0\.65 \(\+0\.7%\) · \+910원/);
});

test('a position total that disagrees with the card is called out', async () => {
  const app = await browser();
  app.populate({connected: true, positions: [{symbol: 'SPYM', qty: 1, entry: 80, value: 81, pnl: 1}]});
  app.run('performanceLoaded=true;performanceView={status:"ok",unrealized_usd:0.2,pnl_basis:"net",fees_known:false,count:1,stops:{count:0,trades:[]}}');
  assert.match(app.run('bookGap(performanceView)'), /warning-panel">보유 평가손익 합 \+\$1\.00와 카드의 \+\$0\.20가 다릅니다/);
  app.populate({connected: true, positions: [{symbol: 'SPYM', qty: 1, entry: 80, value: 81, pnl: 0.2}]});
  assert.equal(app.run('bookGap(performanceView)'), '');
});

test('a known exit observation is shown with the signal', async () => {
  const app = await browser();
  app.populate({connected: true, decisions: [{symbol: 'SPYM', action: 'sell', status: 'signal', explanation: '매도 조건입니다.', exit_evidence: {observation: {classification: 'normal', confirmations: 1, required_confirmations: 2}, quote: {bid: 10.27}}}]});
  const html = app.run('signalStatus()');
  assert.match(html, /일반 청산 관찰/);
  assert.match(html, /확인 1\/2/);
  assert.match(html, /매수호가 \$10\.27/);
  assert.match(app.run('operatingDecisions()'), /일반 청산 관찰/);
  assert.match(app.run('operatingDecisions()'), /매수호가 \$10\.27/);
  assert.equal(app.run('evidenceNote({exit_evidence:{observation:{classification:"secret_path"}}})'), '');
  assert.match(app.run('costNote({entry_cost_evidence:{final_cost_check:{net_profit:0.12}}})'), /비용 반영 순손익 \+\$0\.12/);
  assert.equal(app.run('costNote({entry_cost_evidence:{quote:{ask:10}}})'), '');
  assert.match(app.run('evidenceNote({exit_evidence:{observation:{classification:"emergency"}}})'), /비상 손절은 관찰을 건너뜁니다/);
});

test('candidate reasons keep twelve symbols and fold the rest', async () => {
  const app = await browser();
  const rows = Array.from({length: 14}, (_, index) => ({symbol: 'W' + index, text: '사유', code: 'code' + index}));
  const html = app.run('warningTable(' + JSON.stringify(rows) + ')');
  const head = html.split('<details class="more-rows">')[0];
  assert.match(head, />W0</);
  assert.match(head, />W11</);
  assert.doesNotMatch(head, />W12</);
  assert.match(html, /title="앞 12개 다음에 있습니다\.">나머지 종목 2개/);
  assert.match(html, /data-label="이유"/);
  const warnings = Array.from({length: 130}, (_, index) => 'entry_technical_hold:S' + index + ':no_signal');
  app.populate({connected: true, selection: {inspected: 130, selected: [], status: 'no_trade', warnings}, blockers: [], decisions: []});
  const capped = app.run('selectionDiagnostics()');
  assert.match(capped, /<span class="count">120<\/span>/);
  assert.match(capped, /사유 130건 중 120건만 보여 줍니다/);
});

test('long decision lists keep eight rows and fold the rest', async () => {
  const app = await browser();
  const decisions = Array.from({length: 10}, (_, index) => ({symbol: 'T' + index, status: 'blocked', explanation: '이유' + index}));
  app.populate({connected: true, decisions, blockers: []});
  const html = app.run('operatingDecisions()');
  const head = html.split('<details class="more-rows">')[0];
  assert.match(head, />T0</);
  assert.match(head, />T7</);
  assert.doesNotMatch(head, />T8</);
  assert.match(html, /title="앞 8건 다음에 있습니다\.">나머지 판단 2건/);
  assert.match(html, />T9</);
});

test('open orders are mentioned on the overview without placing any', async () => {
  const app = await browser();
  app.populate({connected: true, positions: [], open_orders: [{symbol: 'QQQ', side: 'buy', qty: 1, price: 10}]});
  app.run('performanceLoaded=true;performanceView={status:"empty",message:"없음",unrealized_status:"flat",unrealized_usd:0,unrealized_krw:0}');
  const html = app.run('overview()');
  assert.match(html, /미체결 주문 1건/);
  assert.match(html, /role="status">미체결 주문 1건/);
  assert.match(app.run('activity()'), /data-label="지정가"/);
  assert.match(css, /#open-orders td::before\{content:attr\(data-label\)/);
  assert.match(html, /href="#activity"/);
  assert.match(html, /주문을 내지 않습니다/);
});

test('long fill lists keep fifteen rows and name each cell', async () => {
  const app = await browser();
  const trades = Array.from({length: 16}, (_, index) => ({symbol: 'F' + index, side: 'sell', qty: 1, price: 1, at: '2026-12-10T00:00:00Z'}));
  app.populate({connected: true, trades, positions: [], open_orders: []});
  const html = app.run('activity()');
  const head = html.split('<details class="more-rows">')[0];
  assert.match(head, />F0</);
  assert.match(head, />F14</);
  assert.doesNotMatch(head, />F15</);
  assert.match(html, /title="앞 15건 다음에 있습니다\.">나머지 체결 1건/);
  assert.match(html, /data-label="체결 수량"/);
  assert.match(css, /#recent-fills td::before,#open-orders td::before\{content:attr\(data-label\)/);
});

test('activity links to the overview summary instead of repeating it', async () => {
  const app = await browser();
  app.populate({connected: false, positions: [], open_orders: [], trades: [{symbol: 'XERS', side: 'sell', qty: 1, price: 7, at: '2026-12-10T00:00:00Z'}]});
  const linked = app.run('activity()');
  assert.match(linked, /data-symbol-focus="XERS"/);
  assert.match(linked, /data-goto="overview"/);
  assert.match(linked, /title="이 종목의 손절만 보기"/);
  const html = app.run('activity()');
  assert.match(html, /href="#overview"/);
  assert.match(html, /한눈에 보기/);
  assert.match(html, /다시 집계하지 않습니다/);
});

test('symbol table leads with the biggest losers and folds the middle', async () => {
  const app = await browser();
  app.populate({connected: true});
  const rows = Array.from({length: 10}, (_, index) => ({
    key: 'S' + index, label: 'S' + index, count: 1, win_rate_pct: 0, net_usd: 5 - index, fees_usd: 0.01, sample_limited: true,
  }));
  const html = app.run('breakdownTable("종목", ' + JSON.stringify(rows.slice().reverse()) + ', "종목", "", 3)');
  const head = html.split('<details')[0];
  assert.match(head, /S9/);
  assert.match(head, /S8/);
  assert.match(head, /S7/);
  assert.match(head, /S0/);
  assert.doesNotMatch(head, /S6/);
  assert.match(html, /가운데 6개 · 전체 10개/);
  assert.match(html, /title="손실이 큰 쪽과 이익이 큰 쪽 사이입니다\.">가운데 6개/);
  const months = app.run('breakdownTable("월", ' + JSON.stringify(Array.from({length: 10}, (_, index) => ({key: 'M' + index, label: 'M' + index, count: 1}))) + ', "월", "", 3)');
  assert.match(months, /나머지 4개/);
  assert.doesNotMatch(months, /가운데/);
  assert.match(html, /S9<\/button><\/b> <span class="tiny" title="이 행은 10건 미만입니다.">표본 부족<\/span> <span class="tiny">최저<\/span>/);
  assert.match(head, /S0<\/button><\/b> <span class="tiny" title="이 행은 10건 미만입니다.">표본 부족<\/span> <span class="tiny">최고<\/span>/);
  assert.doesNotMatch(html.split('<details')[1] || '', /최저|최고/);
  assert.match(source, /손실이 큰 3개와, 따로 있으면 이익이 가장 큰 종목/);
  assert.match(app.run('breakdownTable("종목", [{key:"A",label:"A",count:1,net_usd:-1}], "종목", "손실이 큰 종목부터 보여 줍니다.")'), /role="status">손실이 큰 종목부터 보여 줍니다/);
  assert.equal(app.run('symbolNote([{count:1}])'), '손실이 큰 종목부터 보여 줍니다.');
  assert.match(app.run('symbolNote([1,2,3,4,5].map(key=>({count:1,key,net_usd:-key})))'), /손실이 큰 3개와 손실이 가장 작은/);
  assert.match(app.run('symbolNote([{count:1,net_usd:-1},{count:1,net_usd:-2},{count:1,net_usd:-3},{count:1,net_usd:-4},{count:1,net_usd:2}])'), /이익이 가장 큰/);
});

test('comparison page shows paper, backtest, and the delta', async () => {
  const app = await browser();
  app.populate({connected: true});
  app.run('comparisonLoaded=false');
  assert.match(app.run('compare()'), /data-state="loading"/);
  assert.match(app.run('compare()'), /aria-busy="true"/);
  assert.equal((app.run('compare()').match(/insight-card skeleton/g) || []).length, 2);
  assert.match(app.run('compare()'), /href="#overview">실현손익 요약/);
  app.run('comparisonLoaded=true;comparisonError="";comparisonView=' + JSON.stringify({
    status: 'ok',
    message: '저장된 결과입니다.',
    paper: {status: 'ok', label: 'paper', file: 'ai_agent_lens_paper_report.json', symbol: 'QQQ', timeframe: '60', stage: 1, bars: 640, setups: 28, trades: 2, wins: 1, losses: 1, scratches: 0, open_positions: 0, win_rate_pct: 50, realized_pnl_usd: 361.53, fees_usd: 1.44, fee_share_of_abs_pnl_pct: 0.4, max_drawdown_usd: 223.27, max_drawdown_pct: 0.222, approve_count: 0, veto_count: 26, reduce_size_count: 2, submitted_orders: 0, live_trading_touched: false, halt_rejections: 0, closed_bars_only: true, warning: null},
    backtest: {status: 'ok', label: 'backtest', file: 'backtest_report.json', symbol: 'QQQ', timeframe: '60', trades: 4, wins: 1, losses: 3, win_rate_pct: 25, realized_pnl_usd: 100, max_drawdown_usd: 40, max_drawdown_pct: 1.5, approve_count: 1, veto_count: 3, reduce_size_count: 0, submitted_orders: 0, warning: null},
    delta: {realized_pnl_usd: 261.53, win_rate_pct: 25, fees_usd: 0.5, max_drawdown_usd: 183.27},
  }));
  const html = app.run('compare()');
  assert.match(html, /data-testid="comparison-view"/);
  assert.match(html, /data-state="ok"/);
  assert.match(html, /페이퍼/);
  assert.match(html, /백테스트/);
  assert.match(html, /data-action="download-comparison" title="저장된 비교를 JSON으로 저장합니다\. 다시 계산하지 않습니다\."/);
  assert.match(html, /data-action="print-page" title="이 화면을 인쇄합니다\. 접힌 목록을 엽니다\.">인쇄/);
  assert.match(source, /나스닥포켓-비교\.json/);
  assert.match(html, /거부 26/);
  assert.match(html, /완결 거래<\/span><b>2 \(승 1 \/ 패 1\)<\/b> <span class="pill amber" title="완결 거래가 10건 미만입니다\.">표본 부족<\/span>/);
  assert.doesNotMatch(app.run('runColumn({status:"ok",label:"paper",trades:20,wins:10,losses:10},"페이퍼")'), /표본 부족/);
  assert.match(html, /거부 비율/);
  assert.match(html, /92\.9%/);
  assert.match(html, /미청산/);
  assert.match(html, /봉 수/);
  assert.match(html, /평가 셋업/);
  assert.match(html, />28</);
  assert.match(html, />640</);
  const scratched = app.run('runColumn({status:"ok",label:"paper",trades:3,wins:1,losses:1,scratches:1},"페이퍼")');
  assert.match(scratched, /무 1/);
  assert.match(html, /킬스위치로 거절/);
  assert.match(html, /1 · 페이퍼\/백테스트/);
  assert.match(html, /실주문 없음/);
  assert.match(app.run('runColumn({status:"ok",label:"paper",file_mtime:"2026-12-15T01:00:00Z",trades:1,wins:1,losses:0},"페이퍼")'), /파일 수정/);
  app.run('const realNow=Date.now;Date.now=()=>Date.parse("2026-12-15T06:00:00Z")');
  assert.match(app.run('runColumn({status:"ok",label:"paper",file_mtime:"2026-12-14T00:00:00Z",trades:1,wins:1,losses:0},"페이퍼")'), /파일 수정 .+ · 30시간 전/);
  app.run('Date.now=realNow');
  assert.doesNotMatch(html, /파일 수정/);
  assert.match(html, />수수료<\/span><b>\$1\.44 · 0\.4%/);
  assert.match(html, /title="수수료를 실현손익의 절대값으로 나눈 값"/);
  assert.equal((html.match(/저장된 결과에 수수료가 없어 0으로 두지 않습니다/g) || []).length, 1);
  const bare = app.run('runColumn({status:"ok",label:"backtest",trades:1,wins:0,losses:1,submitted_orders:0},"백테스트")');
  assert.doesNotMatch(bare, /실주문 없음/);
  const flagged = app.run('runColumn({status:"ok",label:"paper",submitted_orders:2,live_trading_touched:true,trades:1,wins:0,losses:1},"페이퍼")');
  assert.match(flagged, /실주문 표시 2/);
  assert.match(flagged, /실거래 표시/);
  assert.doesNotMatch(flagged, /실주문 없음/);
  assert.match(html, /종가 봉만 사용/);
  assert.match(html, /\$261\.53/);
  assert.match(html, /data-action="copy-comparison" title="지금 비교 문장을 복사합니다\.">문장 복사/);
  assert.equal(app.run('page="compare";pageTitle()'), '나스닥 포켓 · 비교 · QQQ');
  app.run('const saved=comparisonView;comparisonView={paper:{symbol:"QQQ"},backtest:{symbol:"SPY"}};page="compare"');
  assert.equal(app.run('pageTitle()'), '나스닥 포켓 · 비교 · QQQ/SPY');
  app.run('comparisonView=saved;page="overview"');
  assert.match(app.run('comparisonText(comparisonView)'), /같은 종목 QQQ, 같은 봉 60입니다/);
  assert.match(app.run('comparisonText(comparisonView)'), /페이퍼 실현손익이 \$261\.53 더 큽니다/);
  assert.match(app.run('comparisonText(comparisonView)'), /더 많이 내려갔습니다/);
  assert.match(app.run('comparisonText(comparisonView)'), /페이퍼 미청산 0/);
  assert.match(app.run('comparisonText(comparisonView)'), /페이퍼 수수료 비중 0\.4%/);
  assert.match(app.run('comparisonText(comparisonView)'), /10건 미만: 페이퍼 2건, 백테스트 4건\./);
  assert.match(html, /warning-panel">10건 미만: 페이퍼 2건, 백테스트 4건\./);
  assert.equal(app.run('sampleSentence({paper:{trades:20},backtest:{trades:12}})'), '');
  assert.equal(app.run('feeShareDeltaSentence({paper:{fee_share_of_abs_pnl_pct:42},backtest:{fee_share_of_abs_pnl_pct:10}})'), '페이퍼 수수료 비중이 32.0%p 더 큽니다.');
  assert.equal(app.run('feeShareDeltaSentence({paper:{fee_share_of_abs_pnl_pct:10},backtest:{fee_share_of_abs_pnl_pct:42}})'), '백테스트 수수료 비중이 32.0%p 더 큽니다.');
  assert.equal(app.run('feeShareDeltaSentence({paper:{fee_share_of_abs_pnl_pct:10},backtest:{fee_share_of_abs_pnl_pct:10}})'), '수수료 비중은 같습니다.');
  assert.match(app.run('feeShareGap({paper:{fee_share_of_abs_pnl_pct:50},backtest:{fee_share_of_abs_pnl_pct:10}})'), /class="warning-panel"/);
  assert.match(app.run('feeShareGap({paper:{fee_share_of_abs_pnl_pct:12},backtest:{fee_share_of_abs_pnl_pct:10}})'), /class="caption"/);
  assert.match(app.run('feeShareGap({paper:{fee_share_of_abs_pnl_pct:10},backtest:{fee_share_of_abs_pnl_pct:10}})'), /class="caption"/);
  assert.equal(app.run('feeShareDeltaSentence({paper:{fee_share_of_abs_pnl_pct:0.4},backtest:{}})'), '');
  assert.equal(app.run('feeShareSentence({fee_share_of_abs_pnl_pct:null},"백테스트")'), '');
  assert.match(html, /페이퍼 실현손익이 \$261\.53 더 큽니다/);
  assert.match(html, /페이퍼 승률이 25\.0%p 더 높습니다/);
  assert.equal(app.run('winRateSentence({win_rate_pct:-10})'), '백테스트 승률이 10.0%p 더 높습니다.');
  assert.equal(app.run('winRateSentence({win_rate_pct:0})'), '승률은 같습니다.');
  assert.equal(app.run('equitySentence({ending_equity_usd:20})'), '페이퍼 종료 평가액이 $20.00 더 큽니다. 시작 금액이 같다는 뜻은 아닙니다.');
  assert.match(html, /페이퍼가 \$183\.27 더 많이 내려갔습니다/);
  assert.match(html, /최대 낙폭<\/span><b class="negative">\+\$183\.27/);
  assert.match(html, /페이퍼 수수료가 \$0\.50 더 많습니다/);
  assert.match(html, /수수료<\/span><b class="negative">\+\$0\.50/);
  assert.equal(app.run('feeSentence({fees_usd:-0.25})'), '백테스트 수수료가 $0.25 더 많습니다.');
  assert.equal(app.run('costColor(-1)'), 'positive');
  const sized = app.run('runColumn({status:"ok",label:"paper",realized_pnl_usd:10,total_pnl_usd:10,ending_equity_usd:100010},"페이퍼")');
  assert.match(sized, /종료 평가액/);
  assert.match(sized, /\$100,010\.00/);
  assert.doesNotMatch(sized, /총손익/);
  const drifted = app.run('runColumn({status:"ok",label:"paper",realized_pnl_usd:10,total_pnl_usd:12},"페이퍼")');
  assert.match(drifted, /총손익/);
  assert.equal(app.run('drawdownSentence({max_drawdown_usd:-40})'), '백테스트가 $40.00 더 많이 내려갔습니다.');
  assert.equal(app.run('drawdownSentence({max_drawdown_usd:0})'), '최대 낙폭은 같습니다.');
  assert.equal(app.run('deltaSentence({realized_pnl_usd:-10})'), '백테스트 실현손익이 $10.00 더 큽니다.');
  assert.equal(app.run('deltaSentence({realized_pnl_usd:0})'), '실현손익은 같습니다.');
  assert.equal(app.run('deltaSentence(null)'), '');
  assert.match(html, /\+\$0\.50/);
  assert.match(html, /\$183\.27/);
  assert.match(html, /warning-panel">거래 수가 다릅니다 \(2과 4\)/);
  assert.match(html, /<h3>비교할 때 <span class="count"><span class="sr-only">경고 <\/span>2<\/span><\/h3>/);
  assert.equal(app.run('cautionHeading({paper:{status:"ok",symbol:"QQQ",timeframe:"60",trades:20,bars:1,setups:1},backtest:{status:"ok",symbol:"QQQ",timeframe:"60",trades:20,bars:1,setups:1}})'), '');
  assert.match(app.run('cautionHeading({paper:{status:"ok",symbol:"QQQ",timeframe:"60",trades:20,bars:1,setups:1,fee_share_of_abs_pnl_pct:50},backtest:{status:"ok",symbol:"QQQ",timeframe:"60",trades:20,bars:1,setups:1,fee_share_of_abs_pnl_pct:10}})'), /비교할 때/);
  assert.match(app.run('comparisonText(comparisonView)'), /거래 수가 다릅니다 \(2과 4\)/);
  assert.equal(app.run('barGapText({paper:{bars:640},backtest:{bars:100}})'), '봉 수가 다릅니다 (640과 100).');
  assert.equal(app.run('barGapText({paper:{bars:640},backtest:{bars:640}})'), '');
  assert.equal(app.run('setupGapText({paper:{setups:28},backtest:{setups:10}})'), '평가 셋업 수가 다릅니다 (28과 10).');
  assert.equal(app.run('setupGapText({paper:{setups:28},backtest:{setups:28}})'), '');
  assert.equal(app.run('setupGapText({paper:{setups:28},backtest:{}})'), '');
  assert.equal(app.run('barGapText({paper:{bars:640},backtest:{}})'), '');
  assert.equal(app.run('orderMarkSentence({paper:{submitted_orders:1,live_trading_touched:false},backtest:{submitted_orders:0,live_trading_touched:false}})'), '페이퍼에만 실주문 표시가 있습니다.');
  assert.equal(app.run('orderMarkSentence({paper:{submitted_orders:0,live_trading_touched:false},backtest:{live_trading_touched:true}})'), '백테스트에만 실주문 표시가 있습니다.');
  assert.equal(app.run('orderMarkSentence({paper:{submitted_orders:0,live_trading_touched:false},backtest:{submitted_orders:0,live_trading_touched:false}})'), '');
  assert.match(source, /orderMarkSentence\(report\)\?'<p class="warning-panel">'/);
  assert.doesNotMatch(html, /종목이 다릅니다/);
  assert.match(html, /confirm-line"><span class="pill green">같은 종목 QQQ, 같은 봉 60입니다/);
  assert.match(html, /class="sr-only">같은 종목 QQQ, 같은 봉 60입니다/);
  assert.match(css, /\.confirm-line\{margin:8px 0\}/);
  assert.match(css, /@media\(max-width:650px\)\{\.warning-panel\{padding:12px;margin:10px 0;font-size:12px\}/);
  const mismatch = app.run('compareCaution({paper:{status:"ok",symbol:"QQQ",timeframe:"60"},backtest:{status:"ok",symbol:"SPY",timeframe:"D"}})');
  assert.match(mismatch, /warning-panel">같은 조건의 성적표가 아닙니다\. 종목이 다릅니다 \(QQQ \/ SPY\)/);
  assert.match(mismatch, /봉 간격이 다릅니다 \(60 \/ D\)/);
  assert.equal(app.run('compareCaution({paper:{status:"ok",symbol:"QQQ"},backtest:null})'), '');
  assert.match(app.run('mtimeGap({paper:{file_mtime:"2026-12-01T00:00:00Z"},backtest:{file_mtime:"2026-12-11T00:00:00Z"}})'), /warning-panel">두 파일의 수정 시각이 10일 벌어져 있습니다/);
  assert.match(app.run('comparisonText({paper:{status:"ok",symbol:"QQQ",timeframe:"60",file_mtime:"2026-12-01T00:00:00Z",trades:1},backtest:{status:"ok",symbol:"QQQ",timeframe:"60",file_mtime:"2026-12-11T00:00:00Z",trades:1},delta:null})'), /10일 벌어져 있습니다/);
  assert.equal(app.run('mtimeGap({paper:{file_mtime:"2026-12-11T00:00:00Z"},backtest:{file_mtime:"2026-12-11T06:00:00Z"}})'), '');
  app.run('comparisonLoaded=true;comparisonView={status:"partial",message:"한쪽 결과만 있습니다.",paper:{status:"ok",label:"paper",trades:2,wins:1,losses:1,win_rate_pct:50,realized_pnl_usd:1,submitted_orders:0,approve_count:0,veto_count:1,reduce_size_count:0},backtest:null,delta:null}');
  const partial = app.run('compare()');
  assert.match(partial, /data-state="partial"/);
  assert.match(partial, /저장된 결과가 없습니다/);
  assert.doesNotMatch(partial, /\$0\.00<\/b><\/div><div><span>승률/);
  app.run('comparisonView={status:"empty",message:"저장된 페이퍼·백테스트 결과가 없습니다.",paper:null,backtest:null,delta:null}');
  assert.match(app.run('compare()'), /data-state="empty" role="status"/);
  assert.match(app.run('compare()'), /수수료를 나란히 보여 줍니다/);
  assert.match(app.run('compare()'), /저장된 결과가 없습니다/);
  app.run('comparisonView={status:"ok",paper:{status:"ok",bars:10,setups:2,trades:1},backtest:{status:"ok",bars:4,setups:8,trades:1},delta:null}');
  const gap = app.run('compare()');
  assert.match(gap, /warning-panel">봉 수가 다릅니다 \(10과 4\)/);
  assert.match(gap, /warning-panel">평가 셋업 수가 다릅니다 \(2과 8\)/);
  app.run('comparisonError="읽기 실패";comparisonView=null');
  assert.match(app.run('compare()'), /이 오류에서는 비교 숫자를 만들지 않습니다/);
  assert.match(app.run('compare()'), /읽기 실패/);
});
