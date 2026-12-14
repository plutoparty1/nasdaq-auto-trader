(()=>{
if(window.__pnlLoaded)return;window.__pnlLoaded=true;
const KEY='pnl-range-v1';
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const n=(v,d=0)=>v==null||Number.isNaN(v)?'—':Number(v).toLocaleString('ko-KR',{maximumFractionDigits:d,minimumFractionDigits:d});
const cls=v=>v>0.00001?'pnl-up':v<-0.00001?'pnl-down':'pnl-flat';
const sg=v=>v>0.00001?'+':v<-0.00001?'−':'';
const usd=(v,d=2)=>sg(v)+'$'+n(Math.abs(v),d);
const krw=v=>sg(v)+n(Math.abs(v))+'원';
const pct=v=>sg(v)+n(Math.abs(v),2)+'%';
const today=()=>new Date(Date.now()+9*3600e3).toISOString().slice(0,10);
const addDays=(s,k)=>{const d=new Date(s+'T00:00:00Z');d.setUTCDate(d.getUTCDate()+k);return d.toISOString().slice(0,10);};
const addMonths=(s,k)=>{const d=new Date(s+'T00:00:00Z');d.setUTCMonth(d.getUTCMonth()+k);return d.toISOString().slice(0,10);};
const PRESETS=[['today','오늘'],['week','1주'],['month','1개월'],['quarter','3개월'],['year','올해'],['all','전체']];
function presetRange(p){const t=today();return{today:[t,t],week:[addDays(t,-6),t],month:[addDays(addMonths(t,-1),1),t],quarter:[addDays(addMonths(t,-3),1),t],year:[t.slice(0,4)+'-01-01',t],all:['','']}[p]||['',''];}
let range;try{range=JSON.parse(localStorage.getItem(KEY));}catch{}
if(!range||!range.preset)range={preset:'all',from:'',to:''};
let data=null,err='',loading=false,loadedAt=0,loadedFor='';
const save=()=>{try{localStorage.setItem(KEY,JSON.stringify(range));}catch{}};
const FLAGS={fx_approx:'환율 근사(입력값)',fx_prev:'환율 직전영업일',fee_missing:'매도 수수료 미반영',buy_fee_missing:'매수 수수료 미반영',unsettled:'정산 전',basis_from_broker:'매수가=증권사 평균단가'};
function effective(){if(range.preset!=='custom'){const[f,t]=presetRange(range.preset);return[f,t];}return[range.from,range.to];}
async function load(force){
  const[f,t]=effective();const k=f+'|'+t;
  if(loading||(!force&&data&&k===loadedFor&&Date.now()-loadedAt<60000))return;
  loading=true;err='';paint();
  try{const r=await fetch('/api/pnl?from='+encodeURIComponent(f)+'&to='+encodeURIComponent(t),{cache:'no-store'});const j=await r.json();if(!r.ok)throw new Error(j.error||'조회 실패');data=j;loadedAt=Date.now();loadedFor=k;}
  catch(e){err=e.message||'조회 실패';}
  finally{loading=false;paint();}
}
function card(title,sub,x,extra){return `<section class="card pnl-card"><div class="pnl-label">${title} <span class="tiny">${sub}</span></div><div class="pnl-big ${cls(x.pnl)}">${title.startsWith('원화')?krw(x.pnl):usd(x.pnl)}</div><div class="pnl-pct ${cls(x.pnl)}">${pct(x.pct)}</div><div class="details"><div><span>매수 원가 (수수료 포함)</span><b>${title.startsWith('원화')?n(x.cost)+'원':'$'+n(x.cost,2)}</b></div><div><span>매도 금액 (수수료 차감)</span><b>${title.startsWith('원화')?n(x.proceeds)+'원':'$'+n(x.proceeds,2)}</b></div>${extra||''}</div></section>`;}
function body(){
  if(err)return `<div class="card"><div class="empty"><strong>손익 데이터를 불러오지 못했습니다.</strong>${esc(err)}</div></div>`;
  if(!data)return '<div class="card"><div class="empty">실현손익을 계산하는 중…</div></div>';
  const T=data.totals,M=data.meta||{};
  const fxEff=`<div><span>환율 변동 효과</span><b class="${cls(T.fx_effect_krw)}">${krw(T.fx_effect_krw)}</b></div>`;
  const cards=`<div class="pnl-cards">${card('원화 기준','매수일·매도일 환율 반영',T.krw,fxEff)}${card('외화(USD) 기준','달러 그대로',T.usd,'<div><span>증권사 보고 실현손익 (참고)</span><b>'+(T.broker_realized_usd==null?'—':usd(T.broker_realized_usd))+'</b></div>')}</div>`;
  const mini=`<div class="pnl-mini"><div class="card"><span class="tiny">매도 거래</span><b>${n(T.trades)}건</b></div><div class="card"><span class="tiny">수익 / 손실</span><b><span class="pnl-up">${T.wins}</span> / <span class="pnl-down">${T.losses}</span></b></div><div class="card"><span class="tiny">매도 수수료 합계</span><b>$${n(T.fees_usd,2)}</b></div><div class="card"><span class="tiny">승률</span><b>${T.trades?n(T.wins/T.trades*100,0)+'%':'—'}</b></div></div>`;
  const sym=data.symbols.length?data.symbols.map(s=>`<tr><td><b>${esc(s.symbol)}</b></td><td class="num">${n(s.trades)}</td><td class="num ${cls(s.usd.pnl)}">${usd(s.usd.pnl)}</td><td class="num ${cls(s.usd.pnl)}">${pct(s.usd.pct)}</td><td class="num ${cls(s.krw.pnl)}">${krw(s.krw.pnl)}</td><td class="num ${cls(s.krw.pnl)}">${pct(s.krw.pct)}</td></tr>`).join(''):'<tr><td colspan="6"><div class="empty">이 기간에 매도 거래가 없습니다.</div></td></tr>';
  const rows=data.rows.length?data.rows.map(r=>`<tr><td>${esc(r.kst_date)}${r.kst_time?' <span class="tiny">'+esc(r.kst_time)+'</span>':''}</td><td><b>${esc(r.symbol)}</b></td><td class="num">${n(r.qty,0)}주</td><td class="num">$${n(r.avg_cost,3)}</td><td class="num">$${n(r.sell_price,3)}</td><td class="num">$${n(r.fee_sell,2)}</td><td class="num ${cls(r.pnl_usd)}">${usd(r.pnl_usd)}</td><td class="num ${cls(r.pnl_usd)}">${pct(r.pct_usd)}</td><td class="num ${cls(r.pnl_krw)}">${krw(r.pnl_krw)}</td><td class="num ${cls(r.pnl_krw)}">${pct(r.pct_krw)}</td><td class="num">${n(r.fx_buy,1)} → ${n(r.fx_sell,1)}</td><td>${(r.flags||[]).map(f=>FLAGS[f]?`<span class="pnl-flag">${FLAGS[f]}</span>`:'').join('')}</td></tr>`).join(''):'<tr><td colspan="12"><div class="empty">이 기간에 매도 거래가 없습니다.</div></td></tr>';
  const warn=(M.warnings||[]).length?`<p class="pnl-note"><b>참고</b> ${(M.warnings||[]).map(esc).join(' · ')}</p>`:'';
  const [f,t]=effective();
  return cards+mini+`<section class="card table-card"><div class="section-title"><h2>종목별 요약 <span class="count">${data.symbols.length}</span></h2><span class="tiny">${f||'처음'} ~ ${t||'지금'} (한국 날짜 기준)</span></div><div class="table-scroll"><table class="pnl-table"><thead><tr><th>종목</th><th class="num">매도 횟수</th><th class="num">손익 (USD)</th><th class="num">수익률 (USD)</th><th class="num">손익 (원)</th><th class="num">수익률 (원)</th></tr></thead><tbody>${sym}</tbody></table></div></section>`+
  `<section class="card table-card" style="margin-top:24px"><div class="section-title"><h2>매도별 실현손익 <span class="count">${data.rows.length}</span></h2><span class="tiny">평균단가법 · 수수료 포함</span></div><div class="table-scroll"><table class="pnl-table"><thead><tr><th>매도일(한국)</th><th>종목</th><th class="num">수량</th><th class="num">평균 매수가</th><th class="num">매도가</th><th class="num">매도수수료</th><th class="num">손익 (USD)</th><th class="num">% (USD)</th><th class="num">손익 (원)</th><th class="num">% (원)</th><th class="num">환율 매수→매도</th><th>비고</th></tr></thead><tbody>${rows}</tbody></table></div></section>`+warn+
  `<p class="pnl-note"><b>계산 방법</b> 종목별 이동평균단가법. 매수 원가 = 체결금액 + 매수 수수료, 매도 금액 = 체결금액 − 매도 수수료·세금. 원화 기준은 매수분을 <b>매수일</b> 환율, 매도분을 <b>매도일</b> 환율로 환산해 원화 손익·수익률을 따로 계산합니다(환율이 움직이면 USD %와 달라집니다). 이익은 빨강, 손실은 파랑.<br>환율: ${esc(M.fx_source||'')}${M.fx_cached_through?' · 최신 '+esc(M.fx_cached_through):''} — 증권사가 실제 적용한 환율과는 차이가 있을 수 있어 <b>원화 값은 근사치</b>입니다. 증권사 데이터(KIS 기간손익·체결내역) ${M.ledger?M.ledger.broker_tx_rows+'건':''}과 앱 체결 기록을 합쳐 계산하며, 기록이 시작되기 전 매수분은 증권사 평균단가로 대체합니다. 조회만 하는 화면이며 주문은 하지 않습니다.</p>`;
}
function paint(){const el=document.getElementById('pnl-root');if(el){el.innerHTML=body();el.classList.toggle('loading',loading);}}
function controls(){
  const [f,t]=effective();
  return `<div class="pnl-controls">${PRESETS.map(([k,l])=>`<button type="button" class="btn${range.preset===k?' active':''}" data-pnl-preset="${k}">${l}</button>`).join('')}<span class="pnl-sep">|</span><input type="date" id="pnl-from" value="${esc(f)}" aria-label="시작일"><span class="pnl-sep">~</span><input type="date" id="pnl-to" value="${esc(t)}" aria-label="종료일"><button type="button" class="btn" id="pnl-apply">조회</button><button type="button" class="btn" id="pnl-refresh">↻ 새로고침</button></div>`;
}
window.__pnlPage=function(){
  return `<div class="page-heading"><div><div class="eyebrow">나스닥 포켓 · 실거래 전용</div><h1>실현손익을 한눈에.</h1><p class="subheading">원화 기준과 달러 기준의 금액·수익률을 기간별로 확인하세요. (조회 전용)</p></div></div>`+controls()+`<div id="pnl-root">${body()}</div>`;
};
window.__pnlMount=function(){load(false);};
document.addEventListener('click',e=>{
  const b=e.target.closest('[data-pnl-preset]');
  if(b){range={preset:b.dataset.pnlPreset,from:'',to:''};save();rerender();load(true);return;}
  if(e.target.id==='pnl-apply'){applyCustom();return;}
  if(e.target.id==='pnl-refresh'){load(true);}
});
document.addEventListener('change',e=>{if(e.target.id==='pnl-from'||e.target.id==='pnl-to')applyCustom();});
function applyCustom(){
  const f=document.getElementById('pnl-from').value,t=document.getElementById('pnl-to').value;
  if(f&&t&&f>t){err='시작일이 종료일보다 늦습니다.';paint();return;}
  range={preset:'custom',from:f,to:t};save();rerender();load(true);
}
// ---- 한눈에 보기: 손익 현황 카드 (조회 전용) ----
let ov=null,ovErr='',ovLoading=false,ovAt=0,ovPos=[],ovFx=null;
function sumRows(rows,f,t){const x={trades:0,usd:{pnl:0,cost:0},krw:{pnl:0,cost:0}};for(const r of rows||[]){const d=r.kst_date||'';if(f&&d<f)continue;if(t&&d>t)continue;x.trades++;x.usd.pnl+=+r.pnl_usd||0;x.usd.cost+=+r.cost_usd||0;x.krw.pnl+=+r.pnl_krw||0;x.krw.cost+=+r.cost_krw||0;}x.usd.pct=x.usd.cost?x.usd.pnl/x.usd.cost*100:0;x.krw.pct=x.krw.cost?x.krw.pnl/x.krw.cost*100:0;return x;}
function periods(d){const T=d.totals||{};return[['오늘',sumRows(d.rows,...presetRange('today'))],['1주',sumRows(d.rows,...presetRange('week'))],['1개월',sumRows(d.rows,...presetRange('month'))],['전체',{trades:T.trades||0,usd:T.usd||{pnl:0,pct:0},krw:T.krw||{pnl:0,pct:0}}]];}
function unrealized(pos,fx){let pnl=0,value=0;for(const p of pos||[]){pnl+=+p.pnl||0;value+=+p.value||0;}const cost=value-pnl;return{count:(pos||[]).length,pnl,value,pct:cost>0?pnl/cost*100:0,krw:fx?pnl*fx:null};}
function ovHtml(){
  const u=unrealized(ovPos,ovFx);
  const unrl=`<div class="pnl-ov-unrl"><span>보유 ${n(u.count)}종목 평가손익 (현재)</span><b class="${cls(u.pnl)}">${usd(u.pnl)} <small>${pct(u.pct)}</small></b>${u.krw==null?'':`<small class="tiny">≈ ${krw(u.krw)} (입력 환율 ${n(ovFx)}원 기준 근사)</small>`}</div>`;
  let body;
  if(ovErr&&!ov)body=`<div class="empty">${esc(PNL_ERR)}</div>`;
  else if(!ov)body='<div class="empty">실현손익을 불러오는 중…</div>';
  else body=`<div class="table-scroll"><table class="pnl-table pnl-ov-table"><thead><tr><th>기간</th><th class="num">실현손익 (원)</th><th class="num">수익률 (원)</th><th class="num">실현손익 (USD)</th><th class="num">수익률 (USD)</th><th class="num">매도</th></tr></thead><tbody>${periods(ov).map(([l,x])=>`<tr><td><b>${l}</b></td><td class="num ${cls(x.krw.pnl)}">${krw(x.krw.pnl)}</td><td class="num ${cls(x.krw.pnl)}">${pct(x.krw.pct)}</td><td class="num ${cls(x.usd.pnl)}">${usd(x.usd.pnl)}</td><td class="num ${cls(x.usd.pnl)}">${pct(x.usd.pct)}</td><td class="num">${n(x.trades)}건</td></tr>`).join('')}</tbody></table></div>${ovErr?`<p class="pnl-note">${esc(PNL_ERR)} (마지막 값 표시)</p>`:''}`;
  return `<section class="card pnl-ov" id="pnl-overview"><div class="section-title"><h2>손익 현황</h2><a class="tiny" href="#pnl">실현손익 자세히 →</a></div>${body}${unrl}<p class="pnl-note">실현손익은 한국 날짜 기준 · 수수료 포함 · 원화는 매수일/매도일 환율 근사. 조회 전용 화면이며 주문하지 않습니다.</p></section>`;
}
const PNL_ERR='손익 데이터를 불러오지 못했습니다.';
function paintOv(){const el=document.getElementById('pnl-overview');if(el)el.outerHTML=ovHtml();}
async function loadOv(){
  if(ovLoading||Date.now()-ovAt<(ovErr?30000:60000))return;
  ovLoading=true;
  try{const r=await fetch('/api/pnl?from=&to=',{cache:'no-store'});const j=await r.json();if(!r.ok||!j||!j.totals)throw new Error((j&&j.error)||PNL_ERR);ov=j;ovErr='';}
  catch(e){ovErr=PNL_ERR;}
  finally{ovAt=Date.now();ovLoading=false;paintOv();}
}
window.__pnlOverview=function(positions,fx){ovPos=positions||[];ovFx=fx||null;setTimeout(loadOv,0);return ovHtml();};
window.__pnlOverviewModel={sumRows,periods,unrealized};
function rerender(){const c=document.getElementById('content');if(c&&location.hash==='#pnl')c.innerHTML=window.__pnlPage();}
})();
