const local=window.POCKET_RUNTIME?.local===true;
const $=s=>document.querySelector(s),esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num=(v,d=0)=>v===null||v===undefined?'—':Number(v).toLocaleString('ko-KR',{maximumFractionDigits:d,minimumFractionDigits:d});
const won=v=>v==null?'미조회':num(v)+'원',usd=v=>v==null?'미조회':'$'+num(v,2),sign=v=>v>0?'+':'',color=v=>v>0?'positive':v<0?'negative':'';
const time=v=>v?new Date(v).toLocaleString('ko-KR',{timeZone:'Asia/Seoul',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}):'미조회';
const pages={overview:'한눈에 보기',candidates:'운영·판단 기록',activity:'보유·매매 기록',compare:'백테스트·페이퍼',settings:'예산 설정',connection:'증권사 연결'};
const empty={connected:false,on:false,settings:{budget_krw:85000,fx_krw:1400,profile:'active',commission_pct:.25,minimum_fee_usd:0,sell_tax_pct:0,slippage_pct:.1,fx_fee_pct:.25,goal_krw:1000},cash_usd:null,equity_usd:null,change_usd:null,positions:[],trades:[],open_orders:[],history:[],decisions:[],blockers:[],blocker_codes:[],limits:{position_pct:35,total_pct:70,trade_loss_krw:850}};
let state,page='overview',busy=false,dirty=false;
let observationView=null,observationPending=false;
let performanceView=null,performanceError='',performanceLoaded=false,stopFilter='all';
let comparisonView=null,comparisonError='',comparisonLoaded=false;
const observationModes={waiting_open:'다음 정규장 대기',observing:'개장 신호 관찰 중',monitoring:'정규장 호가 관찰 중',session_closed:'거래일 관찰 종료',blocked:'관찰 자료 점검 필요'};
const observationStates={stale:'관찰 갱신 지연',missing:'첫 관찰 보고서 대기',blocked:'관찰 자료 점검 필요',mismatch:'현재 계좌·버전의 보고서 대기',invalid:'관찰 파일 확인 중',offline:'관찰 상태 조회 지연'};
function observationCard(){
 if(!local)return '';
 const view=observationView||{};
 let health=view.status;
 if(health==='fresh' && (Date.now()-Date.parse(view.checked_at)>180000 ||
    (view.mode==='waiting_open' && Date.parse(view.next_open_at)<=Date.now())))health='stale';
 const label=health==='fresh'?observationModes[view.mode]:observationStates[health];
 const checked=view.checked_at?' · 마지막 확인 '+esc(time(view.checked_at)):'';
 const next=health==='fresh'&&view.mode==='waiting_open'&&view.next_open_at?' · 다음 개장 '+esc(time(view.next_open_at)):'';
 const link=view.report_available===true?'<a class="btn" href="/observation" target="_blank" rel="noopener noreferrer">'+(health==='stale'?'지난 보고서 열기':'보고서 열기')+'</a>':'';
 return '<section class="card" data-observation-card style="margin:18px 0"><div class="card-top"><h2>매매 관찰 보고서</h2>'+link+'</div><p>'+esc(label||'관찰 상태 조회 중')+checked+next+'</p></section>';
}
async function refreshObservation(){
 if(!local||document.hidden||observationPending)return;
 observationPending=true;
 try{
  const response=await fetch('/api/observation',{cache:'no-store'});
  if(!response.ok)throw new Error();
  observationView=await response.json();
 }catch{observationView={status:'offline'};}
 finally{observationPending=false;}
 const node=document.querySelector('[data-observation-card]');
 const focused=node&&typeof node.contains==='function'&&node.contains(document.activeElement);
 if(node&&!focused)node.outerHTML=observationCard();
}
if(local){
 refreshObservation();
 setInterval(refreshObservation,30000);
 document.addEventListener('visibilitychange',refreshObservation);
}
async function api(path,data){if(!local){if(path==='/api/state')return structuredClone(empty);throw new Error('실거래 조작은 계좌가 연결된 PC 웹앱에서 가능합니다.');}const response=await fetch(path,{method:data===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Pocket-Token':window.POCKET_RUNTIME.token},...(data===undefined?{}:{body:JSON.stringify(data)})});let value;try{value=await response.json();}catch{throw new Error('PC 웹앱에 연결할 수 없습니다.');}if(!response.ok)throw new Error(value.error||'처리에 실패했습니다.');return value;}
function toast(message){$('#toast').textContent=message;$('#toast').classList.add('visible');clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('#toast').classList.remove('visible'),6000);}
function heading(title,subtitle,actions=''){return`<div class="page-heading"><div><div class="eyebrow">나스닥 포켓 · 실거래 전용</div><h1>${title}</h1><p class="subheading">${subtitle}</p></div><div class="buttons">${actions}</div></div>`;}
function automaticActive(){return !!(state.on||state.automatic?.enabled);}
function automaticExpired(){return !!(!state.stale&&state.connected&&!automaticActive()&&state.automatic?.expired_at);}
function sellMonitoringOnly(){return !state.stale&&state.on===true&&state.automatic?.entries_enabled===false;}
function controlAction(){return automaticActive()?'off':state.connected?'start':'connection';}
function controlText(){return automaticActive()?'실거래 끄기':automaticExpired()?'자동운용 갱신 조건 확인':state.connected?'실거래 켜기':'계좌 연결하기';}
function controls(){return `<button class="btn" data-action="scan">↻ 계좌 새로고침</button><button class="btn ${automaticActive()?'danger':'primary'}" data-action="${controlAction()}">${controlText()}</button>`;}
const UNMONITORED_REASONS={consent_missing:'자동운용 동의가 없습니다',consent_unreadable:'동의 파일을 읽을 수 없습니다',consent_invalid:'동의 파일이 올바르지 않습니다',consent_period_invalid:'동의 기간 정보가 올바르지 않습니다',consent_expired:'자동운용 기간이 끝났습니다',consent_revoked:'자동운용 동의가 해제되었습니다',binding_changed:'설정·수수료·프로그램이 바뀌어 동의가 해제되었습니다',consent_not_yet_valid:'동의 시작 시각이 올바르지 않아 해제되었습니다',settings_changed:'예산·한도 설정을 바꿔 동의가 해제되었습니다',period_start_failed:'운용 기간 기록에 실패해 동의가 해제되었습니다',user_turned_off:'직접 실거래를 껐습니다',fee_profile_changed:'수수료 설정을 바꿔 동의가 해제되었습니다',authorization_condition_changed:'운영 승인 조건이 바뀌어 동의가 해제되었습니다',operating_error:'운영 오류로 동의가 해제되었습니다',unspecified:'동의가 해제되었습니다',start_blocked:'시작 조건을 충족하지 못했습니다',session_not_running:'자동 세션이 실행 중이 아닙니다'};
function unmonitoredReason(u){return UNMONITORED_REASONS[u?.reason]||'자동 세션이 실행 중이 아닙니다';}
function unmonitoredBanner(){const u=state.automatic?.unmonitored_positions;if(state.stale||!u?.active||!u.symbols?.length)return '';return `<section class="card warning-panel" role="alert" data-testid="unmonitored-positions"><p><strong>보유 종목을 감시하는 자동 세션이 꺼져 있습니다.</strong> ${esc(u.symbols.join(', '))}</p><p>사유: ${esc(unmonitoredReason(u))}${u.since?' · '+esc(time(u.since))+' (한국시간)부터':''}</p><p class="caption">정규장이 열려 있는 동안 손절·익절 등 매도 조건이 점검되지 않습니다. 이 화면은 알림일 뿐 주문을 내지 않습니다. 증권사 앱에서 보유분을 확인하거나, 조건을 확인한 뒤 직접 실거래를 켜 주세요.</p></section>`;}
function statusCard(){return unmonitoredBanner()+`<section class="card trade-control"><div><div class="card-label">자동 주문 상태</div><h2 class="trade-status">${esc(operatingLabel())}</h2><p class="caption">${esc(operatingStatusText())}</p>${entryStateNote()}</div><button role="switch" aria-checked="${automaticActive()}" aria-label="실거래 자동 주문" class="trade-switch ${automaticActive()?'on':''}" data-action="${controlAction()}"><i></i></button></section>`;}
function summary(){const fx=state.settings.fx_krw;return`<div class="grid-summary"><section class="card balance-card"><div class="card-label">계좌 현금 기준 운용 예산 <span class="pill green">1주 단위</span></div><div class="number">${state.cash_usd==null?"미조회":num(state.cash_usd*fx)}${state.cash_usd==null?"":"<small>원</small>"}</div><div class="stat-foot">${state.settings.profile==='active'?'적극 탐색':'신중 탐색'} · 달러 현금 안에서 수수료 포함 계산</div></section><section class="card"><div class="card-label">실제 계좌 평가액</div><div class="number">${state.equity_usd==null?'미조회':num(state.equity_usd*fx)}${state.equity_usd==null?'':'<small>원</small>'}</div><div class="stat-foot">${usd(state.equity_usd)} · 입력 환율 기준</div></section><section class="card"><div class="card-label">실제 계좌 현금</div><div class="number">${state.cash_usd==null?'미조회':num(state.cash_usd*fx)}${state.cash_usd==null?'':'<small>원</small>'}</div><div class="stat-foot">${usd(state.cash_usd)} · 보유 ${state.connected?state.positions.length:'—'}종목</div></section></div>`;}
function chart(){const rows=state.history||[],values=rows.map(x=>x.equity*state.settings.fx_krw);if(values.length<2)return'<div class="chart-wrap"><div class="chart-empty"><strong>실제 계좌 기록을 기다리고 있습니다.</strong><span>연결 후 조회한 평가액만 차트에 표시합니다.</span></div></div>';const lo=Math.min(...values)-100,hi=Math.max(...values)+100,y=v=>175-(v-lo)/(hi-lo)*150;const line=values.map((v,i)=>`${45+i/(values.length-1)*550},${y(v)}`).join(' ');return`<div class="chart-wrap"><svg class="chart" viewBox="0 0 620 210" role="img" aria-label="실제 계좌 평가액 추이">${[0,1,2,3].map(i=>`<line class="chart-grid" x1="45" x2="605" y1="${25+i*50}" y2="${25+i*50}"/><text class="chart-axis" x="0" y="${28+i*50}">${num(hi-i*(hi-lo)/3)}</text>`).join('')}<polyline points="${line}" stroke="#789a56" stroke-width="2.5" fill="none"/><text class="chart-axis" x="45" y="202">${time(rows[0].at)}</text><text class="chart-axis" x="595" y="202" text-anchor="end">${time(rows.at(-1).at)}</text></svg></div>`;}
const ledgerErrors={json:'손익 파일이 JSON이 아닙니다.',schema:'손익 장부 형식이 아닙니다.',pnl_identity:'총손익, 수수료, 순손익이 서로 맞지 않습니다.',path:'장부가 상태 폴더 밖에 있습니다.',too_large:'손익 장부가 너무 큽니다.',unreadable:'손익 장부를 열지 못했습니다.',trades:'손익 거래 목록을 확인하지 못했습니다.',checked_at:'장부 확인 시각이 올바르지 않습니다.'};
function ledgerErrorText(report,fallback){return ledgerErrors[report?.detail]||report?.message||fallback||'손익 기록을 읽지 못했습니다.';}
function insightMoney(usdValue,krwValue){if(usdValue==null)return '<b>—</b>';const krw=krwValue==null?'':`<small>${sign(krwValue)}${won(krwValue)}</small>`;return `<b class="${color(usdValue)}">${sign(usdValue)}${usd(usdValue)}</b>${krw}`;}
function breakdownRows(list,keyLabel){return `<div class="table-scroll"><table><thead><tr><th>${esc(keyLabel)}</th><th>거래</th><th>승률</th><th>순손익</th><th>수수료</th></tr></thead><tbody>${list.map(row=>`<tr><td><b>${esc(row.label)}</b>${row.sample_limited?' <span class="tiny">표본 부족</span>':''}</td><td>${num(row.count)}</td><td>${row.win_rate_pct==null?'—':num(row.win_rate_pct,1)+'%'}</td><td class="${color(row.net_usd)}">${sign(row.net_usd)}${usd(row.net_usd)}</td><td>${row.fees_usd==null?'—':usd(row.fees_usd)}</td></tr>`).join('')}</tbody></table></div>`;}
function breakdownTable(title,rows,keyLabel,note,edge){const items=(rows||[]).filter(row=>row&&row.count);if(!items.length)return '';const shown=!edge||items.length<=edge*2?items:items.slice(0,edge).concat(items.slice(-edge));const rest=!edge||items.length<=edge*2?[]:items.slice(edge,-edge);return `<section class="card table-card breakdown"><div class="section-title"><h2>${esc(title)}</h2></div>${note?`<p class="caption breakdown-note">${esc(note)}</p>`:''}${breakdownRows(shown,keyLabel)}${rest.length?`<details class="more-rows"><summary>나머지 ${num(rest.length)}개</summary>${breakdownRows(rest,keyLabel)}</details>`:''}</section>`;}
function exitChips(report){const groups=(report.exit_groups||[]).filter(group=>group.count);if(!groups.length)return '';return `<div class="chip-row">${groups.map(group=>`<span class="pill ${group.key==='stop'?'red':group.key==='trailing'?'green':''}">${esc(group.label)} ${num(group.count)} · ${sign(group.net_usd)}${usd(group.net_usd)}${group.sample_limited?' · 표본 부족':''}</span>`).join('')}</div>`;}
function stopHistory(report){const stops=report.stops||{trades:[]};const all=stops.trades||[];const rows=stopFilter==='over'?all.filter(row=>Number(row.actual_over_planned)>1):all;const over=all.filter(row=>Number(row.actual_over_planned)>1).length;return `<section class="card table-card" id="stop-history"><div class="section-title"><h2>손절 이력 <span class="count">${num(stops.count||0)}</span></h2><span class="jump-row"><button type="button" class="jump ${stopFilter==='all'?'on':''}" data-stop-filter="all" aria-pressed="${stopFilter==='all'}">전체</button><button type="button" class="jump ${stopFilter==='over'?'on':''}" data-stop-filter="over" aria-pressed="${stopFilter==='over'}">계획 초과 ${num(over)}</button></span></div><p class="caption stop-empty">${stops.count?(stops.all_losses?'모두 손실입니다.':'손절 청산입니다.'):'손절 기록 없음'}</p>${rows.length?`<div class="table-scroll"><table><thead><tr><th>청산일</th><th>종목</th><th>보유</th><th>손익</th><th>수수료</th><th>실제/계획</th><th>사유</th></tr></thead><tbody>${rows.map(row=>`<tr><td data-label="청산일">${esc(row.exit_date||'—')}</td><td data-label="종목"><b>${esc(row.symbol)}</b></td><td data-label="보유">${row.hold_days==null?'—':num(row.hold_days,0)+'일'}</td><td data-label="손익" class="${color(row.basis_usd)}">${row.basis_usd==null?'—':sign(row.basis_usd)+usd(row.basis_usd)}</td><td data-label="수수료">${row.fee_usd==null?'—':usd(row.fee_usd)}</td><td data-label="실제/계획" class="${Number(row.actual_over_planned)>1?'negative':''}">${row.actual_over_planned==null?'—':num(row.actual_over_planned,2)}</td><td data-label="사유">${esc((row.reasons||[]).join(', ')||'—')}</td></tr>`).join('')}</tbody></table></div>`:`<p class="caption stop-empty">${all.length?'이 조건의 손절은 없습니다.':'손절로 분류된 완결 거래가 없습니다.'}</p>`}</section>`;}
function performanceBoard(){
 if(!performanceLoaded)return '<section id="performance-board" class="card" data-state="loading" data-testid="performance-board"><h2>실현·평가 손익</h2><p class="caption">손익 기록을 읽고 있습니다.</p></section>';
 const report=performanceView;
 if(!report||report.status==='error'||(performanceError&&report.status!=='ok'&&report.status!=='empty'))return `<section id="performance-board" class="card" data-state="error" data-testid="performance-board"><h2>실현·평가 손익</h2><p>${esc(performanceError||ledgerErrorText(report))}</p><button class="btn" data-action="reload-insights">다시 읽기</button></section>`;
 if(report.status==='empty')return `<section id="performance-board" class="card" data-state="empty" data-testid="performance-board"><div class="card-top"><h2>실현·평가 손익</h2><span class="pill amber">기록 없음</span><button class="btn" data-action="reload-insights">다시 읽기</button></div><p>${esc(report.message||'완결 거래가 없습니다.')}</p>${report.refresh_error?`<p class="warning-panel">${esc(report.refresh_error)}</p>`:''}<div class="insight-grid"><article class="card insight-card"><div class="card-label">평가 손익</div><div class="number">${insightMoney(report.unrealized_usd,report.unrealized_krw)}</div><p class="caption">${report.unrealized_status==='unavailable'?'계좌 보유를 조회하지 않았습니다.':'보유 종목이 없습니다.'}</p></article></div></section>`;
 if(report.status!=='ok')return `<section id="performance-board" class="card" data-state="error" data-testid="performance-board"><h2>실현·평가 손익</h2><p>${esc(report.message||'손익 기록을 확인하지 못했습니다.')}</p><button class="btn" data-action="reload-insights">다시 읽기</button></section>`;
 const stale=!!(report.stale||report.refresh_error);
 const basis=report.pnl_basis==='gross_before_fees'?report.gross_usd:report.realized_usd;
 const basisKrw=report.pnl_basis==='gross_before_fees'?null:report.realized_krw;
 const fee=report.fees_known?`${report.fee_share_of_abs_net_pct==null?'—':num(report.fee_share_of_abs_net_pct,1)+'<span class="unit">%</span>'}<small class="stat-foot">수수료 ${usd(report.fees_usd)}${report.fees_krw==null?'':' · '+won(report.fees_krw)}${report.fee_share_of_abs_gross_pct==null?'':' · 수수료 전 대비 '+num(report.fee_share_of_abs_gross_pct,1)+'%'}${report.fee_rate_of_notional_pct==null?'':' · 거래대금 대비 '+num(report.fee_rate_of_notional_pct,2)+'%'}</small>`:'<b>—</b><small class="stat-foot">수수료가 있는 장부가 없습니다.</small>';
 return `<section id="performance-board" data-state="ready" data-stale="${stale?'true':'false'}" data-testid="performance-board"><div class="card-top"><div><h2>실현·평가 손익</h2><p class="caption">${esc(report.message||'')}${report.krw_basis==='per_trade'?' 원화는 장부에 적힌 값입니다.':''}${report.krw_basis==='fallback_fx'?' 원화는 화면 환율을 곱한 근사치입니다.':''} ${report.checked_at?'확인 '+time(report.checked_at):'확인 시각이 없습니다.'}</p></div><span class="pill ${stale?'amber':'green'}">${stale?'이전 기록':'장부 기준'}</span><button class="btn" data-action="download-performance">요약 저장</button><button class="btn" data-action="reload-insights">다시 읽기</button></div>${report.refresh_error?`<p class="warning-panel">${esc(report.refresh_error)} 마지막 기록을 유지합니다.</p>`:''}<div class="insight-grid"><article class="card insight-card"><div class="card-label">${report.pnl_basis==='gross_before_fees'?'실현 손익 · 수수료 전':'실현 손익'}</div><div class="number">${insightMoney(basis,basisKrw)}</div><p class="caption">${num(report.count)}건 · 기대값 ${report.expectancy_usd==null?'—':sign(report.expectancy_usd)+usd(report.expectancy_usd)}${report.fees_known&&report.gross_usd!=null?' · 수수료 전 '+sign(report.gross_usd)+usd(report.gross_usd):''}</p></article><article class="card insight-card"><div class="card-label">평가 손익</div><div class="number">${insightMoney(report.unrealized_usd,report.unrealized_krw)}</div><p class="caption">${report.unrealized_status==='unavailable'?'계좌 미조회':report.unrealized_status==='flat'?'보유 없음':'보유 '+num(report.positions_count)+'종목'}${report.unrealized_stale?' · 조회 전':''}</p></article><article class="card insight-card"><div class="card-label">수수료 / 순손익</div><div class="number">${fee}</div>${report.fees_known&&report.fee_share_of_abs_net_pct!=null?`<div class="share-bar" aria-hidden="true"><i style="width:${Math.max(0,Math.min(100,Number(report.fee_share_of_abs_net_pct)))}%"></i></div>`:''}</article><article class="card insight-card"><div class="card-label">승률</div><div class="number">${report.win_rate_pct==null?'—':num(report.win_rate_pct,1)+'<span class="unit">%</span>'}</div><p class="caption">평균 이익 ${report.avg_win_usd==null?'—':usd(report.avg_win_usd)} · 평균 손실 ${report.avg_loss_usd==null?'—':usd(report.avg_loss_usd)} · 손익비 ${report.payoff_ratio==null?'—':num(report.payoff_ratio,2)}</p></article></div><ul class="callouts">${(report.callouts||[]).map(note=>`<li data-code="${esc(note.code)}">${esc(note.text)}</li>`).join('')}</ul>${exitChips(report)}<p class="jump-row"><button type="button" class="jump" data-jump="stop-history">손절 이력</button><button type="button" class="jump" data-jump="signal-status">지금 신호</button><button type="button" class="jump" data-jump="positions">보유 종목</button></p>${stopHistory(report)}</section>`;
}
function performanceBreakdowns(){const report=performanceView;if(!performanceLoaded||!report||report.status!=='ok')return '';return `<div class="breakdown-grid">${breakdownTable('보유 기간',report.hold_groups,'기간')}${breakdownTable('월별 실현손익',report.months,'월')}${breakdownTable('종목별 실현손익',report.symbols,'종목','손실이 큰 종목과 이익이 큰 종목을 먼저 보여 줍니다.',4)}${breakdownTable('진입 신호',report.entry_signals,'신호','한 거래가 여러 신호에 집계될 수 있어 행 합계는 전체 거래 수와 같지 않습니다.')}${breakdownTable('진입 점수',report.entry_scores,'점수','')}${breakdownTable('신호 조합',report.entry_combinations,'조합','정확히 같은 진입 신호 묶음입니다. 한 거래는 한 행에만 들어갑니다.')}</div>`;}
function signalStatus(){const modes=state.strategy_modes||{};const rows=(state.decisions||[]).slice(-5).reverse();const stale=!!state.stale;return `<section class="card" id="signal-status" data-testid="signal-status" data-stale="${stale?'true':'false'}"><div class="card-top"><div><h2>지금 신호</h2><p class="caption">${stale?'상태 점검이 지연되어 아래는 마지막 기록입니다.':'최근 판단입니다. 주문 여부와 별개입니다.'}</p></div><a class="pill" href="#settings">ETF 코어 ${modeOn(modes.active_etf_core_mode)} · Phase 1 ${modeOn(modes.active_phase1_guard)}</a></div>${rows.length?rows.map(row=>`<div class="rule-row"><span class="pill">${row.status==='blocked'?'보류':row.action==='buy'?'매수':row.action==='sell'?'매도':'대기'}</span><div><b>${esc(row.symbol)}</b><p>${esc(row.explanation||row.reason||'설명 없음')}</p></div></div>`).join(''):'<p class="caption">최근 판단 기록이 없습니다.</p>'}</section>`;}
function overview(){const change=state.change_usd==null?null:state.change_usd*state.settings.fx_krw;return heading('내 예산 안에서, 실거래를 간단하게.','손익, 수수료, 승률, 손절과 보유를 먼저 봅니다.',controls())+statusCard()+performanceBoard()+signalStatus()+positionsTable()+openOrderNote()+performanceBreakdowns()+operatingHeadline()+observationCard()+summary()+`<div class="primary-grid"><section class="card"><div class="card-top"><div><h2>실제 자산의 흐름</h2><p class="caption">계좌 평가액 · 입출금과 다른 거래의 영향도 포함</p></div><span class="pill">실제 조회 기록</span></div>${chart()}<div class="chart-legend"><span>최근 조회: ${time(state.last_scan)}</span><span>원 · 입력 환율 기준</span></div></section><section class="card goal-card"><div class="card-top"><h2>나의 30일 목표</h2><span class="pill">개인 목표</span></div><div class="goal-number">+${won(state.settings.goal_krw)}</div><p class="goal-note">목표 금액은 수익 예측이나 보장이 아닙니다.</p><div class="divider"></div><div class="between"><span class="caption">첫 조회 이후 평가액 변화</span><b class="${color(change)}">${change==null?'미조회':sign(change)+won(change)}</b></div><p class="caption">입출금을 조정한 순수 투자수익은 아닙니다.</p><div class="rule-row"><span class="rule-num">01</span><div><b>5~20달러, 정수 단위 매수</b><p>예산과 신호를 통과한 종목만 주문합니다.</p></div></div><div class="rule-row"><span class="rule-num">02</span><div><b>하루 신규 매수 시도 최대 ${state.activity?.max_daily_buy_attempts||2}회</b><p>미체결 주문이 있으면 추가 매수를 보류합니다.</p></div></div><div class="rule-row"><span class="rule-num">03</span><div><b>꺼짐 = 자동 주문 중지</b><p>보유 주식을 자동 매도하지 않습니다.</p></div></div></section></div>`;}
function openOrderNote(){const rows=state.open_orders||[];if(!rows.length)return '';return `<p class="caption open-order-note">미체결 주문 ${num(rows.length)}건이 있습니다. <a href="#activity">보유·매매 기록</a>에서 확인하세요. 이 화면은 주문을 내지 않습니다.</p>`;}
function positionsTable(){return`<section class="card table-card" id="positions"><div class="section-title"><h2>실제 보유 종목 <span class="count">${state.connected?state.positions.length:'—'}</span></h2><span class="tiny">증권사 조회 기준</span></div><div class="table-scroll"><table><thead><tr><th>종목</th><th>보유 수량</th><th>평균 매수가</th><th>평가금액</th><th>평가손익</th></tr></thead><tbody>${state.positions.length?state.positions.map(p=>`<tr><td data-label="종목"><b>${esc(p.symbol)}</b></td><td data-label="보유 수량">${num(p.qty)}주</td><td data-label="평균 매수가">${usd(p.entry)}</td><td data-label="평가금액">${usd(p.value)}</td><td data-label="평가손익" class="${color(p.pnl)}">${sign(p.pnl)}${usd(p.pnl)}</td></tr>`).join(''):`<tr><td colspan="5"><div class="empty"><strong>${state.connected?'조회된 보유 종목이 없습니다.':'계좌 연결이 필요합니다.'}</strong>${state.connected?'실제 보유분이 확인되면 표시합니다.':'예시 종목이나 가상의 잔액은 표시하지 않습니다.'}</div></td></tr>`}</tbody></table></div></section>`;}
function activity(){return heading('실제 체결 내역을 확인하세요.','주문 접수와 실제 체결을 구분해 표시합니다.',`<button class="btn" data-action="export">↓ 체결 내역 내려받기</button>`)+`<p class="caption activity-ledger-note"><a href="#overview">실현손익, 수수료 비중, 승률, 손절 이력은 한눈에 보기</a>에 있습니다. 여기서 다시 집계하지 않습니다.</p>`+positionsTable()+`<section class="card table-card" style="margin-top:24px"><div class="section-title"><h2>미체결 주문 <span class="count">${state.open_orders.length}</span></h2></div><div class="table-scroll"><table><thead><tr><th>종목</th><th>구분</th><th>남은 수량</th><th>지정가</th></tr></thead><tbody>${state.open_orders.length?state.open_orders.map(o=>`<tr><td>${esc(o.symbol)}</td><td>${o.side==='buy'?'매수':'매도'}</td><td>${num(o.qty)}주</td><td>${usd(o.price)}</td></tr>`).join(''):'<tr><td colspan="4"><div class="empty">조회된 미체결 주문이 없습니다.</div></td></tr>'}</tbody></table></div></section><section class="card table-card" style="margin-top:24px"><div class="section-title"><h2>최근 30일 체결</h2><span class="tiny">증권사 확인 수량만 표시</span></div>${tradeHistoryNote()}<div class="table-scroll"><table><thead><tr><th>주문 시각 (한국)</th><th>종목</th><th>구분</th><th>체결 수량</th><th>평균 체결가</th></tr></thead><tbody>${state.trades.length?state.trades.map(t=>`<tr><td>${time(t.at)}</td><td>${esc(t.symbol)}</td><td><span class="pill ${t.side==='buy'?'green':'amber'}">${t.side==='buy'?'매수':'매도'}</span></td><td>${num(t.qty)}주</td><td>${usd(t.price)}</td></tr>`).join(''):'<tr><td colspan="5"><div class="empty">실제 체결 내역이 확인되면 표시합니다.</div></td></tr>'}</tbody></table></div></section><p class="inline-note">조회한 나스닥 계좌 범위의 기록입니다. 체결 내역에 수수료가 제공되지 않으면 임의로 계산해 실제 비용으로 표시하지 않습니다.</p>`;}
function decisions(){return observationCard()+cashUniversePanel()+operatingDecisions();}
function portfolioExposureLabel(){return state.account_budget?.cash_only_portfolio?"달러 현금 · 여유분과 비용 반영":state.limits.total_pct==null?"계좌 조회 후 확인":`계좌 평가액의 ${num(state.limits.total_pct)}%`;}
function portfolioSlotLabel(){return state.account_budget?.cash_only_portfolio?"별도 종목 수 상한 없음":"2종목";}
function modeOn(value){return value?'켜짐':'꺼짐';}
function strategyModesCard(){const modes=state.strategy_modes||{connected:false,etf_core_mode_enabled:false,phase1_guard_enabled:false,active_etf_core_mode:false,active_phase1_guard:false};const editable=modes.connected&&!state.on;return `<section class="card" id="strategy-modes" style="margin-bottom:24px"><div class="card-top"><div><h2>전략 모드</h2><p class="caption">기본값은 꺼짐입니다. 저장하면 trading_config.json에 기록되고 엔진에 바로 적용됩니다. 실거래 승인과 자동운용 동의는 해제되며, 다시 켜려면 조건을 확인해야 합니다.</p></div><span class="pill ${modes.active_etf_core_mode||modes.active_phase1_guard?'green':'amber'}">${modes.active_etf_core_mode||modes.active_phase1_guard?'전략 필터 켜짐':'전략 필터 꺼짐'}</span></div><form id="strategy-modes-form"><label class="mode-row"><input type="checkbox" name="etf_core_mode_enabled" ${modes.etf_core_mode_enabled?'checked':''} ${editable?'':'disabled'}><span><b>ETF 코어 모드 (SPYM 저회전 보유)</b><small>켜면 소형주 신규 매수를 멈추고 SPYM을 정수주로 한 번 사서 보유합니다. 현금 2% 여유·수수료 포함 검증, 월 2회 주문 상한, -25% 비상손절. 기존 보유 종목은 기존 규칙으로 보호합니다.</small></span></label><label class="mode-row"><input type="checkbox" name="phase1_guard_enabled" ${modes.phase1_guard_enabled?'checked':''} ${editable?'':'disabled'}><span><b>Phase 1 출혈 차단 필터</b><small>켜면 소형주 매수에 시장 추세·비용 대비 변동폭·급등 제외·장 시작 30분 대기 필터와 ATR 손절/트레일링/보유기간 청산을 추가합니다.</small></span></label><div class="details"><div><span>ETF 코어 모드 엔진 적용</span><b id="etf-core-active">${modeOn(modes.active_etf_core_mode)}</b></div><div><span>Phase 1 출혈 차단 필터 엔진 적용</span><b id="phase1-guard-active">${modeOn(modes.active_phase1_guard)}</b></div><div><span>저장 위치</span><b>trading_config.json</b></div></div><p class="inline-note">${esc(modes.message||'')}</p><button class="btn primary" type="submit" style="margin-top:16px" ${editable?'':'disabled'}>전략 모드 저장</button><p class="inline-note">${state.on?'실거래가 켜져 있습니다. 끈 뒤에 전략 모드를 바꿀 수 있습니다.':modes.connected?'실거래를 끈 상태에서 저장할 수 있습니다. 저장만으로 실거래가 켜지지 않습니다.':'운영 폴더를 연결하면 trading_config.json에 저장됩니다.'}</p></form></section>`;}
function settings(){return heading('실제 계좌 현금에 맞는 운용 한도.','실거래를 끈 상태에서 변경할 수 있습니다.')+strategyModesCard()+`<div class="settings-grid"><form id="settings-form" class="card"><div class="form-grid"><div class="field"><span>운용 예산</span><b>실제 계좌 달러 현금에 자동 연동</b><small>주문 전 현금·주문 가능 금액·수수료를 다시 확인합니다.</small></div><label class="field"><span>원화 표시용 환율</span><input name="fx_krw" type="number" min="500" max="3000" step=".01" value="${state.settings.fx_krw}" required><small>화면 환산에만 사용 · 달러 주문 예산에는 영향 없음</small></label><label class="field"><span>30일 개인 목표 (원)</span><input name="goal_krw" type="number" min="0" max="100000" step="100" value="${state.settings.goal_krw}" required><small>목표 금액은 수익 예측이 아닙니다.</small></label><label class="field"><span>위험·예산 방식</span><select name="profile"><option value="active" ${state.settings.profile==='active'?'selected':''}>적극 탐색</option><option value="careful" ${state.settings.profile==='careful'?'selected':''}>신중 탐색</option></select></label><label class="field wide"><span>거래 기회 탐색</span><select name="activity_mode"><option value="standard" ${state.settings.activity_mode!=='frequent'?'selected':''}>기본: 5분 점검 · 전체 목록 중 30개씩 순환 평가 · 매수 시도 최대 2회/일</option><option value="frequent" ${state.settings.activity_mode==='frequent'?'selected':''}>활발: 1분 점검 · 전체 목록 중 60개씩 순환 평가 · 매수 시도 최대 6회/일</option></select><small>완료된 일봉으로 매수 신호를 판단합니다. 1분은 계좌·호가·주문 조건의 점검 간격이며 1분봉 단타 전략이 아닙니다. 신호·비용·예산·손실 한도를 통과해야 주문하며 체결 횟수와 수익을 보장하지 않습니다.</small></label></div><button class="btn primary" type="submit" style="margin-top:24px">예산 설정 저장</button><p class="inline-note">예산 설정만으로 실거래가 켜지지 않습니다. 승인된 전략과 종목당·손실 한도가 우선합니다.</p></form><section class="card"><h2>주문 직전에 확인하는 기준</h2><div class="details"><div><span>주식 가격 범위</span><b>5~20달러</b></div><div><span>수량</span><b>정수 1주 단위</b></div><div><span>종목당 최대 투자</span><b>계좌 평가액의 ${state.limits.position_pct}%</b></div><div><span>전체 매수 예산</span><b>${portfolioExposureLabel()}</b></div><div><span>거래당 손실 예산</span><b>${won(state.limits.trade_loss_krw)}</b></div>${accountBudgetReviewRow()}${settlementReviewRow()}${costPlanRow()}${observedFeeSettingsRows()}<div><span>하루 매수 시도 / 동시 보유</span><b>${state.activity?.max_daily_buy_attempts||2}회 / ${portfolioSlotLabel()}</b></div><div><span>신규 매수 중단 기준</span><b>일 −2% · 기간 −6%</b></div></div><div class="settings-note">손실 기준은 등록한 외부 입출금을 조정한 계좌 평가액 감소로 계산합니다. 미등록 입출금은 영향을 줍니다. 급락·호가 공백에서는 손실이 계획을 넘을 수 있습니다.</div></section></div>`;}
function connection(){return heading('계좌를 한 번 연결하면 끝.','일상적인 조작은 실거래 켜기·끄기로 관리합니다.')+`<div class="settings-grid"><section class="card"><div class="card-top"><h2>한국투자증권 연결</h2><span class="pill ${state.connected?'green':'amber'}">${state.connected?'연결됨':'연결 필요'}</span></div>${state.connected?`<div class="details"><div><span>계좌</span><b>${esc(state.account_masked)}</b></div><div><span>최근 조회</span><b>${time(state.last_scan)}</b></div><div><span>자동 주문</span><b>${esc(operatingLabel())}</b></div></div><button class="btn" data-action="fees-dialog">실제 수수료 자료 입력</button><p class="inline-note">${esc(feeConnectionNote())}</p>`:`<ol class="guide-list"><li>다운로드한 웹앱 폴더를 엽니다.<small>Python 3.11 이상이 필요합니다.</small></li><li>기존 실거래 운영 폴더를 지정해 실행합니다.<small>아래 경로를 본인의 경로로 바꾸세요.</small></li></ol><pre class="code">.&#92;run_web.cmd --production-dir "기존 운영 폴더" --original-data "기존 계좌 자료 폴더"</pre><p class="inline-note">운영 폴더에는 config.operating.json, trading_config.json, credential-source.txt와 기존 전략 자료가 있어야 합니다.</p><div class="settings-note" style="margin-top:18px">${local?'PC 웹앱은 실행 중입니다. 실행 옵션에 기존 운영 폴더를 지정해 주세요.':'현재 페이지는 웹 화면 미리보기입니다. 실제 주문은 PC에서 실행하는 같은 웹앱으로만 가능합니다.'} API 키를 웹사이트에 업로드하지 않습니다.</div>`}${state.blockers.length?`<div class="warning-panel">${state.blockers.map(b=>`<p>· ${esc(b)}</p>`).join('')}</div>`:''}</section><aside><section class="card"><h2>켜기 / 끄기</h2><ol class="guide-list"><li>실거래 켜기<small>계좌·비용 자료·전략·장 시간을 점검하고 표시된 조건으로 시작합니다.</small></li><li>실거래 끄기<small>자동 주문과 보호 감시를 중지합니다. 이미 접수된 주문·보유 주식은 그대로입니다.</small></li><li>다음 거래일에도 자동 시작<small>검토한 조건으로 최대 30일 동안 정규장에 자동 시작합니다. 휴장일에는 대기하고 설정이 바뀌면 꺼집니다. PC는 로그인·인터넷 연결 상태로 켜 두세요. 절전 중에는 작동하지 않습니다.</small></li></ol></section><section class="card" style="margin-top:20px"><h2>내 예산이 먼저</h2><p class="caption" style="margin-top:12px">주식이 싸더라도 비용과 위험 한도를 넘으면 주문하지 않습니다. 수익을 내기 위해 무조건 매수하거나 승인 기준을 낮추지 않습니다.</p></section></aside></div>`;}
function render(){if(!state)return;page=location.hash.slice(1)||'overview';if(!pages[page])page='overview';$('#page-name').textContent=pages[page];document.querySelectorAll('[data-page]').forEach(el=>{el.classList.toggle('active',el.dataset.page===page);if(el.dataset.page===page)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');});$('#connection-label').textContent=state.stale?'연결 끊김':state.connected?'실제 계좌 연결':'계좌 미연결';$('#notice').innerHTML=`<b>${operatingLabel()}</b> ${state.error?esc(state.error):state.connected?'실제 계좌 데이터만 표시합니다. 끄기는 보유분을 자동 매도하지 않습니다.':'연결되지 않은 상태입니다. 예시 잔액이나 가상 거래는 사용하지 않습니다.'}`;$('#content').innerHTML=({overview,candidates:decisions,activity,compare,settings,connection}[page])()+((page==='overview'||page==='candidates')?operationsPanel():'')+(page==='connection'?cashflowPanel():'');dirty=false;}
function dialog(title,body){$('#dialog-title').textContent=title;$('#dialog-body').innerHTML=body;$('#detail').showModal();}
function reviewDialog(){
 const renewing=automaticExpired();
 if(!state.can_confirm){
  dialog(renewing?'아직 자동운용 기간을 갱신할 수 없습니다.':'아직 실거래를 켤 수 없습니다.',`<div class="warning-panel">${state.blockers.map(b=>`<p>· ${esc(b)}</p>`).join('')||'계좌 연결과 운영 설정을 확인해 주세요.'}</div>${entryStateNote()}<a class="btn" href="#connection" data-action="close-dialog">연결 설정 확인</a>`);
  return;
 }
 dialog(renewing?'자동운용 갱신 조건을 확인하세요.':'이 조건으로 실거래를 켭니다.',`${entryReviewNote()}<div class="details"><div><span>계좌</span><b>${esc(state.account_masked)}</b></div>${accountBudgetReviewRow()}${settlementReviewRow()}<div><span>종목당 투입 상한</span><b>${num(state.limits.position_pct)}%</b></div><div><span>전체 매수 예산 / 동시 보유</span><b>${portfolioExposureLabel()} / ${portfolioSlotLabel()}</b></div>${state.account_budget?.cash_only_portfolio?"<div><span>변경된 운용 조건</span><b>전체 투자 비중 30%와 동시 보유 2종목 제한 해제</b></div>":""}<div><span>점검 간격 / 신규 매수 시도</span><b>${state.activity?.scan_interval_minutes||5}분 / 최대 ${state.activity?.max_daily_buy_attempts||2}회/일</b></div><div><span>후보 평가 / 손실 중지</span><b>전체 현금 후보 중 ${state.activity?.candidate_limit||30}개씩 순환 · 일 2% / 기간 6%</b></div>${cashFirstReviewRow()}${fixedStopSizingReviewRow()}${holdingExitReviewRow()}${netCostReviewRow()}${costPlanRow()}${feePlanReviewRows()}<div><span>ETF 코어 모드 (SPYM 저회전 보유)</span><b>${modeOn(state.strategy_modes&&state.strategy_modes.active_etf_core_mode)}</b></div><div><span>Phase 1 출혈 차단 필터</span><b>${modeOn(state.strategy_modes&&state.strategy_modes.active_phase1_guard)}</b></div><div><span>자동운용 기간</span><b>${state.period_expires_at?'기존 기간 종료 '+time(state.period_expires_at):'승인 시점부터 최대 30일'}</b></div></div><p class="settings-note">${feeEstimateDisclosure(state.fee_profile)?esc(feeEstimateDisclosure(state.fee_profile))+' ':''}승인된 조건을 충족하면 실제 자금으로 주문합니다. 미국 정규장에 매일 자동 시작하며 PC 재시작 후에도 예약이 유지됩니다. 끄면 이후 자동 시작도 취소됩니다. 종목당 투자, 주문당 위험, 계좌 손실 기준을 계속 적용합니다.</p><button class="btn primary" data-action="confirm" style="margin-top:20px">${renewing?'검토한 조건으로 자동운용 갱신':'검토한 조건으로 자동 실거래 켜기'}</button>`);
}
function feeDialog(){dialog('실제 계좌 수수료 자료',`<form id="fees-form"><p class="caption" style="margin-bottom:18px">증권사에서 확인한 실제 값을 입력하세요.</p><div class="form-grid">${[['commission_pct','편도 수수료 (%)','.001',5],['minimum_fee_usd','최소 수수료 (달러)','.01',20],['sell_tax_pct','매도 제비용 (%)','.0001',5]].map(([key,label,step,max])=>`<label class="field"><span>${label}</span><input name="${key}" type="number" min="0" max="${max}" step="${step}" required></label>`).join('')}<label class="field"><span>적용 시작일</span><input name="effective_from" type="date" required></label><label class="field"><span>적용 종료일</span><input name="effective_to" type="date" required></label><label class="field wide"><span>확인한 자료·계좌 우대·통화</span><input name="source" maxlength="2000" required></label></div><button class="btn primary" type="submit" style="margin-top:20px">수수료 자료 저장</button></form>`);}
async function act(action,el){if(action==='close-dialog'){$('#detail').close();return;}if(action==='reload-insights'){await loadInsights();return;}if(action==='download-performance'||action==='download-comparison'){if(!local)throw new Error('이 컴퓨터의 웹앱에서만 저장합니다.');const response=await fetch(action==='download-comparison'?'/api/comparison':'/api/performance');if(!response.ok)throw new Error('요약을 읽지 못했습니다.');const url=URL.createObjectURL(new Blob([await response.text()],{type:'application/json;charset=utf-8'}));const a=document.createElement('a');a.href=url;a.download=action==='download-comparison'?'나스닥포켓-비교.json':'나스닥포켓-실현손익.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);return;}if(action==='connection'){location.hash='connection';return;}if(action==='fees-dialog'){feeDialog();return;}if(busy)return;busy=true;el.disabled=true;try{if(action==='export'){if(!local||!state.connected)throw new Error('실제 계좌를 먼저 연결해 주세요.');const response=await fetch('/api/export');if(!response.ok)throw new Error('내려받기에 실패했습니다.');const url=URL.createObjectURL(new Blob([await response.text()],{type:'text/csv;charset=utf-8'}));const a=document.createElement('a');a.href=url;a.download='나스닥포켓-실제체결기록.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);return;}const data=action==='confirm'?{review_digest:state.review_digest,accepted:true}:{};state=await api('/api/'+action,data);render();if(action==='start')reviewDialog();else{$('#detail').close();if(action==='confirm'&&!state.on&&!state.automatic?.enabled)reviewDialog();else toast(action==='off'?'실거래를 껐습니다. 이미 접수된 주문과 보유분은 유지됩니다.':action==='confirm'?confirmationToast():'계좌 상태를 갱신했습니다.');}}finally{busy=false;el.disabled=false;}}
document.addEventListener('click',event=>{const filter=event.target.closest?.('[data-stop-filter]');if(filter){stopFilter=filter.dataset.stopFilter;if(state)render();return;}const jump=event.target.closest?.('[data-jump]');if(jump){document.getElementById?.(jump.dataset.jump)?.scrollIntoView?.({block:'start'});return;}const el=event.target.closest('[data-action]');if(!el)return;act(el.dataset.action,el).catch(e=>toast(e.message));});
document.addEventListener('input',event=>{if(event.target.closest('form'))dirty=true;});
document.addEventListener('submit',async event=>{const id=event.target.id;if(!['settings-form','fees-form','strategy-modes-form'].includes(id))return;event.preventDefault();if(busy)return;busy=true;const button=event.target.querySelector('[type="submit"]');button.disabled=true;try{if(id==='strategy-modes-form'){const data={etf_core_mode_enabled:event.target.etf_core_mode_enabled.checked,phase1_guard_enabled:event.target.phase1_guard_enabled.checked};state=await api('/api/strategy-modes',data);render();toast(state.blockers&&state.blockers.length?state.blockers.join(' '):'전략 모드를 저장했습니다. 실거래 승인은 해제되었습니다. 다시 켜려면 조건을 확인해 주세요.');return;}const data=Object.fromEntries(new FormData(event.target));for(const key of Object.keys(data))if(!['profile','activity_mode','source','effective_from','effective_to'].includes(key))data[key]=Number(data[key]);state=await api(id==='fees-form'?'/api/fees':'/api/settings',id==='settings-form'?{...state.settings,...data}:data);$('#detail').close();render();toast(state.blockers.length?state.blockers.join(' '):'설정을 저장했습니다. 실거래는 꺼짐을 유지합니다.');}catch(e){toast(e.message);}finally{busy=false;button.disabled=false;}});
window.addEventListener('hashchange',()=>{if($('#detail').open)$('#detail').close();render();$('#main').focus({preventScroll:true});window.scrollTo(0,0);});
function runColumn(run,title){if(!run)return `<section class="card"><h2>${esc(title)}</h2><p class="caption">저장된 결과가 없습니다.</p></section>`;if(run.status==='error')return `<section class="card" data-state="error"><h2>${esc(title)}</h2><p>${esc(run.message||'형식을 확인하지 못했습니다.')}</p></section>`;return `<section class="card" data-run="${esc(run.label)}"><div class="card-top"><h2>${esc(title)}</h2><span class="pill">${esc(run.file||'저장 결과')}</span></div><div class="details"><div><span>종목 / 봉</span><b>${esc(run.symbol||'—')} · ${esc(run.timeframe||'—')}</b></div><div><span>완결 거래</span><b>${num(run.trades)} (승 ${num(run.wins)} / 패 ${num(run.losses)})</b></div><div><span>승률</span><b>${run.win_rate_pct==null?'—':num(run.win_rate_pct,1)+'%'}</b></div><div><span>실현 손익</span><b class="${color(run.realized_pnl_usd)}">${run.realized_pnl_usd==null?'—':sign(run.realized_pnl_usd)+usd(run.realized_pnl_usd)}</b></div><div><span>최대 낙폭</span><b>${run.max_drawdown_usd==null?'—':usd(run.max_drawdown_usd)}${run.max_drawdown_pct==null?'':' · '+num(run.max_drawdown_pct,3)+'%'}</b></div><div><span>Bull / Bear</span><b>승인 ${num(run.approve_count)} · 축소 ${num(run.reduce_size_count)} · 거부 ${num(run.veto_count)}</b></div><div><span>제출된 주문</span><b>${num(run.submitted_orders)}</b></div><div><span>킬스위치로 거절</span><b>${num(run.halt_rejections)}</b></div><div><span>종가 봉만 사용</span><b>${run.closed_bars_only==null?'—':run.closed_bars_only?'예':'아니오'}</b></div></div>${run.warning?`<p class="warning-panel">${esc(run.warning)}</p>`:''}</section>`;}
function compare(){const intro=heading('페이퍼와 백테스트를 나란히.','저장된 결과만 읽습니다. 여기서 다시 계산하거나 주문하지 않습니다.','<button class="btn" data-action="download-comparison">비교 저장</button><button class="btn" data-action="reload-insights">다시 읽기</button>');if(!comparisonLoaded)return intro+'<section class="card" id="comparison-view" data-state="loading" data-testid="comparison-view"><p>비교 결과를 읽고 있습니다.</p></section>';if(!comparisonView||(comparisonError&&!['ok','partial','empty','error'].includes(comparisonView.status)))return intro+`<section class="card" id="comparison-view" data-state="error" data-testid="comparison-view"><p>${esc(comparisonError||'비교 결과를 읽지 못했습니다.')}</p><button class="btn" data-action="reload-insights">다시 읽기</button></section>`;const report=comparisonView;const delta=report.delta;const uneven=report.paper&&report.backtest&&report.paper.trades!=null&&report.backtest.trades!=null&&report.paper.trades!==report.backtest.trades?'<p class="caption">거래 수가 다릅니다. 차이를 같은 조건의 성적표로 읽지 마세요.</p>':'';const deltaCard=delta?`<section class="card"><h2>차이 (페이퍼 − 백테스트)</h2><div class="details"><div><span>실현 손익</span><b class="${color(delta.realized_pnl_usd)}">${delta.realized_pnl_usd==null?'—':sign(delta.realized_pnl_usd)+usd(delta.realized_pnl_usd)}</b></div><div><span>승률</span><b>${delta.win_rate_pct==null?'—':sign(delta.win_rate_pct)+num(delta.win_rate_pct,1)+'%p'}</b></div></div></section>`:'';return intro+`<section id="comparison-view" data-state="${esc(report.status)}" data-testid="comparison-view"><p class="caption">${esc(report.message||'')}</p>${uneven}${report.refresh_error?`<p class="warning-panel">${esc(report.refresh_error)} 마지막 기록을 유지합니다.</p>`:''}${deltaCard}<div class="compare-grid">${runColumn(report.paper,'페이퍼')}${runColumn(report.backtest,'백테스트')}</div></section>`;}
async function loadInsights(){if(!local){performanceLoaded=true;comparisonLoaded=true;performanceView={status:'empty',message:'장부는 이 컴퓨터의 웹앱에서만 읽습니다.'};comparisonView={status:'empty',message:'비교 결과는 이 컴퓨터의 웹앱에서만 읽습니다.',paper:null,backtest:null,delta:null};if(state)render();return;}const performanceJob=api('/api/performance').then(value=>{performanceView=value;performanceError='';}).catch(error=>{performanceError=error.message||'손익 기록을 읽지 못했습니다.';if(performanceView&&(performanceView.status==='ok'||performanceView.status==='empty'))performanceView={...performanceView,stale:true,refresh_error:performanceError};});const comparisonJob=api('/api/comparison').then(value=>{comparisonView=value;comparisonError='';}).catch(error=>{comparisonError=error.message||'비교 결과를 읽지 못했습니다.';if(comparisonView&&comparisonView.status)comparisonView={...comparisonView,refresh_error:comparisonError};});await Promise.all([performanceJob,comparisonJob]);performanceLoaded=true;comparisonLoaded=true;if(state&&!document.activeElement?.matches('input,select,textarea'))render();}
async function initialize(){try{state=await api('/api/state');render();await loadInsights();}catch(e){$('#notice').textContent='PC 웹앱 연결을 확인해 주세요.';$('#content').innerHTML=`<div class="error-state"><h1>연결할 수 없습니다.</h1><p>${esc(e.message)}</p><button id="retry" class="btn primary">다시 연결</button></div>`;$('#retry').onclick=initialize;}}
setInterval(async()=>{if(!local||!state||busy||dirty||$('#detail').open)return;try{state=await api('/api/state');await loadInsights();}catch{if(state){state.stale=true;render();}}},15000);
initialize();

function operationsPanel(){return operatingProgress();}

function cashflowPanel(){
 const p=state.cashflow_performance;
 return `<section class="card" style="margin-top:24px"><h2>확인한 입출금 내역</h2><p class="caption">증권사 거래내역에서 확인한 달러 입출금만 등록하세요. 매매대금·수수료·배당은 외부 입출금으로 입력하지 않습니다.</p>${p?`<div class="details"><div><span>등록 입출금 조정 평가액 변화</span><b>${usd(p.adjusted_equity_change_usd)}</b></div><div><span>등록 순입출금 / 건수</span><b>${usd(p.registered_net_flows_usd)} / ${num(p.records)}건</b></div></div>`:''}<p class="inline-note">미등록 입출금이나 다른 거래의 영향까지 제거한 순수 전략 손익은 아닙니다. 실제 손실 중지와 근거가 없는 구버전 중지 기록은 유지합니다.</p><p class="inline-note">등록 전에 자동운용을 꺼주세요. 장 시작 대기 중에도 동일합니다.</p><form id="cashflows-form"><label class="field"><span>확인한 자료의 이름·조회 기간</span><input name="source_label" required minlength="3" maxlength="200" placeholder="예: 증권사 달러 거래내역 10/18~10/31"></label><label class="field"><span>입출금 CSV</span><textarea name="csv" rows="6" required maxlength="250000" style="width:100%;font:13px monospace" placeholder="reference,occurred_at,currency,amount_usd,kind&#10;확인번호,시간대가 포함된 시각,USD,양수 또는 음수,deposit 또는 withdrawal"></textarea></label><p class="inline-note">reference는 내역 고유번호입니다. 시각은 예를 들어 2026-10-18T16:00:00+09:00처럼 시간대를 포함합니다. 입금은 양수·deposit, 출금은 음수·withdrawal입니다.</p><label><input type="checkbox" name="reviewed" required> 해당 계좌의 증권사 원본 내역과 종류·금액·시각을 확인했습니다.</label><p><button class="btn" type="submit" ${!state.connected||state.on||state.automatic?.enabled?'disabled':''}>확인한 입출금 등록</button></p></form></section>`;
}
document.addEventListener('submit',async event=>{
 if(event.target.id!=='cashflows-form')return;
 event.preventDefault();if(busy)return;
 const form=event.target,button=form.querySelector('[type="submit"]');busy=true;button.disabled=true;
 try{
  const data=Object.fromEntries(new FormData(form));data.reviewed=form.elements.reviewed.checked;
  state=await api('/api/cashflows',data);render();
  toast(`입출금 ${state.cashflow_import?.imported||0}건을 등록했습니다. 실제 손실 중지는 유지합니다.`);
 }catch(error){toast(error.message);}finally{busy=false;button.disabled=false;}
});

function costPlanRow(){return `<div><span>왕복 비용 예산 하한</span><b>${state.connected?usd(state.limits.min_roundtrip_cost_usd||0):"미확인"}</b></div>`;}
function brokerObservedFeeEstimate(f){return f?.estimate_source==='broker_observed_estimate';}
function feeEstimateDisclosure(f){
 if(brokerObservedFeeEstimate(f))return '증권사 정산 내역으로 계산한 계획용 추정치입니다. 계좌의 공식 적용 요율이나 앞으로 실제 청구될 금액으로 확인된 값은 아닙니다.';
 return f?.estimated?'수수료는 사용자 요청에 따른 추정값이며 실제 청구액과 다를 수 있습니다.':'';
}
function feePlanAmount(f){return f?`편도 ${num(f.commission_pct,2)}% · 건당 최소 ${usd(f.minimum_fee_usd)}`:'미확인';}
function observedFeeEvidence(f){
 const parts=[];
 if(Number.isInteger(f.evidence_trade_count)&&f.evidence_trade_count>0)parts.push(`정산 거래 ${num(f.evidence_trade_count)}건`);
 if(typeof f.evidence_checked_at==='string'&&Number.isFinite(Date.parse(f.evidence_checked_at)))parts.push(`확인 ${time(f.evidence_checked_at)} (한국시간)`);
 return parts.join(' · ');
}
function observedFeeSellCharge(f){
 const floor=Number.isFinite(f.sell_charge_floor_usd)&&f.sell_charge_floor_usd>0?` · 예상 하한 ${usd(f.sell_charge_floor_usd)}`:'';
 return '예상 비용에 별도 반영'+floor;
}
function feePlanReviewRows(){
 const f=state.fee_profile,observed=brokerObservedFeeEstimate(f),evidence=observed?observedFeeEvidence(f):'';
 return `<div><span>계획용 수수료</span><b>${observed?'증권사 정산 내역 기반 추정 · ':''}${esc(feePlanAmount(f))}</b></div>${observed?`<div><span>매도 제비용</span><b>${esc(observedFeeSellCharge(f))}</b></div>${evidence?`<div><span>추정치 산출 근거</span><b>${esc(evidence)}</b></div>`:''}`:''}<div><span>수수료 자료 유효 기간</span><b>${esc(f?.effective_to||'미확인')} · 만료 후 보류</b></div>`;
}
function observedFeeSettingsRows(){
 const f=state.fee_profile;
 return brokerObservedFeeEstimate(f)?`${feePlanReviewRows()}<div><span>계획용 추정치</span><b>${esc(feeEstimateDisclosure(f))}</b></div>`:'';
}
function feeConnectionNote(){
 const f=state.fee_profile;
 if(brokerObservedFeeEstimate(f))return ['증권사 정산 내역 기반 추정 적용 중',feePlanAmount(f),`매도 제비용 ${observedFeeSellCharge(f)}`,observedFeeEvidence(f),feeEstimateDisclosure(f)].filter(Boolean).join(' · ');
 return f?.estimated?`예상 비용 적용 중 · 편도 ${num(f.commission_pct,2)}% / 건당 최소 $${num(f.minimum_fee_usd,2)} / 매도 제비용 ${num(f.sell_tax_pct,2)}%. 실제 계좌 요율을 확인한 값은 아닙니다.`:'계좌별 적용 수수료를 확인해야 실거래를 켤 수 있습니다.';
}

// Read-only operating history; financial actions remain in the existing controls.
let operatingHistory=null,operatingHistoryError='',operatingHistoryPending=false;

function operatingLabel(){
 if(state.stale)return '상태 미확인';
 if(sellMonitoringOnly())return '보유 종목 매도 감시 중';
 if(state.on)return '실거래 평가 중';
 if(state.automatic?.enabled)return state.automatic?.blockers?.length?'조건 미충족 · 자동 재확인 중':'자동운용 예약 · 정규장 대기';
 if(automaticExpired())return '자동운용 꺼짐 · 기간 만료';
 return '실거래 꺼짐';
}
function operatingStatusText(){
 const a=state.automatic;
 if(state.stale)return '최신 운용 상태를 확인할 수 없습니다. 연결 상태를 확인해 주세요.';
 if(automaticExpired())return `이전 승인 기간은 ${time(a.expired_at)} (한국시간)에 끝났습니다. 갱신 조건을 확인하고 승인하기 전에는 자동 주문이 실행되지 않습니다.`;
 if(sellMonitoringOnly())return '신규 매수를 보류하고, 이미 보유한 종목은 승인된 매도 조건을 계속 점검합니다.';
 if(a?.enabled)return [a.message,!state.on&&a.next_open_at?'다음 개장 '+time(a.next_open_at):'',a.expires_at?'종료 '+time(a.expires_at):''].filter(Boolean).join(' · ');
 if(state.on)return '승인된 조건과 예산 안에서 자동 주문을 진행합니다.';
 return state.connected?'검토한 기간 동안 미국 정규장에 자동운용합니다.':'계좌를 연결하면 잔액과 보유 종목을 불러옵니다.';
}
function confirmationToast(){
 if(sellMonitoringOnly())return '신규 매수는 보류 중이며, 보유 종목의 매도 조건을 점검합니다.';
 if(state.on)return '승인된 조건으로 자동운용을 시작했습니다.';
 return '자동운용을 예약했습니다. 미국 정규장에 조건을 확인하고 시작합니다.';
}
function tradeHistoryNote(){
 const history=state.trade_history;
 if(!history)return '';
 const checked=history.checked_at?`마지막 성공 조회 ${time(history.checked_at)} (한국시간)`:'';
 if(history.stale===true)return `<p class="inline-note">최근 체결 조회를 갱신하지 못했습니다. ${checked?esc(checked)+' 자료를 표시합니다.':'아직 최신 체결을 확인하지 못했습니다.'}</p>`;
 return checked?`<p class="caption">${esc(checked)}</p>`:'';
}
function entryStateReason(review=false){
 if(state.stale||!state.connected)return '';
 const a=state.automatic,b=state.account_budget;
 const codes=review?state.effective_limits?.entry_blockers:a?.entry_blockers;
 const blockers=Array.isArray(codes)?codes:[];
 const reasons=[];
 if(b?.new_buy_capacity_below_minimum===true||blockers.includes('budget_cannot_afford_minimum_share')){
  const detail=Number.isFinite(b?.max_entry_including_fee_usd)&&Number.isFinite(b?.minimum_entry_price_usd)
   ?` (수수료 포함 매수 상한 ${usd(b.max_entry_including_fee_usd)} / 설정 최저 주가 ${usd(b.minimum_entry_price_usd)})`:'';
  reasons.push('현재 매수 여력으로는 설정 가격 범위에서 1주를 주문할 수 없습니다'+detail+'.');
 }
 if(blockers.includes('pocket_loss_or_period_limit'))reasons.push('계좌 손실 한도에 따라 신규 매수가 보류됩니다.');
 return reasons.join(' ');
}
function entryStateNote(){const reason=entryStateReason();return reason?`<p class="inline-note"><strong>신규 매수 보류</strong> · ${esc(reason)}</p>`:'';}
function entryReviewNote(){
 const blockers=state.effective_limits?.entry_blockers;
 if(!Array.isArray(blockers)||!blockers.length)return '';
 return `<div class="warning-panel"><p><strong>현재 조건에서는 신규 매수를 보류합니다.</strong> ${esc(entryStateReason(true))}</p><p>승인 후 운용이 시작되면 보유 종목의 기존 매도 조건을 점검합니다. 승인 자체가 보유분을 즉시 매도하는 주문은 아닙니다. 신규 매수는 제한이 해소된 뒤 승인된 조건을 다시 점검합니다.</p></div>`;
}
function historySessions(){return state.connected&&operatingHistory?operatingHistory.sessions||[]:[];}
function latestSelection(){
 if(!state.connected)return null;
 if(state.selection)return {selection:state.selection,cycle_at:state.last_trade_cycle};
 return operatingHistory?.latest_selection||null;
}
function explainSelectionWarning(value){
 const parts=String(value).split(':'),code=parts[0],detail=parts.slice(2).join(':');
 const reasons={below_long_regime:'장기 추세 매수 조건 미충족',not_enough_data:'판단에 필요한 가격 이력 부족',
  conflicting_entry_exit_signal:'매수·매도 신호가 겹쳐 진입 보류',no_signal:'매수 신호 없음'};
 const stages={entry_risk_capacity:'1주 위험·비용 또는 투자 한도 초과',entry_buying_power_unavailable:'주문 가능 금액 조회 실패',
  entry_market_bars_missing:'가격 이력 없음',entry_market_bars_unavailable:'가격 이력 조회 실패',
  entry_market_quote_unavailable:'현재 호가 조회 실패',entry_settings:'운용 설정 조건 미충족',entry_learned_risk:'전략 위험 조건 미충족'};
 return {symbol:parts[1]||'',code:String(value),text:code==='entry_technical_hold'||code==='entry_technical_sell'
  ?reasons[detail]||'기술 신호 조건 미충족':stages[code]||'자료·비용·운용 조건 미충족'};
}
function operatingHeadline(){
 if(!state.connected)return '';
 const last=historySessions()[0],selection=latestSelection();
 return `<section class="card" style="margin:18px 0"><div class="card-top"><h2>실제 운영 현황</h2><span class="pill">${esc(operatingLabel())}</span></div><p>${last?`최근 미국 거래일 <b>${esc(last.market_date)}</b> · 후보 평가 <b>${num(last.selection_cycles)}회</b> · 신규 매수 시도 <b>${num(last.new_buy_attempts)}회</b> · 조회된 체결 주문 <b>${num(last.filled_orders_in_queried_nasdaq_history)}건</b>`:selection?'실제 후보 평가 기록이 있습니다. 아래에서 후보별 보류 사유를 확인하세요.':automaticExpired()?'승인 기간이 끝났습니다. 갱신을 승인하면 정규장에 조건을 다시 확인합니다.':'첫 후보 평가 기록을 기다립니다.'}</p><p class="caption">최근 평가 ${time(state.last_trade_cycle||last?.last_evaluation_at)}${state.automatic?.enabled&&!state.on?' · 다음 개장 '+time(state.automatic.next_open_at):''}</p>${page==='candidates'?entryStateNote():''}${last?.status_counts?.no_trade?`<p class="inline-note">${num(last.status_counts.no_trade)}회 평가에서 진입 후보가 없었습니다. 평가 실행과 주문·체결은 각각 집계합니다.</p>`:''}</section>`;
}
function selectionDiagnostics(){
 const captured=latestSelection();
 if(!captured)return `<div class="empty"><strong>${historySessions().length?'누적 평가 기록은 아래에 보존되어 있습니다.':'아직 후보 평가 기록이 없습니다.'}</strong>최근 종목별 판단은 다음 평가 또는 기록 집계 후 표시합니다.</div>`;
 const selection=captured.selection,warnings=Array.isArray(selection.warnings)?selection.warnings:[];
 const rows=warnings.slice(0,120).map(explainSelectionWarning);
 return `<section class="card" style="margin-top:20px"><h2>최근 후보 평가 · ${time(captured.cycle_at)}</h2><p>검토 ${num(selection.inspected)}종목 · 진입 후보 ${(selection.selected||[]).length}종목 · ${selection.status==='no_trade'?'후보 평가 완료, 진입 조건 미충족':selection.status==='blocked'?'자료 또는 운영 조건으로 평가 중단':'평가 결과 저장'}</p>${rows.length?`<div class="table-scroll"><table><thead><tr><th>종목</th><th>매수하지 않은 이유</th></tr></thead><tbody>${rows.map(row=>`<tr><td><b>${esc(row.symbol)}</b></td><td>${esc(row.text)}<details><summary>진단 코드</summary>${esc(row.code)}</details></td></tr>`).join('')}</tbody></table></div>`:'<p class="caption">종목별 상세 사유가 이 평가에 기록되지 않았습니다.</p>'}<p class="inline-note">위 사유는 최근 포착한 1회 평가 기준입니다. 과거 모든 주기의 종목별 사유로 해석하지 않습니다.</p></section>`;
}
function sessionHistoryPanel(){
 if(!state.connected)return '';
 const sessions=historySessions(),generated=operatingHistory?.generated_at,age=generated?(Date.now()-Date.parse(generated))/1000:Infinity;
 const delayed=!Number.isFinite(age)||age>180||age< -60;
 const coverage=operatingHistory?.coverage;
 return `<section class="card table-card" style="margin-top:20px"><div class="section-title"><h2>거래일별 실제 운영 기록</h2><span class="tiny">미국 거래일 기준</span></div>${sessions.length?`<div class="table-scroll"><table><thead><tr><th>거래일</th><th>자동 시작 (한국)</th><th>후보 평가</th><th>진입 후보 없음</th><th>신규 매수 시도</th><th>조회된 체결 주문</th></tr></thead><tbody>${sessions.map(row=>`<tr><td>${esc(row.market_date)}</td><td>${time(row.started_at)}</td><td>${num(row.selection_cycles)}회</td><td>${num(row.status_counts?.no_trade||0)}회</td><td>${row.new_buy_attempts==null?'미확인':num(row.new_buy_attempts)+'회'}</td><td>${num(row.filled_orders_in_queried_nasdaq_history)}건</td></tr>`).join('')}</tbody></table></div>`:'<div class="empty">누적 운영 기록을 집계하고 있습니다. 현재 후보 평가는 위에서 확인할 수 있습니다.</div>'}<p class="inline-note">집계 ${time(generated)} · 실제 감사 로그 기준 · 체결은 조회된 나스닥 주문 시각의 미국 거래일 기준입니다.</p>${delayed?'<p class="inline-note">운영 집계 갱신이 지연되었거나 아직 준비되지 않았습니다. 이전 기록과 현재 서버 상태를 구분해 확인하세요.</p>':''}${operatingHistoryError?`<p class="inline-note">${esc(operatingHistoryError)}</p>`:''}${coverage?.selection_audit?.truncated||coverage?.selection_audit?.missing||coverage?.selection_audit?.invalid_rows?'<p class="inline-note">일부 감사 기록이 누락·손상되었거나 집계 범위를 넘어 과거 횟수가 불완전할 수 있습니다.</p>':''}</section>`;
}
function operatingDecisions(){
 return heading('운영한 기록과 매수하지 않은 이유.','실제 후보 평가·신규 주문 시도·체결을 나누어 확인합니다.',controls())+operatingHeadline()+selectionDiagnostics()+`<section class="card" style="margin-top:20px"><h2>주문·매매 판단</h2>${state.decisions.length?state.decisions.map(r=>`<div class="rule-row"><span class="pill">${r.status==='blocked'?'주문 보류':r.status==='submitted'?'주문 접수':r.action==='buy'?'매수 신호':r.action==='sell'?'매도 신호':'대기'}</span><div><b>${esc(r.symbol)}</b><p>${esc(r.explanation||'전략의 판단을 적용했습니다.')}</p>${r.reason?`<details><summary>진단 코드</summary>${esc(r.reason)}</details>`:''}</div></div>`).join(''):`<p>${latestSelection()||historySessions().length?'이 평가에서 주문·매매 판단 결과는 없지만 후보 평가 기록은 있습니다.':'아직 주문·매매 판단 결과가 없습니다.'}</p>`}${state.blockers.length?`<div class="warning-panel">${state.blockers.map(b=>`<p>${esc(b)}</p>`).join('')}</div>`:''}</section>`+sessionHistoryPanel();
}
function operatingProgress(){
 if(!state.connected)return '';
 const health=state.health||{},research=state.research||{},last=historySessions()[0];
 const next=state.stale?'상태 미확인':automaticExpired()?'기간 갱신 필요':state.next_trade_cycle&&state.on?time(state.next_trade_cycle):state.automatic?.enabled?'다음 정규장 '+time(state.automatic.next_open_at):'자동운용 꺼짐';
 return `<section class="card" style="margin-top:24px"><div class="card-top"><h2>자동운용 작업 현황</h2><span class="pill">${esc(state.build_id||'버전 확인 중')}</span></div><div class="details"><div><span>계좌 조회</span><b>${time(state.last_scan)}</b></div><div><span>자동 작업자</span><b>${health.worker==='running'?'실행 중':'상태 확인 중'} · ${time(health.worker_heartbeat)}</b></div><div><span>최근 후보 평가</span><b>${time(state.last_trade_cycle||last?.last_evaluation_at)}</b></div><div><span>다음 평가</span><b>${next}</b></div><div><span>자동 후보 연구</span><b>${research.running?'자료 수집·검증 중':research.status==='completed'?'연구 완료 · '+time(research.finished_at):research.status==='blocked'?'자료·거래 증거 부족':research.status==='retry_wait'?'조회 재시도 대기':'장외 실행 대기'}</b></div></div><a class="btn" href="/api/report" target="_blank" rel="noopener">누적 운영·일일 보고서</a>${health.last_error?`<p class="inline-note">최근 진단: ${esc(health.last_error.phase)} · ${esc(health.last_error.type)} · ${time(health.last_error.at)}</p>`:''}</section>`;
}
async function refreshOperatingHistory(){
 if(!local||operatingHistoryPending)return;
 operatingHistoryPending=true;
 try{
  const response=await fetch('/api/report',{method:'GET',cache:'no-store'});
  if(!response.ok)throw new Error('누적 운영 보고서를 아직 읽지 못했습니다.');
  const documentValue=new DOMParser().parseFromString(await response.text(),'text/html');
  const node=documentValue.getElementById('pocket-operating-snapshot');
  if(!node)throw new Error('누적 운영 기록 집계를 기다립니다.');
  const parsed=JSON.parse(node.textContent);
  if(parsed.schema_version!==1||!Array.isArray(parsed.sessions)||parsed.sessions.length>14)throw new Error('운영 집계 형식을 확인할 수 없습니다.');
  operatingHistory=parsed;operatingHistoryError='';
 }catch(error){operatingHistoryError=String(error.message||'운영 집계 조회 실패');}
 finally{
  operatingHistoryPending=false;
  if(state&&!busy&&!dirty&&!$('#detail').open&&!document.activeElement?.matches('input,select'))render();
 }
}
setInterval(refreshOperatingHistory,60000);
if(local)refreshOperatingHistory();

function fixedStopSizingReviewRow(){return `<div><span>수량 계산용 손절 기준</span><b>매수 호가 기준 고정 ${state.effective_limits?.fixed_stop_loss_pct!=null?num(state.effective_limits.fixed_stop_loss_pct*100,2)+'%':'운용 설정값'}</b></div><div><span>위험·비용 계산</span><b>고정 손절 거리 + 왕복 수수료·제비용·슬리피지. ATR 변동으로 수량 기준을 줄이지 않습니다.</b></div>`;}

let cashPage=0,cashQuery='';
function cashFirstReviewRow(){return '<div><span>매매 판단 순서</span><b>예수금으로 1주 구입 가능한 전체 종목 목록 → 현재 호가·한도 → 매수 신호 평가</b></div><div><span>평가 방식</span><b>전체 목록을 순환 평가합니다. 현금으로 살 수 있어도 매수 신호가 없으면 거래하지 않습니다.</b></div>';}
function cashReason(code){
 const reasons={awaiting_evaluation:'다음 순환 평가 대기',awaiting_signal:'매수 신호 확인 중',
  already_held:'기존 보유분 별도 관리',broker_not_tradeable:'증권사에서 매매 불가로 표시',
  broker_buy_capacity_unavailable:'종목별 주문 가능 금액·수량 조회 실패',
  broker_buy_capacity_insufficient:'종목별 주문 가능 금액·수량 부족',
  price_range:'현재 운용 가격 범위 밖',risk_or_budget:'위험·투자 한도상 1주 불가',
  risk_or_budget_at_ask:'현재 매수 호가에서 위험·투자 한도 초과',quote_exceeds_cash:'현재 호가와 수수료가 예수금 초과',
  history_missing:'가격 이력 부족',quote_or_history_unavailable:'현재 호가·자료 조회 실패',
  selected:'매수 후보 선정 · 주문·체결 별도 확인',strategy_rank_or_threshold:'전략 점수·순위 조건 미충족'};
 if(reasons[code])return reasons[code];
 if(code?.startsWith('market_quality:'))return '거래량·호가·가격 자료 조건 미충족';
 if(code?.includes('below_long_regime'))return '장기 추세 매수 조건 미충족';
 if(code?.includes('not_enough_data'))return '매수 판단 이력 부족';
 if(code?.startsWith('entry_technical'))return '기술적 매수 조건 미충족';
 if(code?.startsWith('entry_'))return '운용·위험 조건 미충족';
 return '확인 대기';
}
function cashUniversePanel(){
 const report=state.cash_universe;
 if(!report)return '<section id="cash-universe" class="card" style="margin-bottom:20px"><h2>예수금으로 살 수 있는 종목</h2><p>첫 평가에서 증권사 전체 가격 검색으로 목록을 만듭니다. 거래량 상위 일부 종목으로 제한하지 않습니다.</p></section>';
 if(report.screen_status==='skipped_no_entry_capacity'){
  const reasons=report.entry_capacity_reasons||[];
  return `<section id="cash-universe" class="card" style="margin-bottom:20px"><h2>최근 신규 매수 조회 생략</h2><p>${reasons.includes('entry_position_slots_full')?'동시 보유 종목 한도에 도달했습니다. ':''}${reasons.includes('entry_capacity_below_minimum_price')?'추가 매수 여력이 1주 최저 가격보다 작습니다.':''}</p><p>보유 ${num(report.held_positions)}${report.position_slot_limit==null?"종목":" / "+num(report.position_slot_limit)+"종목"} · 신규 매수 여력 ${usd(report.entry_capacity_usd)} · 최저 가격 ${usd(report.minimum_share_price_usd)}</p><p class="caption">이전 조회 ${time(report.evaluated_at)} 기준입니다.${sellMonitoringOnly()?' 현재 보유 종목의 매도 조건은 계속 점검합니다.':''}</p></section>`;
 }
 const stale=!report.screened_at||Date.now()-Date.parse(report.screened_at)>360000;
 if(!report.screen_complete)return '<section id="cash-universe" class="card"><h2>예수금 기준 목록 조회 보류</h2><p>전체 검색을 완료하지 못해 신규 매수 후보를 선정하지 않았습니다. 다음 점검에서 다시 확인합니다.</p></section>';
 const rows=(report.rows||[]).filter(row=>String(row.symbol).toUpperCase().includes(cashQuery.toUpperCase()));
 cashPage=Math.min(cashPage,Math.max(0,Math.ceil(rows.length/100)-1));
 const visible=rows.slice(cashPage*100,(cashPage+1)*100);
 return `<section id="cash-universe" class="card" style="margin-bottom:20px"><div class="card-top"><h2>예수금으로 살 수 있는 전체 종목</h2><span class="pill ${stale?'amber':'green'}">${stale?'이전 조회 · 재확인 필요':'증권사 가격 검색 완료'}</span></div>
 <p>현금·매수가능액 중 작은 금액 <b>${usd(report.cash_available_usd)}</b> · 1주와 매수 수수료 기준 <b>${num(report.cash_affordable_count)}종목</b> · 현재 위험·투자 한도 후보 <b>${num(report.plan_candidate_count)}종목</b></p>
 <p class="caption">목록 조회 ${time(report.screened_at)} · 최근 ${num(report.batch_symbols?.length||0)}종목 평가 · 이번 목록에서 누적 ${num(report.evaluated_in_pass)} / ${num(report.plan_candidate_count)}종목 확인</p>
 <p class="inline-note">검색 현재가로 만든 1주 구입 가능 목록입니다. 실제 판단 전에 매수 호가와 수수료·위험·투자 한도를 다시 확인합니다. 현재 운용 가격 범위 밖의 종목도 목록에 표시하며 매매 대상에서는 제외합니다. 목록에 있어도 매일 거래를 보장하지 않습니다.</p>
 <label>종목 검색 <input id="cash-symbol-query" value="${esc(cashQuery)}" maxlength="10" placeholder="예: CCC"></label>
 <div class="table-scroll"><table><thead><tr><th>종목</th><th>검색 가격</th><th>1주+매수 수수료</th><th>확인한 매수 호가</th><th>판단 상태</th></tr></thead><tbody>${visible.map(row=>`<tr><td><b>${esc(row.symbol)}</b></td><td>${usd(row.reference_price)}</td><td>${usd(row.one_share_cash)}</td><td>${usd(row.ask)}</td><td>${esc(cashReason(row.reason))}${row.evaluated_at?'<small> · '+time(row.evaluated_at)+'</small>':''}</td></tr>`).join('')||'<tr><td colspan="5">해당 종목이 없습니다.</td></tr>'}</tbody></table></div>
 <div class="buttons" style="margin-top:12px"><button class="btn" data-cash-page="-1" ${cashPage===0?'disabled':''}>이전</button><span>${cashPage+1} / ${Math.max(1,Math.ceil(rows.length/100))} · ${num(rows.length)}종목</span><button class="btn" data-cash-page="1" ${(cashPage+1)*100>=rows.length?'disabled':''}>다음</button></div></section>`;
}
document.addEventListener('click',event=>{const button=event.target.closest('[data-cash-page]');if(button){cashPage+=Number(button.dataset.cashPage);$('#cash-universe').outerHTML=cashUniversePanel();}});
document.addEventListener('input',event=>{if(event.target.id==='cash-symbol-query'){cashQuery=event.target.value;cashPage=0;const position=event.target.selectionStart;$('#cash-universe').outerHTML=cashUniversePanel();const input=$('#cash-symbol-query');input.focus();input.setSelectionRange(position,position);}});

function holdingExitReviewRow(){const p=state.holding_exit_policy;if(!p?.normal_confirmation_sessions)return "";return `<div><span>하락·추세 매도 관찰</span><b>매수 당일 일반 매도 보류 · 이후 ${num(p.normal_confirmation_sessions,0)}개 연속 거래일 신호 재확인 · 회복 시 다시 관찰</b></div><div><span>긴급 예외</span><b>기존 고정 손절 ${num((state.effective_limits?.fixed_stop_loss_pct||0)*100,2)}% 유지</b></div><div><span>ATR 최소 폭</span><b>손절 ${num(p.atr_stop_floor_pct*100,2)}% · 익절 ${num(p.atr_take_profit_floor_pct*100,2)}%</b></div><div><span>매도 가격 검증</span><b>호가 시각 ${num(p.quote_max_age_seconds,0)}초 이내 · 스프레드 ${num(p.max_spread_pct*100,2)}% 이내 · 주문 직전 재확인</b></div>`;}

function netCostReviewRow(){if(!state.net_cost_policy?.entry_rule)return "";const f=state.actual_fee_observations;return `<div><span>매수 전 비용 검사</span><b>고정/ATR 목표 이익 - 예상 총비용 > 0일 때만 매수 · 실제 수수료 자료 48시간 이내 필요</b></div><div><span>익절 대기</span><b>익절 신호 + 비용 차감 후 이익 > 0이면 매수 당일도 관찰 대기 없음</b></div><div><span>과거 실제 수수료</span><b>${f?.actual_charges_usd!=null?`${num(f.trades,0)}건 / $${num(f.actual_charges_usd,2)}`:"자료 확인 필요"} · 앞으로의 비용은 별도 추정치</b></div><div><span>목표 가격의 의미</span><b>익절 설정에 따른 계산값이며 도달·수익 예측은 아닙니다.</b></div>`;}

function accountBudgetReviewRow(){const b=state.account_budget;if(!b||b.status!=='available')return '<div><span>현금 예산</span><b>계좌 조회 후 확인 · 신규 매수 보류</b></div>';return `<div><span>실제 달러 현금</span><b>${usd(b.cash_usd)} · 고정 원화 예산 미사용</b></div><div><span>현금 여유분 제외 상한</span><b>${usd(b.purchase_cash_usd)} · 매수 대금과 수수료 합계 기준${b.pending_orders_block_new_buys?' · 미체결 주문 정리까지 신규 매수 보류':''}</b></div><div><span>${b.cash_only_portfolio?"신규 1건 주문 상한":"보유 한도 반영 추가 매수 상한"}</span><b>${usd(b.max_entry_including_fee_usd)} · 진입 수수료 포함 · 종목별 가능액 주문 전 재확인</b></div><div><span>투자·손실 한도 기준</span><b>미결제 정산 반영 평가액 ${usd(b.allocation_basis_usd)} · 보유 주식은 매수 현금으로 사용하지 않음</b></div>`;}

function settlementReviewRow(){const v=state.account_valuation;if(!v?.basis)return '';return `<div><span>결제 전 매수·매도 정산</span><b>미결제 매수 차감 ${usd(v.unsettled_buy_debits_usd)} / 매도 가산 ${usd(v.unsettled_sale_credits_usd)}</b></div><div><span>미결제 매도대금</span><b>자산 평가에 포함 · 매수 현금에는 포함하지 않음</b></div>`;}
