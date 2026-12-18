// One projection for historical rows and embedded offline samples. Legacy
// auxiliary envelopes are handled here, never by individual report pages.
(function () {
  function eventSamples(row) {
    var p=row.payload||{};
    return row.event==='sample_batch'||(row.event==='diagnostic'&&p.kind==='ios_temperature_point_v1') ? p.samples||[] : [];
  }
  function waitingForGameFrame(key, metric) {
    return key==='fps' && metric.source==='RenderService.wagame_buffer' &&
      metric.value===null && metric.reason_code==='waiting_for_window';
  }
  function fromSamples(samples, meta) {
    var descriptors={}, signatures={}, changed=[];
    var templates=meta && meta.chart_metric_templates, templateSignatures=[];
    var points=samples.map(function(s){var values={},weights={},missingReasons,mode=s.observation_mode;Object.keys(s.metrics).forEach(function(k){
      var m=s.metrics[k], templateIndex=null;
      if(templates && Array.isArray(m)){
        templateIndex=m[0];
        m=s.metrics[k]=Object.assign({},templates[templateIndex],m[1]);
      }
      var targetInstance=s.target && s.target.recording_process_instance,signatureMetric=m;
      // Older recordings polled an independent frame reader on every resource round.
      if(waitingForGameFrame(k,m)){mode='metric_update';return;}
      if(typeof targetInstance==='string' && targetInstance &&
         ['wechat_host_process','wechat_host_process_unattributed','wechat_render_subprocess','wechat_process_unattributed'].includes(m.scope)){
        signatureMetric=Object.assign({},m,{scope:[m.scope.startsWith('wechat_host')?'wechat_host':'wechat_child',targetInstance]});
        if(descriptors[k] && (descriptors[k].attribution_varied || descriptors[k].scope!==m.scope))
          m=Object.assign({},m,{attribution_varied:true});
      }
      var shared=templateIndex!==null && signatureMetric===m;
      var sig=shared && templateSignatures[templateIndex];
      if(!sig){
        sig=window.PerfCharts.metricSignature(signatureMetric,k)+'|'+JSON.stringify(m.view||null);
        if(shared)templateSignatures[templateIndex]=sig;
      }
      if(signatures[k]&&signatures[k]!==sig&&changed.indexOf(k)<0)changed.push(k);
      signatures[k]=sig;descriptors[k]=m;values[k]=m.value;
      if(m.aggregation&&typeof m.aggregation.weight==='number'&&isFinite(m.aggregation.weight)&&m.aggregation.weight>0)weights[k]=m.aggregation.weight;
      if(m.value===null) {
        var reason=m.reason_code || m.reason;
        if(typeof reason==='string' && reason) (missingReasons ||= {})[k]=reason.slice(0,128);
      }
    });var point={time:s.source_timestamp.value,values:values,observation_mode:mode,observation_source:s.observation_source};
      if(missingReasons)point.missingReasons=missingReasons;
      var instance=s.instance ?? s.target?.recording_process_instance ?? s.target?.process_instance?.value ?? s.target?.process_id;
      if(instance!=null)point.instance=instance;
      if(s.round_gap)point.round_gap=s.round_gap;
      if(meta?.platform==='harmonyos'){
        var fps=s.metrics.fps, ft=s.metrics['frame_time.p50_ms'];
        if(fps?.value==null && fps?.reason_code && fps.reason_code!=='waiting_for_window')point.fps_reason=fps.reason_code;
        if(ft?.value==null && ft?.reason_code)point.interval_reason=ft.reason_code;
      }
      if(s.network_windows)point.network_windows=s.network_windows;
      if(Array.isArray(s.frame_intervals_ns))point.frame_intervals_ns=s.frame_intervals_ns;
      else if(s.payload&&Array.isArray(s.payload.frame_intervals_ns))point.frame_intervals_ns=s.payload.frame_intervals_ns;
      else if(meta && meta.platform==='harmonyos' && meta.execution==='device_capture') {
        // Earlier SmartPerf reports already contain the original per-round list.
        var old=s.metrics.frame_intervals_ns;
        if(old&&old.source==='SP_daemon.fpsJitters'&&old.unit==='ns'&&!old.reason_code&&
           Array.isArray(old.value)&&old.value.length&&typeof old.raw==='string'&&
           old.value.every(function(ns){return Number.isSafeInteger(ns)&&ns>0;})&&
           old.value.join(';;')===old.raw)point.frame_intervals_ns=old.value;
      }
      if(Object.keys(weights).length)point.weights=weights;return point;});
    var aggregates=meta?.network_totals?{network_totals:meta.network_totals}:null;
    if(meta && meta.platform==='harmonyos'){
      // Publish the very same verified windows used by the report totals. Discard
      // the whole provisional map if stream identity or interval validation failed.
      var windows=new Map();
      var frame=window.PerfPlatformCards.harmonyReportStutter(samples,points,changed,windows);
      if(frame)windows.forEach(function(counts,point){point.harmonyJankWindow=counts;});
      aggregates=Object.assign(aggregates||{},{harmonyStutter:frame});
    }
    if(samples.some(function(s){return !!s.observation_source;}))points.sort(function(a,b){return a.time-b.time;});
    return {samples:samples,descriptors:descriptors,points:points,changed:changed,aggregates:aggregates,
      origin:points.length?points[0].time:0,unit:samples.length?samples[0].source_timestamp.unit:null};
  }
  function fromRows(rows) {
    var samples=[],sampleCount=0,end=null,network=[];
    rows.forEach(function(r){
      var batch=eventSamples(r);
      // Diagnostic observations (iOS temperature) are plotted but have no batch ACK.
      if(r.event==='sample_batch')sampleCount+=batch.length;
      batch.forEach(function(s){samples.push(s);});
      if(r.event==='session_end')end=r.payload;
      if(r.event==='diagnostic'&&r.payload&&r.payload.kind==='ios_network_state_v1')network.push(r.payload.observation);});
    return Object.assign(fromSamples(samples,rows[0]),{end:end,sampleCount:sampleCount,networkObservations:network});
  }
  function fromLive(status) {
    return {descriptors:status.platform_latest||{},points:window.PerfCharts.recentLivePoints(status.platform_series||[],'time',status.platform_time_unit),
      origin:status.platform_origin||0,unit:status.platform_time_unit,changed:status.platform_changed_metrics||[]};
  }
  // Only the history overview requests CV. Consume original observations before
  // display hold/decimation, keeping one partial second and population moments.
  function fpsSeconds(key) {
    const second=1e9;
    let ns=0, frames=0, count=0, mean=0, m2=0, estimated=false, zeroSpan=0;
    function gap() {
      ns=frames=zeroSpan=0; // Never join partial seconds across lost coverage.
    }
    function commit(value=frames,repeat=1) {
      const delta=value-mean;
      count+=repeat;
      mean+=delta*repeat/count;
      m2+=delta*(value-mean)*repeat;
      ns=frames=0;
    }
    function rate(fps,duration) {
      if(!Number.isSafeInteger(duration)||duration<=0)return gap();
      if(fps===0)zeroSpan+=duration;
      else { estimated=true; zeroSpan=0; }
      if(ns+duration>=second){
        const part=second-ns;
        commit(frames+fps*part/second);
        duration-=part;
        if(duration>=second)commit(fps,Math.floor(duration/second));
        duration%=second;
      }
      frames+=fps*duration/second;
      ns+=duration;
    }
    function intervals(values,start,end) {
      // The first new frame after a confirmed static window can span that
      // same pause. Account for it once, including a pause at end of capture.
      for(let i=start;i<end;i++){
        let dt=values[i];
        if(zeroSpan && dt>zeroSpan)dt-=zeroSpan;
        zeroSpan=0;
        ns+=dt;
        // Frame endpoints belong to (start, end], including exact boundaries.
        if(ns>second){
          // Batch whole empty seconds so even a very long pause takes O(1).
          const crossed=Math.floor((ns-1)/second), remainder=ns-crossed*second;
          commit();
          if(crossed>1)commit(0,crossed-1);
          ns=remainder;
        }
        frames++;
        if(ns===second)commit();
      }
    }
    function result() {
      if(count<2 || !(mean>0))return null;
      const value=100*Math.sqrt(m2/count)/mean;
      return Number.isFinite(value)?{key,value,count,estimated}:null;
    }
    return {gap,rate,intervals,result};
  }
  function validIntervals(values) {
    return Array.isArray(values)&&values.length>0&&values.every(dt=>Number.isSafeInteger(dt)&&dt>0);
  }
  function androidFpsCv(prepared) {
    if(prepared.targetSwitched)return null;
    const seconds=fpsSeconds('fps');
    let target, layer, lastSeq, lastTime, continuous=false;
    function observe(data,time,seq,values,offset,length) {
      if(Number.isSafeInteger(seq)){
        if(seq<=lastSeq)return;
        if(lastSeq!=null && seq!==lastSeq+1)continuous=false;
        lastSeq=seq;
      }
      if(!Number.isFinite(time)||time<0){continuous=false;return;}
      if(time<=lastTime)return;
      const duration=Math.round((time-lastTime)*1e6);
      lastTime=time;
      if(data?.layer!==layer || (duration>1.5e9 && !length))continuous=false;
      layer=data?.layer;
      if(!continuous)seconds.gap();
      if(!Number.isFinite(data?.fps)||data.fps<0||data.error||data.reason_code==='target_background'){
        continuous=false;
        return;
      }
      // SurfaceFlinger's first ring after startup or a layer reset can
      // contain seconds of frames from before this observation. Rebase.
      if(continuous){
        if(data.fps===0)seconds.rate(0,duration);
        else if(length)seconds.intervals(values,offset,offset+length);
        else seconds.rate(data.fps,duration);
      }
      continuous=true;
    }
    for(const row of prepared.rows){
      if(row.target && target && row.target!==target)return null;
      if(row.target)target=row.target;
      if(row.fps_windows_dropped)continuous=false;
      const windows=row.fps_windows, values=row.frame_intervals_ns;
      if(Array.isArray(windows)&&windows.length){
        // A row may pack several native queries. Split only when the
        // individual counts account for the complete, ordered interval list.
        const aligned=validIntervals(values)&&windows.reduce((n,w)=>{
          const size=w?.data?.jank_total??0;
          return Number.isSafeInteger(size)&&size>=0?n+size:NaN;
        },0)===values.length;
        let offset=0;
        for(const w of windows){
          const length=aligned?w?.data?.jank_total||0:0;
          observe(w?.data,w?.sampled_t_ms,w?.seq,values,offset,length);
          offset+=length;
        }
      }else if(window.PerfCharts.metricIsFresh(row,'fps')){
        const meta=row.metric_meta?.fps;
        observe(row.fps,meta?.sampled_at_ms??row.t_ms,meta?.seq,values,0,validIntervals(values)?values.length:0);
      }
    }
    return seconds.result();
  }
  function platformFpsCv(points,key,unit,changed) {
    const scale={ns:1,us:1e3,ms:1e6,s:1e9}[unit];
    if(!key||!scale||changed?.includes(key))return null;
    const seconds=fpsSeconds(key);
    let lastTime,instance;
    for(const point of points){
      if(!(key in point.values))continue; // unrelated asynchronous update
      if(!Number.isFinite(point.time)||point.time<=lastTime)continue;
      const elapsed=Math.round((point.time-lastTime)*scale);
      lastTime=point.time;
      const fps=point.values[key], intervals=point.frame_intervals_ns;
      const reset=point.round_gap || (instance!=null && point.instance!=null && instance!==point.instance);
      if(point.instance!=null)instance=point.instance;
      if(reset)seconds.gap();
      if(!Number.isFinite(fps)||fps<0||point.fps_reason||point.held?.has(key)){
        seconds.gap();
        continue;
      }
      if(fps>0 && validIntervals(intervals)){
        seconds.intervals(intervals,0,intervals.length);
        continue;
      }
      // CoreProfile weights are device nanoseconds. Game-layer FPS carries
      // seconds. Older unweighted sources need adjacent source timestamps.
      const weight=point.weights?.[key];
      const duration=key==='fps.coreprofile_system_graphics'&&weight?Math.round(weight):
        key==='fps'&&weight?Math.round(weight*1e9):!reset&&elapsed<=1.5e9?elapsed:null;
      seconds.rate(fps,duration);
    }
    return seconds.result();
  }
  window.PerfReportModel={fromSamples:fromSamples,fromRows:fromRows,fromLive:fromLive,eventSamples:eventSamples,waitingForGameFrame:waitingForGameFrame,
    androidFpsCv:androidFpsCv,platformFpsCv:platformFpsCv};
})();
// Candidate snapshots are explicit observations, never automatic game ownership.
(function () {
  function detail(observation) {
    if (!observation) return 'CPU/内存未取得有效观测';
    var metrics=observation.metrics||{};
    function value(key,label) {
      var m=metrics[key]||{};
      return label+' '+(typeof m.value==='number'&&isFinite(m.value) ? m.value+' '+(m.unit||'单位未确认') : '暂无数据（'+(m.reason_code||observation.reason||'未返回')+'）');
    }
    var memory=metrics.mem_rss_kb ? value('mem_rss_kb','RSS 内存') : value('mem_pss_kb','PSS 内存');
    return value('cpu_process_pct','CPU')+' · '+memory+
      ' · '+(observation.observed_host_utc ? '主机读取完成 '+observation.observed_host_utc : '源时间戳 '+(observation.source_timestamp_ms==null?'未提供':observation.source_timestamp_ms)+' ms（时钟未对齐）');
  }
  function state(s) {
    var continuous=s.platform_capture_route==='ios_continuous';
    var manualApp=s.platform_capture_route==='app_recording';
    var ios=s.platform_capture_route==='ios_stream'||s.platform_capture_route==='ios_graphics'||s.platform_capture_route==='ios_combined'||s.platform_capture_route==='ios_network'||s.platform_capture_route==='ios_app_frames'||continuous;
    var owned=s.platform_capture_route==='controlled_app_owned_n60';
    var app=s.platform_capture_route==='ordinary_app_window'||ios||owned||manualApp;
    if(s.platform_capture_route!=='finite_stream_probe'&&!app)return null;
    var count=s.platform_samples||0;
    var plan=s.platform_capture_window||{}, total=app?(plan.rounds||(ios?3:30)):5;
    var timed=plan.mode==='duration';
    var title=continuous||manualApp?'多指标连续采集':timed?'受控连续采集':owned?'受控采集':app?'应用短测':'5轮验证', progress=count+'/'+total;
    if(plan.mode==='manual'){
      var saved='已保存 '+count+' 个样本';
      if(s.platform_failure_reason)return title+'失败 · '+saved+' · '+s.platform_failure_reason;
      if(s.phase==='saving')return '正在停止并保存 · '+saved;
      if(s.running)return title+'中 · '+saved+' · 点击停止结束采集';
      return title+(s.platform_terminal_status==='complete'||s.platform_terminal_status==='cancelled'?'已停止':'收尾中')+' · '+saved;
    }
    if(timed){
      var suffix='已保存 '+count+' 个样本 · '+plan.duration_s+'秒采集窗口，上限'+total+'点';
      if(s.running)return title+'中 · '+suffix+'；准备和归档另计';
      if(s.platform_failure_reason)return title+'失败 · '+suffix+' · '+s.platform_failure_reason;
      return title+(s.platform_terminal_status==='complete'?'已结束':s.platform_terminal_status==='cancelled'?'已停止':'收尾中')+' · '+suffix;
    }
    if(s.running)return title+'进度 '+progress+' · '+(count?'正在接收样本':'等待首个有效样本')+'；采集命令超时上限'+(app?(plan.timeout_s||45):25)+'秒，目标预检另计';
    if(s.platform_failure_reason)return title+'失败 · '+progress+' · '+s.platform_failure_reason;
    if(s.platform_terminal_status==='complete')return title+'已自动结束 · 已保存 '+progress+' 个样本';
    if(s.platform_terminal_status==='cancelled')return title+'已取消 · 已保存 '+progress+' 个样本';
    return title+'收尾中 · 已保存 '+progress+' 个样本';
  }
  window.PerfProcessObservation={detail:detail,state:state};
})();
// Shared raw-observation audit. No Android formulas, silent filtering or unit guessing.
(function () {
  function finite(v) { return typeof v === 'number' && isFinite(v); }
  function statistics(samples) {
    var metrics={};
    samples.forEach(function(s){Object.keys(s.metrics||{}).forEach(function(key){
      var m=s.metrics[key], sig=window.PerfCharts.metricSignature(m,key);
      var row=metrics[key];
      if(!row)row=metrics[key]={key:key,unit:m.unit,scope:m.scope,source:m.source,signature:sig,comparable:true,numeric:0,zero:0,suspect:0,unverified:0,min:null,max:null,mean:null};
      if(row.signature!==sig)row.comparable=false;
      var value=m.value, quality=typeof m.quality==='object'&&m.quality?m.quality.status:m.quality;
      if(quality==='suspect'||quality==='invalid')row.suspect++;
      if(m.semantic_status!=='verified')row.unverified++;
      if(!finite(value))return;
      row.numeric++;if(value===0)row.zero++;
      row.min=row.min===null?value:Math.min(row.min,value);row.max=row.max===null?value:Math.max(row.max,value);
      row.mean=row.mean===null?value:row.mean*((row.numeric-1)/row.numeric)+value/row.numeric;
    });});
    return Object.keys(metrics).map(function(key){
      var r=metrics[key];
      r.total=samples.filter(function(s){
        var metric=(s.metrics||{})[key];
        return metric ? !window.PerfReportModel.waitingForGameFrame(key,metric) : s.observation_mode!=='metric_update';
      }).length;
      r.missing=r.total-r.numeric;return r;
    });
  }
  function render(root,samples) {
    root.textContent='';var details=document.createElement('details');details.className='platform-observation-audit';
    var heading=document.createElement('summary');heading.textContent='原始观测统计与质量 · '+samples.length+' 个样本';details.appendChild(heading);
    var note=document.createElement('p');note.textContent='每项按自己的观测计算原始均值/最小/最大；其它来源未采该项不计缺失。包含0和可疑值，不补点、不修值、不套用Android统计。作用域和语义未验证时，这些数值不代表有效性能结论。';details.appendChild(note);
    var wrap=document.createElement('div');wrap.style.overflowX='auto';var table=document.createElement('table');table.className='platform-audit-table';
    var header=document.createElement('tr');['指标','单位 / 范围','数值 / 缺失 / 零值','原始均值 / 最小 / 最大','质量说明'].forEach(function(t){var e=document.createElement('th');e.textContent=t;header.appendChild(e);});table.appendChild(header);
    function number(v){return finite(v)?Number(v.toPrecision(7)).toString():'—';}
    statistics(samples).forEach(function(r){var flags=[];
      if(!r.comparable)flags.push('口径变化，禁止混合统计');
      if(r.unverified)flags.push('语义未验证 '+r.unverified);
      if(r.suspect)flags.push('可疑/无效标记 '+r.suspect+'（原值保留）');
      if(r.numeric&&r.zero===r.numeric)flags.push('数值全部为0，需核实来源');
      if(!r.unit||r.unit==='unknown')flags.push('单位未确认');
      var tr=document.createElement('tr'), show=r.comparable&&r.unit&&r.unit!=='unknown';
      var format=window.PerfCharts.isFpsUnit(r.unit)?window.PerfCharts.formatFps:number;
      [r.key,(r.unit||'未声明')+' / '+(r.scope||'未声明'),r.numeric+' / '+r.missing+' / '+r.zero,show?[r.mean,r.min,r.max].map(format).join(' / '):'—',flags.join('；')||'未收到额外质量标记'].forEach(function(t){var td=document.createElement('td');td.textContent=t;tr.appendChild(td);});table.appendChild(tr);
    });wrap.appendChild(table);details.appendChild(wrap);root.appendChild(details);
  }
  window.PerfPlatformSummary={statistics:statistics,render:render};
})();


