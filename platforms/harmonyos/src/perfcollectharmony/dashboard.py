"""Self-contained live and historical dashboard shell (no external assets)."""

INDEX_HTML = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PerfCollectHarmony · 看板</title>
<style>
:root{color-scheme:dark;font-family:system-ui,"Microsoft YaHei",sans-serif;background:#0e1720;color:#e7f0f8}
*{box-sizing:border-box}body{margin:0}header{background:#162635;border-bottom:1px solid #344b5b;padding:18px 26px}
h1{font-size:24px;margin:0 0 5px}h2{font-size:17px;margin:0}p{line-height:1.5}.muted,small{color:#a7bccd}
.layout{display:grid;grid-template-columns:270px minmax(0,1fr);gap:18px;max-width:1600px;margin:auto;padding:18px}
aside,.card,.toolbar{background:#192b39;border:1px solid #304859;border-radius:9px;padding:16px}
aside{align-self:start;position:sticky;top:16px}label{display:block;font-size:13px;margin:12px 0 4px}
input,select{width:100%;padding:9px;background:#0e1720;color:#e7f0f8;border:1px solid #4d6677;border-radius:5px}
button{background:#248db3;color:white;border:0;border-radius:5px;padding:9px 12px;cursor:pointer}
button:hover{background:#36a3cb}button:disabled{opacity:.45;cursor:default}#stop{background:#a85454}
.actions{display:flex;gap:8px;margin-top:14px}.actions button{flex:1}.error{color:#ff9b9b;min-height:20px}
.tabs{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.tabs button{background:#284457}
.tabs button.active{background:#248db3}.toolbar{margin-bottom:16px}.summary{margin-top:10px;color:#b9cbd8}
.charts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.card h2 small{font-size:13px}
.chart-meta{font-size:12px;color:#a7bccd;min-height:18px;margin:5px 0}.chart-stats{font-size:13px;margin:8px 0}
.chart{display:block;width:100%;height:210px}.axis{stroke:#698294;stroke-width:1}.tick{fill:#9fb5c5;font-size:12px}
.line{stroke:#4cc9f0;stroke-width:2.5;fill:none;stroke-linecap:round;stroke-linejoin:round}
.dot{fill:#4cc9f0}.empty{height:210px;display:grid;place-items:center;color:#a7bccd}
#runs{list-style:none;padding:0;margin:10px 0;max-height:360px;overflow:auto}#runs li{border-top:1px solid #304859;padding:8px 0}
.run-button{display:block;width:100%;text-align:left;background:transparent;padding:4px 0}.run-button:hover{background:#284457}
.run-button.active{color:#4cc9f0}.run-detail{font-size:12px;color:#a7bccd;margin:3px 0}
a{color:#83d9f5}#warning{color:#ffb0a4}
body[data-history-only="1"] #capture-form,body[data-history-only="1"] #status,
body[data-history-only="1"] #live-tab,body[data-history-only="1"] #capture-heading{display:none}
@media(max-width:1000px){.charts{grid-template-columns:1fr}}
@media(max-width:700px){.layout{grid-template-columns:1fr}aside{position:static}}
</style></head><body>
<header><h1>PerfCollectHarmony</h1><div id="page-subtitle" class="muted">HarmonyOS 性能采集 · 实时 / 历史看板</div></header>
<div class="layout"><aside>
  <h2 id="capture-heading">采集器</h2><form id="capture-form">
    <button id="discover" type="button">读取设备与运行中应用</button>
    <label for="device-choice">在线设备</label><select id="device-choice"><option value="">点击上方按钮读取</option></select>
    <label for="app-choice">运行中应用</label><select id="app-choice"><option value="">选择后填入包名</option></select>
    <small id="discovery-note">只读取设备信息；也可直接输入包名和设备标识。</small>
    <label for="package">应用包名</label><input id="package" required placeholder="com.example.app">
    <label for="duration">采集时长（秒；0 为手动停止）</label><input id="duration" type="number" min="0" step="1" value="30">
    <label for="chunk-rounds">每批轮数（1–10）</label><input id="chunk-rounds" type="number" min="1" max="10" step="1" value="10">
    <small>较小批次更快更新和停止，较大批次减少启停间隙。停止会等待当前批次；异常时可能等到命令超时。</small>
    <label for="connect-key">设备 connect-key（可留空）</label><input id="connect-key">
    <div class="actions"><button id="start" type="submit">开始</button><button id="stop" type="button">停止</button></div>
  </form><p id="status" class="muted">读取状态中…</p><p id="error" class="error"></p>
  <h2>历史记录</h2><ul id="runs"></ul>
</aside><main>
  <div class="toolbar"><div class="tabs"><button id="live-tab" class="active" type="button">实时看板</button>
    <strong id="view-title">当前采集</strong><a id="full-report" hidden target="_blank" rel="noopener">打开完整 HTML 报告</a><a id="csv-download" hidden>下载 CSV</a>
  </div><div id="view-summary" class="summary">等待采样数据。数据按批次完成后更新。</div>
  <div id="pager" hidden><button id="prev-page">上一页</button> <button id="next-page">下一页</button></div><div id="warning"></div><div id="timing" class="summary"></div></div>
  <div id="charts" class="charts"></div>
  <p class="muted">曲线按 Harmony 原始单位展示；缺数会断线，不补零。CPU 百分比分母未确认；帧源归属和温度可靠性未独立校验。网络单位与归属未证实，暂不绘制网络速率。</p>
</main></div>
<script>
'use strict';
const $=id=>document.getElementById(id), NS='http://www.w3.org/2000/svg';
let specs=[], selectedRun=null, currentPoints=[], lastRuns=[];
const historyOnly=document.body.dataset.historyOnly==='1';
const cards=new Map();
let pageOffset=0,historyRequest=0,refreshing=false;const pageSize=500;
async function api(path,options){const r=await fetch(path,options);const data=await r.json();
  if(!r.ok)throw Error(data.error||('HTTP '+r.status));return data;}
function svgNode(name,attrs){const el=document.createElementNS(NS,name);
  for(const [key,value] of Object.entries(attrs))el.setAttribute(key,String(value));return el;}
function buildCards(){const root=$('charts');root.replaceChildren();cards.clear();
  for(const spec of specs){const card=document.createElement('section');card.className='card';
    const title=document.createElement('h2');title.textContent=`${spec.label} (${spec.unit})`;
    const meta=document.createElement('div');meta.className='chart-meta';
    const stats=document.createElement('div');stats.className='chart-stats';
    const plot=document.createElement('div');card.append(title,meta,stats,plot);root.append(card);
    cards.set(spec.key,{meta,stats,plot});}}
function timing(points){const deltas=points.slice(1).map((p,i)=>p.t_ms-points[i].t_ms).sort((a,b)=>a-b);
  const n=deltas.length,median=n?(deltas[Math.floor(n/2)]+deltas[Math.floor((n-1)/2)])/2:0;
  return {threshold:median*2,count:deltas.filter(d=>d>median*2).length,max:n?deltas.at(-1):0};}
function renderChart(spec,points){const card=cards.get(spec.key);const rows=points.map(p=>({t:p.t_ms,
  item:(p.metrics||{})[spec.key]||{value:null,reason_code:'missing_field'}}));
  const valid=rows.filter(r=>typeof r.item.value==='number'&&Number.isFinite(r.item.value));
  const missing=rows.length-valid.length;const provenance=rows.find(r=>r.item.source)?.item;
  const reasons=new Map();for(const row of rows){if(row.item.value==null){const reason=row.item.reason_code||'unknown';
    reasons.set(reason,(reasons.get(reason)||0)+1);}}
  const reasonText=[...reasons].map(([reason,count])=>`${reason} ×${count}`).join('、');
  card.meta.textContent=provenance?`${provenance.source} · ${provenance.scope} · 版本 ${provenance.source_version}`:'暂无来源信息';
  card.plot.replaceChildren();
  if(!valid.length){card.stats.textContent=`有效 0/${rows.length} · 缺数 ${missing}${reasonText?' · '+reasonText:''}`;
    const empty=document.createElement('div');empty.className='empty';empty.textContent='暂无有效采样点';card.plot.append(empty);return;}
  const vals=valid.map(r=>r.item.value);let min=Infinity,max=-Infinity,sum=0;
  for(const value of vals){min=Math.min(min,value);max=Math.max(max,value);sum+=value;}
  const avg=sum/vals.length;
  card.stats.textContent=`最近有效 ${vals.at(-1).toFixed(2)} ${spec.unit} · 均值 ${avg.toFixed(2)} · 范围 ${min.toFixed(2)}–${max.toFixed(2)} · 有效 ${valid.length}/${rows.length}${reasonText?' · '+reasonText:''}`;
  const svg=svgNode('svg',{viewBox:'0 0 900 210',preserveAspectRatio:'none',class:'chart',role:'img',
    'aria-label':`${spec.label}曲线`});const left=65,right=15,top=15,bottom=32;
  const low=min===max?min-Math.max(1,Math.abs(min)*.05):min;
  const high=min===max?max+Math.max(1,Math.abs(max)*.05):max;
  const t0=rows[0].t,t1=rows.at(-1).t,span=Math.max(1,t1-t0);
  const x=t=>left+(900-left-right)*(t-t0)/span;
  const y=v=>top+(210-top-bottom)*(high-v)/(high-low);
  svg.append(svgNode('line',{x1:left,y1:top,x2:left,y2:210-bottom,class:'axis'}),
    svgNode('line',{x1:left,y1:210-bottom,x2:900-right,y2:210-bottom,class:'axis'}));
  const hi=svgNode('text',{x:4,y:top+5,class:'tick'});hi.textContent=high.toFixed(1);
  const lo=svgNode('text',{x:4,y:210-bottom,class:'tick'});lo.textContent=low.toFixed(1);
  const tm=svgNode('text',{x:790,y:205,class:'tick'});tm.textContent=(t1/1000).toFixed(1)+' s';
  svg.append(hi,lo,tm);let d='',open=false,previous=null;const threshold=timing(points).threshold;
  for(const row of rows){const value=row.item.value;
    if(previous!==null&&row.t-previous>threshold)open=false;previous=row.t;
    if(typeof value==='number'&&Number.isFinite(value)){
      d+=(open?' L':' M')+x(row.t).toFixed(1)+' '+y(value).toFixed(1);open=true;
      const dot=svgNode('circle',{cx:x(row.t).toFixed(1),cy:y(value).toFixed(1),r:3,class:'dot'});
      const tip=svgNode('title',{});tip.textContent=`${(row.t/1000).toFixed(2)} s · ${value} ${spec.unit}`;
      dot.append(tip);svg.append(dot);
    }else{open=false;}}
  svg.append(svgNode('path',{d,class:'line'}));card.plot.append(svg);
}
function render(points){currentPoints=points;const info=timing(points);
  $('timing').textContent=points.length>1?`采样间隙 ${info.count} 处 · 最大间隔 ${(info.max/1000).toFixed(2)} 秒 · 超过典型间隔两倍时曲线断开`:'';for(const spec of specs)renderChart(spec,points);}
function renderRuns(runs){lastRuns=runs;const root=$('runs');root.replaceChildren();
  for(const run of runs){const li=document.createElement('li');const button=document.createElement('button');
    button.type='button';button.className='run-button'+(selectedRun===run.run_id?' active':'');
    button.textContent=run.run_id;button.onclick=()=>selectHistory(run.run_id);
    const detail=document.createElement('div');detail.className='run-detail';
    detail.textContent=`${run.package||'未知包名'} · ${run.sample_count} 点 · ${run.status}${run.report_result?.status==='failed'?' · 报告生成失败':''}`;
    li.append(button,detail);root.append(li);}}
async function selectHistory(runId,offset=0){$('error').textContent='';
  const request=++historyRequest;selectedRun=runId;
  try{const model=await api('/api/report?run_id='+encodeURIComponent(runId)+'&offset='+offset+'&limit='+pageSize);
    if(request!==historyRequest)return;selectedRun=runId;pageOffset=offset;
    $('pager').hidden=false;$('prev-page').disabled=offset===0;$('next-page').disabled=!model.page.has_next;
    $('live-tab').classList.remove('active');$('view-title').textContent='历史记录 '+runId;
    const meta=model.meta||{},end=meta.session_end;
    $('view-summary').textContent=`${meta.package||'未知包名'} · 当前页 ${model.points.length?offset+1:0}–${offset+model.points.length} / 共 ${model.page.total} 点 · 统计仅针对当前页 · ${meta.captured_at||''}`;
    $('warning').textContent=meta.capture_mode==='session'&&(!end||end.status!=='complete')
      ?`采集未正常完成：${end?.reason||'缺少结束记录'}；仅展示已落盘数据。`:'';
    if(meta.report_result?.status==='failed')$('warning').textContent+=' '+meta.report_result.reason;
    const link=$('full-report');link.href='/reports/'+encodeURIComponent(runId);
    link.hidden=!lastRuns.find(r=>r.run_id===runId)?.has_report;
    $('csv-download').href='/api/csv?run_id='+encodeURIComponent(runId);$('csv-download').hidden=false;
    render(model.points);renderRuns(lastRuns);
  }catch(err){if(request===historyRequest)$('error').textContent=err.message;}}
function selectLive(){historyRequest++;$('pager').hidden=true;selectedRun=null;$('live-tab').classList.add('active');
  $('view-title').textContent='当前采集';$('full-report').hidden=true;$('csv-download').hidden=true;$('warning').textContent='';
  renderRuns(lastRuns);refresh();}
async function refresh(){if(refreshing)return;refreshing=true;const view=historyRequest;try{const [status,runs]=await Promise.all([api('/api/status'),api('/api/runs')]);
  $('status').textContent=`${status.phase} · ${status.package||'无目标'} · ${status.sample_count} 点${status.chunk_rounds?' · 每批 '+status.chunk_rounds+' 轮':''}${status.phase==='stopping'?' · 等待当前批次收口':''}${status.reason?' · '+status.reason:''}${status.report_result?.status==='failed'?' · '+status.report_result.reason:''}`;
  $('start').disabled=['starting','running','stopping'].includes(status.phase);
  $('chunk-rounds').disabled=['starting','running','stopping'].includes(status.phase);
  $('stop').disabled=!['starting','running','stopping'].includes(status.phase);
  renderRuns(runs.runs);
  if(selectedRun===null&&view===historyRequest){
    if(historyOnly){$('view-summary').textContent='请选择左侧历史记录查看曲线。';}
    else{const live=await api('/api/latest');
      if(view!==historyRequest||selectedRun!==null)return;
      $('view-summary').textContent=`${live.package||'等待目标'} · ${live.points.length} 个近期采样点 · 批次完成后更新`;
      render(live.points);}}
 }catch(err){if(view===historyRequest)$('error').textContent=err.message;}finally{refreshing=false;}}
let discoveryRequest=0;
function choices(id,items,label){const root=$(id);root.replaceChildren();
  const placeholder=document.createElement('option');placeholder.value='';placeholder.textContent=label;root.append(placeholder);
  for(const item of items){const option=document.createElement('option');option.value=item.value;
    option.textContent=item.text;option.disabled=!!item.disabled;root.append(option);}}
async function readApps(key){const request=++discoveryRequest;$('app-choice').disabled=true;
  $('discovery-note').textContent='读取运行中应用…';
  try{const data=await api('/api/apps?connect_key='+encodeURIComponent(key));
    if(request!==discoveryRequest||$('connect-key').value.trim()!==key)return;
    choices('app-choice',data.apps.map(app=>({value:app.package,
      text:`${app.foreground===true?'[前台] ':app.foreground===null?'[前台未知] ':''}${app.package} · PID ${app.pids.join(',')}`})),'选择后填入包名');
    const foreground=data.apps.filter(app=>app.foreground===true);
    if(!$('package').value.trim()&&foreground.length===1){$('package').value=foreground[0].package;$('app-choice').value=foreground[0].package;}
    $('discovery-note').textContent=data.warnings.length?data.warnings.join('；'):'来源：设备 ps / ability 状态；列表仅包含运行中进程。';
  }catch(err){if(request===discoveryRequest)$('discovery-note').textContent=err.message;}
  finally{if(request===discoveryRequest)$('app-choice').disabled=false;}}
$('discover').onclick=async()=>{const button=$('discover');button.disabled=true;discoveryRequest++;
  try{const data=await api('/api/devices');
    choices('device-choice',data.devices.map(device=>({value:device.connect_key,
      text:`${device.connect_key} · ${device.transport} · ${device.state}`,disabled:!device.usable})),'请选择设备');
    let key=$('connect-key').value.trim();const usable=data.devices.filter(device=>device.auto_selectable);
    if(!key&&usable.length===1){key=usable[0].connect_key;$('connect-key').value=key;}
    $('device-choice').value=key;
    if(key)await readApps(key);else{$('discovery-note').textContent=data.devices.length?'请选择设备后读取应用。':'没有可用设备；检查连接与调试授权。';
      choices('app-choice',[],'选择后填入包名');}
  }catch(err){$('discovery-note').textContent=err.message;}finally{button.disabled=false;}};
$('device-choice').onchange=()=>{const key=$('device-choice').value;$('connect-key').value=key;
  discoveryRequest++;choices('app-choice',[],'选择后填入包名');if(key)readApps(key);};
$('connect-key').addEventListener('input',()=>{discoveryRequest++;choices('app-choice',[],'选择后填入包名');$('app-choice').disabled=false;});
$('app-choice').onchange=()=>{if($('app-choice').value)$('package').value=$('app-choice').value;};
$('prev-page').onclick=()=>selectHistory(selectedRun,Math.max(0,pageOffset-pageSize));
$('next-page').onclick=()=>selectHistory(selectedRun,pageOffset+pageSize);
$('live-tab').onclick=selectLive;
$('capture-form').addEventListener('submit',async event=>{event.preventDefault();$('error').textContent='';
  try{await api('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({package:$('package').value.trim(),duration:Number($('duration').value),
      chunk_rounds:Number($('chunk-rounds').value),
      connect_key:$('connect-key').value.trim()||null})});selectLive();}
  catch(err){$('error').textContent=err.message;}});
$('stop').onclick=async()=>{try{await api('/api/stop',{method:'POST',
  headers:{'Content-Type':'application/json'},body:'{}'});await refresh();}
  catch(err){$('error').textContent=err.message;}};
async function boot(){try{specs=(await api('/api/metrics')).metrics;buildCards();await refresh();
  if(historyOnly){$('page-subtitle').textContent='HarmonyOS 性能数据 · 历史看板';
    $('view-title').textContent='历史看板';
    if(lastRuns.length)await selectHistory(lastRuns[0].run_id);}
  setInterval(refresh,2000);}catch(err){$('error').textContent=err.message;}}
boot();
</script></body></html>'''