/* Network indicators: observations only, never an interactive radio switch. */
(function () {
  'use strict';
  var icons = {
    wifi: '<circle cx="12" cy="19" r="1.5" fill="currentColor" stroke="none"/><path class="net-arc net-arc-1" d="M8.8 15.3a5 5 0 0 1 6.4 0"/><path class="net-arc net-arc-2" d="M5.7 11.7a9.7 9.7 0 0 1 12.6 0"/><path class="net-arc net-arc-3" d="M2.8 8a14.2 14.2 0 0 1 18.4 0"/>',
    cellular: '<path class="net-arrow-down" d="M8 4v16l-4-4"/><path class="net-arrow-up" d="M16 20V4l4 4"/>',
    unknown: '<circle cx="12" cy="12" r="7" stroke-dasharray="2 3"/>'
  };
  function normalize(value) {
    if (!value || typeof value !== 'object') return {kind:'unknown',active:false,label:'网络未获取'};
    var raw = value.state || value.default_transport || value.display_label || '';
    if (['wifi','wifi_associated','wifi_link_active','Wi-Fi 已连接','Wi-Fi 链路已连接'].indexOf(raw)>=0)
      return {kind:'wifi',active:true,label:'Wi-Fi'};
    if (['wifi_not_associated','wifi_link_inactive','Wi-Fi 未连接','Wi-Fi 链路未连接'].indexOf(raw)>=0)
      return {kind:'wifi',active:false,label:'Wi-Fi 未连接'};
    if (['cellular','mobile','蜂窝网络','移动网络'].indexOf(raw)>=0)
      return {kind:'cellular',active:true,label:'移动网络'};
    return {kind:'unknown',active:false,label:'网络未获取'};
  }
  function glyph(kind) {
    return '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'+(icons[kind]||icons.unknown)+'</svg>';
  }
  function update(root, value, animate) {
    if (!root) return;
    var state=normalize(value), key=state.kind+':'+state.active;
    if (root.dataset.networkKey===key) return;
    var previous=root.dataset.networkKey;
    root.dataset.networkKey=key;
    root.className='network-status';
    root.setAttribute('role','status');
    root.setAttribute('aria-label','网络：'+state.label);
    var badge=document.createElement('span');
    badge.className='network-symbol network-'+state.kind+(state.active?' is-active':' is-inactive');
    if(previous && animate!==false)badge.className+=' network-transition';
    badge.innerHTML=glyph(state.kind);
    var label=document.createElement('span');label.textContent=state.label;
    root.replaceChildren(badge,label);
  }
  function changes(observations) {
    var previous=null, result=[];
    (observations||[]).forEach(function(o){
      if(!o || o.availability!=='supported' || !['wifi','cellular'].includes(o.state) || !Number.isFinite(o.observed_host_perf_ns))return;
      if(previous && previous.state!==o.state)result.push({time:o.observed_host_perf_ns,state:o.state,from:previous.state});
      previous=o;
    });return result;
  }
  function timeline(root, observations, points, origin, unit, start, end) {
    root.replaceChildren();root.hidden=true;
    if(unit!=='ns' || !points.length)return;
    var first=points[0].time,last=points[points.length-1].time;
    var lo=first+(last-first)*start/100,hi=first+(last-first)*end/100;
    if(!(hi>lo))return;
    changes(observations).forEach(function(change){
      if(change.time<lo || change.time>hi)return;
      var marker=document.createElement('span'),label=normalize({state:change.state}).label;
      marker.className='network-change-marker network-symbol is-active';marker.tabIndex=0;
      marker.style.left=((change.time-lo)/(hi-lo)*100)+'%';
      marker.innerHTML=glyph(change.state);
      marker.title=((change.time-origin)/1e9).toFixed(1)+' 秒：'+normalize({state:change.from}).label+' → '+label+'（首次观测到变化）';
      marker.setAttribute('aria-label',marker.title);root.appendChild(marker);root.hidden=false;
    });
  }
  function reportDevice(device, observations) {
    if (!observations || !observations.length) return device;
    var network=(device||{}).network_state;
    observations.forEach(function(o) {
      if (!o) return;
      var state=o.state;
      if (state==='unknown' && o.observed_host_perf_ns!=null &&
          (o.basis==='cellular_traffic_with_wifi_unassociated' ||
           ['wifi_link_inactive','wifi_not_associated'].includes(o.reason))) {
        if (network && network.state==='cellular') return;
        state='wifi_not_associated';
      }
      if (state==='wifi' || state==='cellular' || state==='wifi_not_associated' || !network)
        network={state:state};
    });
    return Object.assign({},device,{network_state:network});
  }
  window.PerfNetworkStatus={normalize:normalize,glyph:glyph,update:update,changes:changes,timeline:timeline,reportDevice:reportDevice};
})();
