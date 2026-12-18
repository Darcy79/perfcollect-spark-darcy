// Shared metric cards: presentation only, never reuse Android KPI formulas.
(function () {
  var titles = {
    fps:'帧率', cpu_process_pct:'进程 CPU', cpu_total_pct:'整机 CPU',
    'cpu.process_percent_of_core':'进程 CPU（单核100%）', 'cpu.process_percent_of_device_capacity':'进程占整机%',
    mem_pss_kb:'PSS 内存', 'memory.phys_footprint_bytes':'进程物理占用',
    'memory.resident_bytes':'进程驻留内存', 'memory.virtual_bytes':'进程虚拟内存',
    'memory.compressed_bytes':'进程压缩内存', 'memory.anonymous_bytes':'进程匿名内存',
    'memory.resident_private_bytes':'进程私有驻留内存', 'memory.resident_shared_bytes':'进程共享驻留内存',
    'memory.purgeable_bytes':'进程可清理内存', 'memory.anonymous_peak_bytes':'进程匿名内存原生峰值',
    'memory.wired_bytes':'进程 Wired 内存',
    'io.process_disk_read_bytes':'磁盘读原生字节计数', 'io.process_disk_written_bytes':'磁盘写原生字节计数',
    'io.process_disk_read_bytes_per_second':'磁盘读取', 'io.process_disk_write_bytes_per_second':'磁盘写入',
    'process.thread_count':'进程线程数', 'cpu.system_total_pct':'整机 CPU',
    sys_mem_available_kb:'系统可用内存',sys_mem_free_kb:'系统空闲内存',sys_mem_total_kb:'系统总内存',
    mem_gpu_kb:'进程 GPU 内存',mem_graphic_kb:'进程图形内存',
    mem_native_heap_kb:'Native 堆 PSS',mem_arkts_heap_kb:'ArkTS 堆 PSS',
    mem_swap_pss_kb:'Swap PSS',mem_swap_kb:'Swap',
    mem_heap_size_kb:'堆容量',mem_heap_alloc_kb:'堆已分配',mem_heap_free_kb:'堆空闲',
    gpu_cur_freq:'GPU 频率',therm_battery_c:'电池温度',
    net_down_delta:'网络接收增量', net_up_delta:'网络发送增量',
    'network.process_rx_bytes':'进程网络累计接收', 'network.process_tx_bytes':'进程网络累计发送',
    'temperature.battery_c':'电池温度', therm_soc_c:'SoC 温度', therm_shell_back_c:'机身背面温度',
    therm_shell_front_c:'机身正面温度',therm_shell_frame_c:'机身边框温度',
    therm_system_h_c:'系统传感器温度',gpu_load:'GPU 负载',
    'gpu.device_utilization':'GPU设备利用率候选', 'gpu.renderer_utilization':'GPU Renderer候选', 'gpu.tiler_utilization':'GPU Tiler候选'
  };
  var keys = Object.keys(titles), owners = new Map();
  // Views travel with metric observations: historical and offline reports do
  // not depend on the currently installed adapter or a mutable global catalog.
  var batteryView = {version:1,label:'电池温度',group:'温度',color:'#ffab40',summary:['mean','max']};
  var builtinViews = {'temperature.battery_c':batteryView, therm_battery_c:batteryView};
  function gameLayerFps(metric) {
    return metric && metric.source==='RenderService.wagame_buffer' && metric.scope==='game_render_layer' && metric.unit==='fps';
  }
  var {gameJankKeys,smartPerfJankKeys,networkDirection}=window.PerfMetricContract;
  function harmonyJankKeys(descriptors) {
    var fps=descriptors.fps || {};
    if(gameLayerFps(fps) || gameJankKeys.some(k=>descriptors[k]))return gameJankKeys;
    if(fps.source==='SP_daemon.fps' || smartPerfJankKeys.some(k=>descriptors[k]))return smartPerfJankKeys;
    return [];
  }
  function harmonyReportStutter(samples, points, changed, chartWindows) {
    if(!Array.isArray(samples)||!Array.isArray(points)||samples.length!==points.length)return null;
    var source=null,total=0,delayed=0,jankCount=0,bigJankCount=0,frameTargetEpoch=0;
    var targetIdentity={},seen=new Map();
    function sameIdentity(fields) {
      return Object.keys(fields).every(function(key){
        var value=fields[key];
        if(value==null)return true;
        if(typeof value!=='string'&&!Number.isSafeInteger(value))return false;
        if(Object.prototype.hasOwnProperty.call(targetIdentity,key))return targetIdentity[key]===value;
        targetIdentity[key]=value;return true;
      });
    }
    for(var i=0;i<samples.length;i++){
      var sample=samples[i],point=points[i];
      if(!sample||!sample.metrics||!point||point.time!==sample.source_timestamp?.value)return null;
      var metrics=sample.metrics,fps=metrics.fps||{},frame=sample.frame_interval_observation;
      var native=metrics.frame_intervals_ns,intervals=point.frame_intervals_ns;
      var game=gameLayerFps(fps),smartFps=fps.source==='SP_daemon.fps'&&fps.unit==='fps';
      var smart=smartFps||native?.source==='SP_daemon.fpsJitters';
      if(game&&fps.reason_code==='layer_changed')frameTargetEpoch++;
      var gameCounts=gameJankKeys.map(key=>metrics[key]?.value),smartCounts=smartPerfJankKeys.map(key=>metrics[key]?.value);
      var hasGameCount=gameCounts.some(value=>value!=null),hasSmartCount=smartCounts.some(value=>value!=null);
      if(intervals!=null&&!Array.isArray(intervals))return null;
      var hasFrames=intervals?.length>0;
      var active=fps.value!=null&&fps.value!==0;
      if(!hasFrames&&!active&&!hasGameCount&&!hasSmartCount&&!frame&&!native?.value?.length)continue;
      if((!game&&!smart)||(game&&hasSmartCount)||(!game&&hasGameCount)||(!game&&active&&!smartFps))return null;
      if(!game&&!hasFrames&&!hasSmartCount&&!frame)continue;
      var kind=game?'game':'smartperf';
      if(source&&source!==kind)return null;
      source=kind;
      var counts=game?gameCounts:smartCounts;
      if(game&&(!Number.isFinite(fps.value)||fps.value<=0||fps.reason_code))return null;
      var target=sample.target||{};
      if(typeof target.app_id!=='string'||!target.app_id||!sameIdentity({app:target.app_id}))return null;
      if(!game&&!sameIdentity({pid:target.process_id,generation:target.target_generation,
                              instance:target.recording_process_instance??target.process_instance?.value}))return null;
      if(!hasFrames){
        if(hasGameCount||hasSmartCount||frame||native?.value?.length)return null;
        continue;
      }
      var timestamp;
      if(game){
        var stamp=frame?.source_timestamp,duration=frame?.window_duration_ns,end=frame?.window_end_host_monotonic_ns;
        var fpsWindow=fps.native_window;
        if(frame?.source!=='RenderService.wagame_buffer.presentTime'||frame.scope!=='game_render_layer'||
           stamp?.unit!=='ns'||stamp.clock_domain!=='RenderService_present'||!Number.isSafeInteger(stamp.value)||stamp.value<=0||
           !Number.isSafeInteger(end)||!Number.isSafeInteger(duration)||duration<=0||duration>end||
           ('observed_host_monotonic_ns' in fps&&fps.observed_host_monotonic_ns!==end)||
           (fpsWindow!=null&&(fpsWindow.duration_ns!==duration||fpsWindow.end_host_monotonic_ns!==end))||
           (native&&native.source==='SP_daemon.fpsJitters'&&native.value?.length))return null;
        var layer=frame.layer;
        if(!sameIdentity({layer:typeof layer==='string'?layer:layer?.name,node:frame.node_id??layer?.node_id,
                          layerId:frame.layer_id??layer?.layer_id,queue:frame.buffer_queue_id??layer?.buffer_queue_id,
                          frameGeneration:frame.target_generation,frameTargetEpoch:frameTargetEpoch}))return null;
        timestamp=stamp.value;
      }else{
        if(frame||native?.source!=='SP_daemon.fpsJitters'||native.unit!=='ns'||native.reason_code||
           !Array.isArray(native.value)||native.value.length!==intervals.length||
           (native.raw!=null&&native.raw!==intervals.join(';;')))return null;
        var clock=sample.source_timestamp;
        if(!Number.isFinite(clock?.value)||clock.value<=0||!clock.unit||!clock.clock_domain||
           !sameIdentity({clock:clock.clock_domain,timeUnit:clock.unit}))return null;
        timestamp=clock.value;
      }
      var previous=seen.get(timestamp),frameTotal=0,jankTime=0,janks=0,big=0;
      if(previous&&previous.length!==intervals.length)return null;
      for(var j=0;j<intervals.length;j++){
        var ns=intervals[j];
        if(!Number.isSafeInteger(ns)||ns<=0||(previous&&previous[j]!==ns)||(!game&&native.value[j]!==ns))return null;
        frameTotal+=ns;
        if(ns>=100000000){jankTime+=ns;janks++;if(ns>=300000000)big++;}
      }
      if((counts[0]!=null&&counts[0]!==janks)||(counts[1]!=null&&counts[1]!==big))return null;
      if(chartWindows && (previous || counts.some(value=>value==null)))
        chartWindows.set(point,previous?false:[janks,big]);
      if(previous)continue;
      seen.set(timestamp,intervals);
      total+=frameTotal;delayed+=jankTime;jankCount+=janks;bigJankCount+=big;
    }
    var relevant=source==='game'?['fps','frame_interval_observation'].concat(gameJankKeys):
      ['frame_intervals_ns'].concat(smartPerfJankKeys);
    return total>0&&Number.isSafeInteger(total)&&!(changed||[]).some(key=>relevant.includes(key))
      ? {source:source,jankCount:jankCount,bigJankCount:bigJankCount,stutterPct:delayed/total*100} : null;
  }
  function metricView(key, metric) {
    // Older Harmony reports may carry their own view definitions for retired sensors.
    if(key==='therm_gpu_c'||key==='therm_cluster0_c'||key==='therm_npu_c')return null;
    var v=metric && metric.view || builtinViews[key];
    if(!v || v.version!==1 || typeof v.label!=='string' || !v.label.length || v.label.length>120 ||
       typeof v.group!=='string' || !v.group.length || v.group.length>120 ||
       !/^#[0-9a-fA-F]{6}$/.test(v.color) || !Array.isArray(v.summary) || v.summary.length>3 ||
       v.summary.some(function(s,i){return ['mean','min','max','sum','weighted_mean'].indexOf(s)<0 || v.summary.indexOf(s)!==i;}))return null;
    var frameLabels={'fps.coreprofile_system_graphics':'FPS','jank.coreprofile_system_graphics':'Jank',
      'jank.coreprofile_system_graphics_big':'BigJank','stutter.coreprofile_system_graphics':'Stutter'};
    if(diskRate(key))return Object.assign({},v,{group:'进程磁盘读写速率'});
    return frameLabels[key]?Object.assign({},v,{label:frameLabels[key]}):v;
  }
  function registeredKeys(descriptors) {
    return Object.keys(descriptors).filter(function(k){return !!metricView(k,descriptors[k]);});
  }
  function viewGroups(descriptors, groups) {
    var registered=registeredKeys(descriptors), result=groups.map(function(g){
      var kept=g[1].map(function(k,i){return {key:k,color:g[2][i]};}).filter(function(x){return registered.indexOf(x.key)<0;});
      return [g[0],kept.map(function(x){return x.key;}),kept.map(function(x){return x.color;})];
    });
    registered.forEach(function(k){var v=metricView(k,descriptors[k]),g=result.find(function(g){return g[0]===v.group;});
      if(!g){g=[v.group,[],[]];result.push(g);}g[1].push(k);g[2].push(v.color);});
    return result.filter(function(g){return g[1].length;});
  }
  function objectKeys(descriptors) {
    return Object.keys(descriptors).filter(function(k){return /^fps\.object_[a-f0-9]{12}$/.test(k);}).sort().slice(0,64);
  }
  function requestKeys(descriptors, selected) {
    // The status endpoint accepts 64 keys. Keep all active object streams before optional metrics.
    return [selected].concat(objectKeys(descriptors || {}),registeredKeys(descriptors || {}),keys).filter(function(k,i,a){return k && a.indexOf(k)===i;}).slice(0,64);
  }
  function observedPoints(points,key) {
    return points.filter(function(p){return p.observation_mode!=='metric_update'||Object.prototype.hasOwnProperty.call(p.values,key);});
  }
  function processOwner(metric) {
    var scope=metric && metric.scope;
    if(scope==='wechat_host_process' || scope==='wechat_host_process_unattributed')return '微信主进程';
    if(metric && metric.attribution_varied && (scope==='wechat_render_subprocess'||scope==='wechat_process_unattributed'))return '微信子进程';
    if(scope==='wechat_render_subprocess')return '微信渲染子进程';
    if(scope==='wechat_process_unattributed')return '微信子进程（归属未确认）';
    return '';
  }
  function attributedLabel(label,metric) {
    var owner=processOwner(metric);
    return owner ? label+' · '+owner : label;
  }
  function gamePssLabel(metric, prefix, current) {
    var owner=processOwner(metric);
    if(!owner)return null;
    var confirmed=(metric.scope==='wechat_host_process' || metric.scope==='wechat_render_subprocess') &&
      (metric.scope_reason==='render_service_producer_pid' || metric.scope_reason==='live_binder_flush_correlation');
    if(confirmed && (current || !metric.attribution_varied))return prefix+'小游戏进程内存（PSS）';
    return prefix+(metric.scope.startsWith('wechat_host')?'微信主进程':'微信子进程')+'内存（PSS）';
  }
  function metricName(key,m,descriptors) {
    if(key==='mem_pss_kb' && processOwner(m))return gamePssLabel(m,'',false);
    return attributedLabel(metricBaseName(key,m,descriptors),m);
  }
  function metricBaseName(key,m,descriptors) {
    var direction=networkDirection(key,m);
    if(direction)return direction;
    var view=metricView(key,m);if(view)return view.label;
    if(/^fps\.object_[a-f0-9]{12}$/.test(key)){
      if(m&&m.label&&!/PID|[a-f0-9]{6}$/i.test(m.label))return m.label;
      var objects=objectKeys(descriptors||{});
      return objects.length>1?'应用 FPS（图形对象 '+(objects.indexOf(key)+1)+'）':'应用 FPS';
    }
    if(key.indexOf('gpu.')===0&&m&&m.unit==='%'&&m.statistic==='source_utilization_percent')
      return {'gpu.device_utilization':'GPU设备利用率（整机）','gpu.renderer_utilization':'GPU Renderer（整机引擎）','gpu.tiler_utilization':'GPU Tiler（整机引擎）'}[key]||key;
    if(key==='fps'&&m&&m.scope==='display')return String(m.source||'').includes('CoreAnimationFramesPerSecond')?'CoreAnimation FPS（参考）':'FPS（全屏）';
    if(key==='fps'&&m&&m.scope==='unknown')return 'FPS';
    return titles[key]||key;
  }
  function scopeLabel(scope) {
    return {process:'进程',device:'整机',system:'系统',display:'全屏',engine:'图形引擎',unknown:'范围未确认'}[scope]||scope||'范围未确认';
  }
  function data(points, key, origin, unit) {
    points=observedPoints(points,key);
    var scale = {ns:1e9,us:1e6,ms:1e3,s:1}[unit] || 1, gaps=[];
    for(var i=1;i<points.length;i++)if(points[i].time>points[i-1].time)gaps.push(points[i].time-points[i-1].time);
    gaps.sort(function(a,b){return a-b;});
    var threshold=gaps.length?gaps[Math.floor(gaps.length/2)]*3:Infinity, rows=[];
    points.forEach(function(p,i){
      if(i&&p.time-points[i-1].time>threshold)rows.push([(points[i-1].time-origin)/scale,null]);
      var value=p.values[key];
      var row=[(p.time-origin)/scale,typeof value==='number'&&isFinite(value)?value:null];
      if(p.held?.has(key)) row.held=true;
      rows.push(row);
    });
    return rows;
  }
  var nextId = 0;
  var metricGroups = [
    ['FPS', ['fps'], ['#4fc3f7']],
    ['CPU 占用', ['cpu_process_pct','cpu_total_pct','cpu.process_percent_of_core','cpu.process_percent_of_device_capacity','cpu.system_total_pct'], ['#ffd54f','#81c784','#ffd54f','#ba68c8','#81c784']],
    ['进程线程数', ['process.thread_count'], ['#4db6ac']],
    ['内存', ['mem_pss_kb','memory.phys_footprint_bytes'], ['#ba68c8','#ffca28']],
    ['进程驻留内存', ['memory.resident_bytes','memory.resident_private_bytes','memory.resident_shared_bytes'], ['#ffca28','#ba68c8','#80deea']],
    ['进程虚拟内存', ['memory.virtual_bytes'], ['#b39ddb']],
    ['进程内存细分', ['memory.compressed_bytes','memory.anonymous_bytes','memory.purgeable_bytes'], ['#80cbc4','#ffab40','#f48fb1']],
    ['原生峰值与 Wired 内存', ['memory.anonymous_peak_bytes','memory.wired_bytes'], ['#ef9a9a','#81c784']],
    ['磁盘原生字节计数（非速率）', ['io.process_disk_read_bytes','io.process_disk_written_bytes'], ['#4dd0e1','#f06292']],
    ['进程磁盘读写速率', ['io.process_disk_read_bytes_per_second','io.process_disk_write_bytes_per_second'], ['#4dd0e1','#f06292']],
    ['系统内存', ['sys_mem_available_kb','sys_mem_free_kb'], ['#81c784','#4fc3f7']],
    ['图形内存', ['mem_gpu_kb','mem_graphic_kb'], ['#ce93d8','#80deea']],
    ['堆内存', ['mem_native_heap_kb','mem_arkts_heap_kb'], ['#ffab40','#80cbc4']],
    ['堆分配', ['mem_heap_size_kb','mem_heap_alloc_kb','mem_heap_free_kb'], ['#b39ddb','#ffab40','#80cbc4']],
    ['交换内存', ['mem_swap_pss_kb','mem_swap_kb'], ['#f48fb1','#b39ddb']],
    ['进程网络累计字节（非速率）', ['network.process_rx_bytes','network.process_tx_bytes'], ['#4dd0e1','#f06292']],
    ['网络流量', ['net_down_delta','net_up_delta'], ['#4dd0e1','#f06292']],
    ['温度', ['therm_soc_c','therm_shell_back_c','therm_shell_front_c','therm_battery_c','temperature.battery_c'], ['#ff7043','#aed581','#4fc3f7','#ffab40','#ffab40']],
    ['其他温度传感器', ['therm_shell_frame_c','therm_system_h_c'], ['#ffab40','#80cbc4']],
    ['GPU 频率', ['gpu_cur_freq'], ['#80cbc4']],
    ['GPU 负载', ['gpu_load','gpu.device_utilization','gpu.renderer_utilization','gpu.tiler_utilization'], ['#b39ddb','#80cbc4','#ffab40','#f48fb1']]
  ];
  function finite(v) { return typeof v==='number' && isFinite(v); }
  var {smartPerfMemory,displayUnit,factor,platformDisplayPoints,processResourceObserved}=window.PerfMetricContract;
  var diskRate=window.PerfCharts.isProcessDiskRate;
  var formatFps=window.PerfCharts.formatFps;
  var isFpsUnit=window.PerfCharts.isFpsUnit;
  var diskReasons={
    permission_denied:'设备拒绝读取进程磁盘计数',
    process_disk_first_window:'等待下一次进程磁盘计数',
    process_disk_counter_unavailable:'设备未提供磁盘计数',
    process_disk_not_observed:'尚未收到磁盘观测',
    process_disk_window_discontinuity:'采样窗口中断',
    process_disk_counter_reset:'磁盘计数已重置',
    process_disk_wall_arrival_unverified:'缺少有效的主机接收时间，无法校验设备采样间隔',
    process_disk_wall_delta_unverified:'设备采样间隔与主机接收间隔的校验未通过',
    process_disk_storage_target_unverified:'存储统计中的目标进程号未确认',
    process_disk_storage_counters_unverified:'目标进程的磁盘读写计数未通过校验',
    process_disk_storage_source_unknown:'设备返回的磁盘计数来源未知',
    process_disk_source_changed:'磁盘计数来源或时钟已切换，等待下一次观测',
    target_instance_changed:'目标进程实例已变化',
    target_instance_unverified:'目标进程实例尚未确认',
    timeout:'读取超时',
    'Native cumulative disk counter unavailable':'设备未提供有效的磁盘计数',
    'Verified process instance or device sampling clock unavailable':'缺少已确认的进程实例或设备采样时钟',
    'No adjacent cumulative disk baseline':'等待相邻的磁盘计数',
    'Selected process instance changed':'目标进程实例已变化',
    'Device Sysmon sampling window is discontinuous':'设备采样窗口中断',
    'Native cumulative disk counter regressed':'磁盘计数已回退'
  };
  function diskMissingReason(m,changed) {
    if(changed)return '会话内指标口径发生变化';
    if(!m.unit||m.unit==='unknown')return '单位未确认';
    var reason=[m.reason_code,m.quality&&m.quality.reason,m.window&&m.window.reason,m.reason]
      .find(function(v){return typeof v==='string'&&v.trim()&&v!=='unknown';});
    return reason?(Object.hasOwn(diskReasons,reason)?diskReasons[reason]:reason.slice(0,240)):'当前窗口无有效观测';
  }
  var diskRateFormat = new Intl.NumberFormat('zh-CN', {maximumSignificantDigits:4});
  function formatDiskRate(value) { return diskRateFormat.format(value); }
  function fmt(v,unit) {
    if(isFpsUnit(unit))return formatFps(v);
    return finite(v) ? Number(v.toFixed(2)).toLocaleString() : '—';
  }
  function systemMemory(m) { return smartPerfMemory(m)&&/^SP_daemon\.mem(Total|Free|Available)$/.test(m.source); }
  function memoryText(mb) { return finite(mb) ? fmt(mb>=1024?mb/1024:mb)+' '+(mb>=1024?'GB':'MB') : '—'; }
  function displayText(v,m,key) { return displayChartValue(finite(v)?v/factor(m,key):null,m,key); }
  function displayChartValue(value,m,key) { if(systemMemory(m))return memoryText(value);
    if(!finite(value))return '—';
    return (diskRate(key)?formatDiskRate(value):fmt(value,m.unit))+' '+displayUnit(m,key); }
  function rangeStats(key,metric,descriptors,points) {
    var view=metricView(key,metric),rules=view?view.summary:[];
    var weighted=(key==='fps' && gameLayerFps(metric)) || rules.includes('weighted_mean');
    var mode=rules.includes('sum')?'sum':weighted?'weighted_mean':'mean';
    var divisor=factor(metric,key);
    var label=metricName(key,metric,descriptors);
    var values=points.map(function(p){var v=p.values[key];return finite(v)?v/divisor:null;});
    var unit=metric.unit==='count'&&key!=='process.thread_count'?'次':displayUnit(metric,key);
    if(/^(?:memory\.|(?:sys_)?mem_\w+_kb$)/.test(key) && mode==='mean')
      return window.PerfCharts.memoryRangeLines(label,values,unit,points,key);
    return window.PerfCharts.rangeStatsLine(label,values,unit,mode,
      mode==='weighted_mean'?points.map(function(p){return (p.weights||{})[key];}):null,
      diskRate(key)?formatDiskRate:null);
  }
  function summaryItems(descriptors,points,changed,forReport) {
    var cache={},items=[];changed=changed||[];
    function stats(key) {
      if(cache[key])return cache[key];
      var m=descriptors[key];
      if(!m||!m.unit||m.unit==='unknown'||changed.indexOf(key)>=0)return null;
      var divisor=factor(m,key);
      var result=window.PerfCharts.valueStats(points.map(function(p){var v=p.values[key];return finite(v)?v/divisor:null;}));
      var total=0,weight=0,weighted=0,missingWeight=false;
      points.forEach(function(p){var v=p.values[key],w=(p.weights||{})[key];if(!finite(v))return;
        total+=v/divisor;
        if(finite(w)&&w>0){weighted+=v/divisor*w;weight+=w;}else missingWeight=true;
      });
      result.sum=total;
      result.weighted_mean=weight>0&&!missingWeight?weighted/weight:null;
      return result.count ? (cache[key]=result) : null;
    }
    function add(key,field,label,hero,registered) {
      if(metricView(key,descriptors[key])&&!registered)return;
      var value=stats(key);if(!value||!finite(value[field]))return;
      var pssLabel=key==='mem_pss_kb' && gamePssLabel(descriptors[key],field==='max'?'峰值':'平均',false);
      var unit=descriptors[key].unit;
      var display=forReport && key==='stutter.coreprofile_system_graphics' ? value[field].toFixed(2)
        : isFpsUnit(unit) ? formatFps(value[field])
        : diskRate(key)?formatDiskRate(value[field]):Number(value[field].toFixed(unit==='ratio'?2:1)).toLocaleString();
      items.push({key:key,field:field,numericValue:value[field],signature:window.PerfCharts.metricSignature(descriptors[key],key),label:pssLabel||attributedLabel(label,descriptors[key]),value:display,unit:displayUnit(descriptors[key],key),hero:!!hero});
    }
    var cpu=['cpu_process_pct','cpu.process_percent_of_core'].find(function(k){return stats(k);});
    var memory=['mem_pss_kb','memory.phys_footprint_bytes','memory.resident_bytes'].find(function(k){return stats(k);});
    objectKeys(descriptors).forEach(function(key){
      var label=metricBaseName(key,descriptors[key],descriptors);
      add(key,'mean',label+' · 平均',true);
      add(key,'min',label+' · 最低观测');

    });
    var fpsScope=descriptors.fps&&descriptors.fps.scope, fpsSuffix=fpsScope==='display'?(String(descriptors.fps.source||'').includes('CoreAnimationFramesPerSecond')?'（CoreAnimation参考）':'（全屏）'):'';
    if(gameLayerFps(descriptors.fps)){
      // Archived game-layer views can declare an empty summary while carrying exact window weights.
      add('fps','weighted_mean','平均帧率（游戏图层）',true,true);
    }else{
      add('fps','mean','平均帧率'+fpsSuffix,true);
      add('fps','min',fpsScope==='display'?'最低帧率（全屏观测）':'最低帧率（观测）'+fpsSuffix);
    }
    if(cpu)add(cpu,'mean',cpu==='cpu.process_percent_of_core'?'平均进程CPU（单核100%）':'平均进程CPU',true);
    if(memory){var name=memory==='mem_pss_kb'?'PSS':memory==='memory.phys_footprint_bytes'?'物理占用':'驻留';
      add(memory,'max','峰值内存（'+name+'）',true);add(memory,'mean','平均内存（'+name+'）');}
    registeredKeys(descriptors).forEach(function(k){var v=metricView(k,descriptors[k]);
      if(k==='therm_battery_c' || k==='temperature.battery_c'){
        add(k,'mean','平均温度',false,true);
        return;
      }
      if((k==='fps' && gameLayerFps(descriptors[k])) || k==='cpu_total_pct' || k==='cpu.system_total_pct' ||
         (k.startsWith('therm_') && k!=='therm_battery_c'))return;
      v.summary.forEach(function(s){
        var suffix=forReport && s==='weighted_mean' ? '' : ' · '+({mean:'平均',min:'最低',max:'最高',sum:'合计',weighted_mean:'时长加权平均'}[s]);
        var label=forReport && k==='fps.coreprofile_system_graphics' && s==='weighted_mean' ? '平均帧率' : v.label+suffix;
        add(k,s,label,false,true);
      });
    });
    return items;
  }
  function node(tag, cls, text, parent) {
    var e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;if(parent)parent.appendChild(e);return e;
  }
  function frameTailCards(tails) {
    return [
      {key:'frame_p95_ms',field:'p95',label:'帧时间 P95',numericValue:tails.p95_ms,value:fmt(tails.p95_ms),unit:'ms'},
      {key:'low1',field:'low1',label:'1% Low',numericValue:tails.low1,value:formatFps(tails.low1),unit:'FPS'},
      {key:'low5',field:'low5',label:'5% Low',numericValue:tails.low5,value:formatFps(tails.low5),unit:'FPS'}
    ];
  }
  // The chart legends still name the aggregation. Report cards and comparison rows
  // use the short metric name without changing its field or its source signature.
  function reportSummaryItems(descriptors, points, changed, aggregates) {
    var items=summaryItems(descriptors,points,changed,true);
    var frame=aggregates && aggregates.harmonyStutter;
    if(!frame)return items;
    var counts=frame.source==='game'?gameJankKeys:smartPerfJankKeys;
    var intervalMetric=descriptors[counts[0]] || descriptors.frame_intervals_ns || descriptors.fps || {};
    var signature='harmony-jank-100ms-big-300ms-v1|'+frame.source+'|'+(intervalMetric.scope||'unknown');
    // Earlier SmartPerf reports can have the original intervals without saved counts.
    [frame.jankCount,frame.bigJankCount].forEach(function(value,i){
      var item=items.find(item=>item.key===counts[i] && item.field==='sum');
      if(!item){
        item={key:counts[i],field:'sum',signature:signature,label:(i?'BigJank':'Jank')+' · 合计',unit:'次'};
        items.push(item);
      }
      item.value=String(value);
      item.numericValue=value;
    });
    items.push({key:'stutter.'+frame.source,field:'weighted_mean',signature:signature,label:'Stutter',
      value:frame.stutterPct.toFixed(2),numericValue:frame.stutterPct,unit:'%'});
    return items;
  }
  function overviewItems(descriptors, points, changed, history, aggregates, platform, tails, fpsCv) {
    changed=changed||[];
    var jankKeys=platform==='harmonyos'?harmonyJankKeys(descriptors):[];
    function includeMissingJank(items) {
      jankKeys.forEach(function(key,i){
        if(!items.some(item=>item.key===key))items.push({key:key,label:(i?'BigJank':'Jank')+(history?' · 合计':''),
          value:'—',unit:'次',note:'无有效计数'});
      });
    }
    if(history){
      return window.PerfCharts.orderedReportItems(reportSummaryItems(descriptors,points,changed,aggregates)
        .concat(frameTailCards(tails || window.PerfCharts.frameTails(points))),fpsCv);
    }
    var result=[];
    function add(key,label,note,sessionFpsMean) {
      var m=descriptors[key];if(!m || changed.indexOf(key)>=0 || !m.unit || m.unit==='unknown')return;
      var view=metricView(key,m),mode=view && (view.summary.includes('sum')?'sum':view.summary.includes('weighted_mean')?'weighted_mean':null);
      var v=m.value, eventCount=null;
      if(sessionFpsMean){
        var fpsAggregate=aggregates&&aggregates[key];
        v=fpsAggregate && fpsAggregate.weight>0 && !fpsAggregate.missing_weights
          ? fpsAggregate.weighted_sum/fpsAggregate.weight : null;
      }else if(mode==='sum' || (mode==='weighted_mean' && m.unit==='ratio')){
        var a=aggregates&&aggregates[key];
        v=a&&a.count>0 ? mode==='sum'?a.sum:!a.missing_weights&&a.weight>0?a.weighted_sum/a.weight:null : null;
        note=aggregates?(mode==='sum'?'本次累计':'本次累计占比'):'会话累计不可用';
        eventCount=a&&a.count>0 ? mode==='sum'?a.sum:a.positive_count : null;
      }
      // Rate descriptors are computed from counter differences, never show bytes as KB/s.
      if(m.statistic==='counter_rate'){
        var observed=observedPoints(points,key);v=observed.length?observed[observed.length-1].values[key]:null;
      }
      var pssLabel=key==='mem_pss_kb' && gamePssLabel(m,'',true);
      result.push({key:key,label:pssLabel||(label?attributedLabel(label,m):metricName(key,m,descriptors)),value:fmt(finite(v)?v/factor(m,key):null,m.unit),
        unit:displayUnit(m,key),note:note||'当前观测',eventCount:eventCount});
    }
    ['fps.coreprofile_system_graphics','jank.coreprofile_system_graphics','jank.coreprofile_system_graphics_big','stutter.coreprofile_system_graphics'].forEach(function(k){add(k);});
    if(!descriptors['fps.coreprofile_system_graphics']){
      objectKeys(descriptors).slice(0,1).forEach(function(k){add(k);});
      if(!objectKeys(descriptors).length){
        add('fps');
        if(gameLayerFps(descriptors.fps))add('fps','平均帧率（游戏图层）','本次会话 · 时长加权',true);
      }
    }
    smartPerfJankKeys.concat(gameJankKeys).forEach(function(k){add(k);});
    includeMissingJank(result);
    add(descriptors['cpu.process_percent_of_core']?'cpu.process_percent_of_core':'cpu_process_pct','进程 CPU');
    add(descriptors['memory.phys_footprint_bytes']?'memory.phys_footprint_bytes':descriptors.mem_pss_kb?'mem_pss_kb':'memory.resident_bytes');
    add('network.process_rx_bytes',descriptors['network.process_rx_bytes']?.statistic==='counter_rate'?'网络下行':'网络接收');
    add('gpu_load','GPU');
    add(descriptors.therm_battery_c?'therm_battery_c':'temperature.battery_c','温度');
    if(descriptors.net_down_delta?.statistic==='native_rate')add('net_down_delta','网络下行');
    if(!result.length)return summaryItems(descriptors,points,changed).filter(function(item){
      return item.key!=='net_up_delta' && item.key!=='network.process_tx_bytes';
    });
    return result;
  }
  function dispose(root) {
    window.PerfCharts.clearChartRange();
    var old=owners.get(root);
    if(old && old.closeHelp)old.closeHelp();
    if(old) { old.disposed=true;if(old.visibility)old.visibility.disconnect();if(old.cancelDrag)old.cancelDrag();
      window.PerfCharts.forgetAxisScales(old.cards.map(c => c.chart));
      old.cards.forEach(function(c){if(c.chart)c.chart.dispose();}); }
    owners.delete(root);
  }
  // Annotation sidecars use elapsed milliseconds, with the same source origin as plots.
  function labelRows(points, origin, unit) {
    var scale={ns:1e6,us:1e3,ms:1,s:.001}[unit];
    if(!scale || !finite(origin))return [];
    return points.filter(function(p){return finite(p.time)&&p.time>=origin;})
      .map(function(p){return {t_ms:(p.time-origin)/scale};}).sort(function(a,b){return a.t_ms-b.t_ms;});
  }
  function drawLabels(state) {
    if(state.networkTrack && !state.disposed)window.PerfNetworkStatus.timeline(state.networkTrack,state.networkObservations||[],state.points||[],state.origin,state.unit,state.start,state.end);
    if(!state.labels || state.disposed)return;
    var rows=labelRows(state.points||[],state.origin,state.unit),bounds;
    if(rows.length){var first=rows[0].t_ms,last=rows[rows.length-1].t_ms;
      bounds=[first+(last-first)*state.start/100,first+(last-first)*state.end/100];}
    window.PerfCharts.renderLabelTimeline(state.labelId,rows,state.annotations||[],{
      timeBounds:bounds,alignChartId:state.cards.length?state.cards[0].plot.id:null,
      onPin:state.labelHistory?null:function(){
        if(rows.length)saveLabel(state,{action:'pin',at_ms:Math.floor(rows[rows.length-1].t_ms)});
      },
      onRename:function(item,text){saveLabel(state,{action:'rename',id:item.id,text:text});}
    });
  }
  function saveLabel(state,params) {
    if(state.labelBusy||state.disposed)return;
    state.labelBusy=true;state.labelNote.textContent='';
    var qs=new URLSearchParams(Object.assign({name:state.labelSession},params));
    fetch('/api/annotations?'+qs.toString(),{method:'POST'}).then(function(r){return r.json();}).then(function(res){
      if(state.disposed)return;
      if(!res.ok)throw new Error(res.error||'保存失败');
      state.annotations=res.annotations;state.labelNote.textContent='';drawLabels(state);
    }).catch(function(e){if(!state.disposed)state.labelNote.textContent='Label 保存失败：'+e.message;})
      .finally(function(){state.labelBusy=false;});
  }
  function makeLabels(state,root,session,history) {
    var panel=node('div','annotation-panel',null,root);panel.setAttribute('aria-label','彩色场景分段');
    state.labels=node('div','label-timeline',null,panel);state.labelId=state.group+'-labels';state.labels.id=state.labelId;
    state.labelNote=node('div','annotation-hint',null,panel);
    if(history)state.labels.classList.add('label-pending');
    state.labelHistory=history;state.labelSession=session;state.annotations=[];state.labelBusy=true;
    fetch('/api/annotations?name='+encodeURIComponent(session)).then(function(r){if(!r.ok)throw new Error('读取失败');return r.json();})
      .then(function(items){if(state.disposed)return;state.annotations=Array.isArray(items)?items:[];state.labelBusy=false;drawLabels(state);
        if(history)window.PerfCharts.revealHistoryLabels(state.labels,function(){return !state.disposed;});
      })
      .catch(function(){if(!state.disposed){state.labels.classList.remove('label-pending');state.labelNote.textContent='Label 读取失败，请刷新后重试';}});
  }
  // The interactive history page shares Android's DOM overlay. Moving a
  // readout must not update every series on every previously visited chart.
  function positionHistoryLines(state) {
    var sec=state.pinTime==null?null:(state.pinTime-state.origin)/state.scale;
    state.cards.forEach(function(c){
      if(!c.chart)return;
      var line=c.plot.querySelector('.pin-line');
      if(sec===null){if(line)line.remove();return;}
      if(!line)line=node('div','pin-line',null,c.plot);
      var chart=c.chart, grid=chart.getModel().getComponent('grid')?.coordinateSystem?.getRect();
      if(!grid || !chart.__rangeSource)return;
      line.style.top=grid.y+'px';
      line.style.bottom=(chart.getHeight()-grid.y-grid.height)+'px';
      window.PerfCharts.placeHistoryLine(chart,line,chart.__rangeSource.pixel(sec));
    });
  }
  function setPin(state, time, clicked) {
    if (!state.snapshot) return;
    var previous=state.pinTime;
    if(!state.points.length || time<state.points[0].time || time>state.points[state.points.length-1].time)time=null;
    var point=null, distance=Infinity;
    if(time!==null)state.points.forEach(function(p){var d=Math.abs(p.time-time);if(d<distance){point=p;distance=d;}});
    if(clicked && point && window.PerfCharts.pinClickTarget(previous,point.time)===null)point=null;
    state.pinTime=point ? point.time : null;
    var sec=point?(point.time-state.origin)/state.scale:null;
    function groupTitle(c,t){return c.title+(finite(t)&&Math.abs(t-sec)>1e-7?'（'+fmt(t)+' '+state.timeLabel+'）':'');}
    var groups=[];
    if(point)state.cards.forEach(function(c){
      if(c.card.hidden)return;
      if(c.frameKeys){
        var frame=window.PerfCharts.nearestFramePoint(c.frameRows,sec);
        if(!frame){groups.push({name:c.title,text:'—'});return;}
        groups.push(window.PerfCharts.framePinGroup(groupTitle(c,frame.time),frame));
        return;
      }
      if(!c.drawable.length)return;
      var stamp=c.tooltipTime(sec);
      var items=c.drawable.map(function(item){
        var m=state.descriptors[item.key],row=window.PerfCharts.tooltipPoint(c.plotRows(item.key),stamp);
        var v=row && row[0]===stamp?row[1]:null;
        return window.PerfCharts.pinItem(metricName(item.key,m,state.descriptors),displayChartValue(v,m,item.key),
          item.color,row?.held?window.PerfCharts.heldLabel:'');
      });
      groups.push({name:groupTitle(c,stamp),items:items,text:items.map(item=>item.text).join(' · ')});
    });
    var snapshot=point?{t:fmt((point.time-state.origin)/state.scale)+' '+state.timeLabel,groups:groups}:null;
    if(state.labelHistory && window.PerfCharts.presentHistoryPin){
      state.snapshot.hidden=true;
      if(previous!==state.pinTime)window.PerfCharts.presentHistoryPin(snapshot,()=>setPin(state,null));
      positionHistoryLines(state);
      return;
    }else{
      state.snapshot.classList.toggle('show',!!point);
      state.snapshot.hidden=!point;
      state.snapshot.innerHTML=window.PerfCharts.pinSnapshotHtml(snapshot);
    }
    state.cards.forEach(function(c){
      if(!c.chart)return;
      if(c.frameKeys){window.PerfCharts.setFramePin(c.chart,point?(point.time-state.origin)/state.scale:null);return;}
      // An offscreen chart may still show the previous update's series. Adding
      // a markLine for a newly arrived metric would create an untyped series.
      if(c.plottedItems)c.chart.setOption({series:c.plottedItems.map(function(item){return {id:item.key,markLine:{silent:true,symbol:'none',animation:false,label:{show:false},lineStyle:{color:'#4fc3f7',width:2,type:'solid'},data:point?[{xAxis:(point.time-state.origin)/state.scale}]:[]}};})});
    });
  }
  function sliderUI(state) {
    window.PerfCharts.paintTimeRange(state.start,state.end,{selection:state.selection,left:state.leftHandle,right:state.rightHandle});
    state.slider.setAttribute('aria-valuetext',fmt(state.start)+'% 至 '+fmt(state.end)+'%');
  }
  function zoom(state,start,end) {
    state.start=Math.max(0,Math.min(95,start));state.end=Math.max(state.start+5,Math.min(100,end));sliderUI(state);
    state.cards.forEach(function(c){if(c.chart)c.chart.dispatchAction({type:'dataZoom',start:state.start,end:state.end,escapeConnect:true},{silent:true});});
    if(state.pinTime!=null && state.labelHistory && window.PerfCharts.presentHistoryPin)positionHistoryLines(state);
    drawLabels(state);
  }
  function makeSlider(state, root) {
    var bar=node('div','global-slider-wrap slider-show platform-time-slider',null,root);
    node('div','drag-hint','拖两端缩放 · 拖中间平移 · 悬停联动 · 点击图表锁定观测',bar);
    var parts=window.PerfCharts.createSliderElements();state.slider=parts.root;bar.appendChild(state.slider);
    window.PerfCharts.bindTimeKeys(state.slider,state,function(start,end){zoom(state,start,end);});
    state.wave=parts.wave;state.selection=parts.selection;state.leftHandle=parts.left;state.rightHandle=parts.right;
    state.slider.onpointerdown=function(e){
      if(e.isPrimary===false || e.button!==0)return;e.preventDefault();
      var rect=state.slider.getBoundingClientRect();if(!rect.width)return;
      if(state.cancelDrag)state.cancelDrag();
      var pct=Math.max(0,Math.min(100,(e.clientX-rect.left)/rect.width*100)),mode='move';
      if(Math.abs(pct-state.start)<=2.5)mode='resizeL';else if(Math.abs(pct-state.end)<=2.5)mode='resizeR';
      else if(pct<state.start||pct>state.end){var centered=window.PerfCharts.centerTimeRange(state.start,state.end,pct);zoom(state,centered.start,centered.end);}
      var start=state.start,end=state.end,frame=null,latestX=null;
      function applyPosition(){
        frame=null;
        if(latestX===null)return;
        var r=state.slider.getBoundingClientRect(),x=latestX;latestX=null;
        if(!r.width)return;
        var delta=Math.max(0,Math.min(100,(x-r.left)/r.width*100))-pct;
        var range=window.PerfCharts.moveTimeRange(start,end,mode,delta);
        if(range.start!==state.start||range.end!==state.end)zoom(state,range.start,range.end);
      }
      function move(ev){
        if(ev.pointerId!==e.pointerId)return;
        latestX=ev.clientX;
        if(frame===null)frame=requestAnimationFrame(applyPosition);
      }
      function detach(){
        if(frame!==null)cancelAnimationFrame(frame);
        frame=null;state.cancelDrag=null;
        document.removeEventListener('pointermove',move);
        document.removeEventListener('pointerup',finish);
        document.removeEventListener('pointercancel',finish);
      }
      function finish(ev){
        if(ev.pointerId!==e.pointerId)return;
        if(ev.type==='pointerup')latestX=ev.clientX;
        detach();applyPosition();
      }
      state.cancelDrag=detach;
      document.addEventListener('pointermove',move);
      document.addEventListener('pointerup',finish);
      document.addEventListener('pointercancel',finish);
    };
    sliderUI(state);
  }
  function drawWave(state) {
    if(!state.wave || !state.points.length)return;
    var key=keys.concat(objectKeys(state.descriptors)).find(function(k){return state.points.some(function(p){return finite(p.values[k]);});});
    if(!key)return;
    var start=(state.points[0].time-state.origin)/state.scale;
    var end=(state.points[state.points.length-1].time-state.origin)/state.scale;
    window.PerfCharts.paintTimeWave(state.wave,data(state.points,key,state.origin,state.unit),start,end);
  }
  function iosChartDescriptors(descriptors) {
    var desc=Object.assign({},descriptors);
    Object.keys(desc).forEach(function(k){
      if(desc[k].view&&metricView(k,desc[k]))return;
      // Legacy CoreAnimation FPS is not a validated high-refresh display counter.
      // Keep raw observations and other graphics metrics, but omit this curve.
      if(desc[k].scope==='display' && String(desc[k].source||'').includes('CoreAnimationFramesPerSecond'))delete desc[k];
      if((k.startsWith('io.process_disk_')&&!diskRate(k)) || (k.startsWith('memory.') && !['memory.resident_bytes','memory.phys_footprint_bytes'].includes(k)))delete desc[k];
    });
    return desc;
  }
  function iosChartData(descriptors,points,unit) {
    var desc=iosChartDescriptors(descriptors),scale={ns:1e9,us:1e6,ms:1000,s:1}[unit];
    var counters=['network.process_rx_bytes','network.process_tx_bytes'].filter(function(k){return desc[k];});
    if(!counters.length)return {desc:desc,points:points};
    counters.forEach(function(k){
      var m=desc[k];
      if(m.unit==='bytes'&&m.statistic==='cumulative_counter'&&scale)
        desc[k]=Object.assign({},m,{unit:'KB/s',statistic:'counter_rate'});
      else delete desc[k];
    });
    // The device may report less frequently than requested. A valid rate is
    // the average over the measured interval, not over a nominal one second.
    var gaps={},prev={};
    counters.forEach(function(k){
      var times=observedPoints(points,k).map(function(p){return p.time;});
      var intervals=times.slice(1).map(function(t,i){return (t-times[i])/scale;}).filter(function(t){return t>0;}).sort(function(a,b){return a-b;});
      gaps[k]=intervals.length?intervals[Math.floor(intervals.length/2)]*3:0;
    });
    return {desc:desc,points:points.map(function(p){
      var values=null,rateBaseline;
      counters.forEach(function(k){
        if(!Object.prototype.hasOwnProperty.call(p.values,k))return;
        if(!values)values=Object.assign({},p.values);
        var n=p.values[k],last=prev[k],dt=last?(p.time-last.time)/scale:0;
        values[k]=desc[k]&&last&&dt>0&&dt<=gaps[k]&&finite(n)&&n>=last.n?(n-last.n)/1024/dt:null;
        if(values[k]===null && finite(n)){(rateBaseline ||= new Set()).add(k);}
        prev[k]=finite(n)&&n>=0?{time:p.time,n:n}:null;
      });
      return values?Object.assign({},p,{values:values,rateBaseline:rateBaseline}):p;
    })};
  }
  var coreFrameKeys=['fps.coreprofile_system_graphics','jank.coreprofile_system_graphics','jank.coreprofile_system_graphics_big'];
  function platformFrameKeys(platform,descriptors,aggregates) {
    if(platform==='harmonyos'){
      var counts=harmonyJankKeys(descriptors);
      if(!counts.length && aggregates?.harmonyStutter?.source==='smartperf')counts=smartPerfJankKeys;
      return descriptors.fps || counts.length ? ['fps'].concat(counts) : [];
    }
    if(platform!=='ios')return [];
    if(coreFrameKeys.some(key=>descriptors[key]))return coreFrameKeys;
    // Independent Activity objects do not share an event stream. Preserve their
    // original charts when an older capture has more than one possible FPS source.
    var fps=objectKeys(descriptors).concat(descriptors.fps?['fps']:[]);
    return fps.length===1?[fps[0]]:[];
  }
  // Comparison needs the same frame source and cards, without projecting network curves.
  function historyItems(platform, model, tails, frameKeys) {
    const {points, changed, aggregates, unit}=model;
    const desc=platform==='ios' && !frameKeys ? iosChartDescriptors(model.descriptors) : model.descriptors;
    const keys=frameKeys || platformFrameKeys(platform,desc,aggregates);
    const cv=window.PerfReportModel.platformFpsCv(points,keys[0],unit,changed);
    return overviewItems(desc,points,changed,true,aggregates,platform,tails,cv);
  }
  function frameGapText(code) {
    return ({
      game_frame_intervals_missing:'该窗未保存逐帧间隔', game_fps_zero_frames:'确认零帧，无可计算的间隔',
      game_fps_observation_missing:'缺少有效帧率观测', first_window:'正在建立首个帧窗口',
      no_game_surface:'本轮枚举未找到目标图层', layer_not_visible:'目标游戏图层明确不可见',
      raw_ring_changed:'帧记录有变化，无法确认零帧', raw_ring_invalid:'原始帧记录无效',
      raw_ring_unavailable:'未取得原始帧记录', previous_read_name_only:'上次直读缺少队列身份',
      surface_listing_empty:'图层枚举返回空内容', surface_listing_unparseable:'返回了游戏图层，格式无法解析',
      recheck_deadline_elapsed:'本轮复核超时', layer_visibility_unknown:'图层可见状态未知',
      recheck_continuity_unverified:'复核时帧记录未能连续对齐', gap_continuity_unverified:'缺口两端帧记录未能连续对齐',
      target_background:'已确认目标应用在后台', layer_changed:'图层身份发生变化',
      no_new_records:'未见新记录，证据不足以确认零帧', raw_ring_incomplete:'帧记录不完整，无法确认零帧',
      direct_read_queue_unverified:'直读取得帧计数，队列身份尚待复核', frame_queue_changed:'图层队列已变化',
      frame_queue_unverified:'缺少队列身份', frame_ring_unordered:'原始帧时间戳乱序',
      frame_ring_overlap_unverified:'前后帧记录无法连续对齐', frame_identity_expired:'上次确认的图层身份已过期',
      previous_frame_window_zero:'前一窗为零帧，跨窗间隔无法归属', previous_frame_window_not_continuous:'上一帧窗口不连续', render_link_interrupted:'设备链路报告中断',
      render_query_failed:'图层查询失败', surface_query_failed:'图层枚举失败', timing_query_failed:'呈现时间读取失败',
      frame_window_queue_expired:'帧窗口在接收队列中过期', frame_window_queue_overwritten:'帧窗口被接收队列覆盖'
    })[code] || code;
  }
  function platformFramePoints(points,keys,descriptors,changed,origin,scale) {
    var rows=new Map(),fpsKey=keys[0];
    // Some recordings deliver complementary metrics in separate events with
    // exactly the same source clock. Fuse only that instant, never nearby points.
    function merge(row,name,value){
      if(!finite(row[name])){if(!row.conflicts?.has(name))row[name]=value;return;}
      if(finite(value)&&row[name]!==value){
        (row.conflicts||(row.conflicts=new Set())).add(name);
        row[name]=null;
      }
    }
    points.forEach(function(point){
      var values=point.values,verified=point.harmonyJankWindow;
      if(verified===false || (!verified && !keys.some(key=>Object.hasOwn(values,key))))return;
      var row=rows.get(point.time);
      if(!row){row={time:(point.time-origin)/scale};rows.set(point.time,row);}
      if(values[fpsKey]===null && point.fps_reason){
        row.displayZero=gameLayerFps(descriptors[fpsKey]) && !point.round_gap &&
          (processResourceObserved(point) || point.fps_reason==='target_background') &&
          !['first_window','waiting_for_window','render_link_interrupted'].includes(point.fps_reason);
        row.frameNote=row.displayZero?'当前窗口无可显示帧':'缺数';
      }
      if(Object.hasOwn(values,fpsKey)){
        var fps=values[fpsKey],unit=descriptors[fpsKey]?.unit;
        merge(row,'fps',!changed.includes(fpsKey) && isFpsUnit(unit) && finite(fps) && fps>=0 ? fps : null);
        if(point.weights?.[fpsKey]>0)row.weight=point.weights[fpsKey];
      }
      [1,2].forEach(function(i){
        var key=keys[i];if(!key || (!verified && !Object.hasOwn(values,key)))return;
        var value=verified?verified[i-1]:values[key];
        merge(row,i===1?'jank':'big',!changed.includes(key) && (verified || descriptors[key]?.unit==='count') &&
          Number.isSafeInteger(value) && value>=0 ? value : null);
      });
    });
    return Array.from(rows.values(),function(row){
      if(!finite(row.fps))row.fps=row.displayZero?0:null;
      else delete row.displayZero;
      if(!finite(row.jank))row.jank=null;
      if(!finite(row.big) || !finite(row.jank) || row.big>row.jank)row.big=null;
      delete row.conflicts;
      return row;
    }).sort((a,b)=>a.time-b.time);
  }
  function render(root, descriptors, points, origin, unit, changed, history, session, platform, labels, networkObservations, aggregates, options) {
    var groups=metricGroups;
    if(platform==='harmonyos'){
      groups=metricGroups.filter(g=>g[0]!=='GPU 频率' && g[0]!=='GPU 负载')
        .concat([['整机 GPU',['gpu_load','gpu_cur_freq'],['#b39ddb','#80cbc4']]]);
    }
    var jankKeys=platform==='harmonyos'?harmonyJankKeys(descriptors):[];
    if(platform==='ios'){
      var view=iosChartData(descriptors,points,unit);descriptors=view.desc;points=view.points;
      groups=metricGroups.filter(function(g){return g[0]!=='进程驻留内存';}).map(function(g){
        if(g[0]==='内存')return ['进程内存',['memory.phys_footprint_bytes','memory.resident_bytes'],['#ffca28','#80deea']];
        if(g[1][0]==='network.process_rx_bytes')return ['进程网络速率',g[1],g[2]];
        return g;
      });
    }
    var frameKeys=platformFrameKeys(platform,descriptors,aggregates);
    var historyOverview=history && options?.historyOverview;
    var objects=objectKeys(descriptors);
    groups=objects.filter(function(k){return !metricView(k,descriptors[k]);}).map(function(k){return [metricName(k,descriptors[k],descriptors),[k],['#4fc3f7']];}).concat(viewGroups(descriptors,groups));
    var frameMetrics=new Set(frameKeys.concat(platform==='ios'?['stutter.coreprofile_system_graphics']:[]));
    groups=groups.map(function(g){
      var remaining=g[1].map((key,i)=>({key:key,color:g[2][i]})).filter(item=>!frameMetrics.has(item.key));
      return [g[0],remaining.map(item=>item.key),remaining.map(item=>item.color)];
    }).filter(g=>g[1].length);
    groups.sort(function(a,b){
      function rank(g){if(platform==='harmonyos' && g[0]==='帧时间')return 1;return g[1].some(function(k){return k.indexOf('fps')===0;})?0:g[1].some(function(k){return /^(jank|stutter)\./.test(k);})?1:2;}
      return rank(a)-rank(b);
    });
    var active=keys.filter(function(k){return descriptors[k];}).concat(objects,registeredKeys(descriptors)).filter(function(k,i,a){return a.indexOf(k)===i;});
    var signature=session+'|'+frameKeys.join(',')+'|'+active.map(function(k){return k+':'+descriptors[k].unit+':'+descriptors[k].scope+':'+!!descriptors[k].attribution_varied+':'+JSON.stringify(metricView(k,descriptors[k]));}).join('|'), state=owners.get(root);
    // A source may temporarily disappear or publish its first metric mid-run.
    // Keep only the user's preference for the same session, card and unit.
    function rememberScale(c) {
      if (!c.scaleKey || !c.chart) return;
      var axis = window.PerfCharts.getAxisScale(c.chart);
      if (axis && axis.mode !== 'auto') state.scaleModes.set(c.scaleKey, axis.mode);
      else state.scaleModes.delete(c.scaleKey);
    }
    if(!state || state.signature!==signature || state.platform!==platform){
      var sameSession = state && state.session === session && state.platform === platform;
      if (sameSession) state.cards.forEach(rememberScale);
      var scaleModes = sameSession ? state.scaleModes : new Map();
      dispose(root);root.textContent='';state={signature:signature,session:session,platform:platform,scaleModes:scaleModes,cards:[],group:'platform-'+(++nextId),start:0,end:100,pinTime:null};owners.set(root,state);
      var summaryClass=history && platform==='harmonyos'?'summary harmony-report-summary':
        jankKeys.length?'summary harmony-frame-summary':'summary';
      var summary=node('div',summaryClass,null,root);state.summary=summary;
      var timeline = history ? node('div','platform-history-timeline',null,root) : root;
      if(history){
        state.snapshot=node('div','pin-snapshot platform-pin-snapshot',null,timeline);state.snapshot.hidden=true;
        makeSlider(state,timeline);
      }
      if(labels&&session)makeLabels(state,timeline,session,history);
      if(history)state.networkTrack=node('div','network-change-track',null,root);
      var help=node('div','platform-chart-help',null,root);
      state.closeHelp=window.PerfMetricHelp.mount(help,platform,historyOverview?'history':history?'offline':'live',descriptors);
      var plotRoot=node('div','platform-chart-stack',null,root);
      state.unavailable=node('details','platform-unavailable',null,root);
      state.unavailableTitle=node('summary',null,null,state.unavailable);
      state.unavailableBody=node('div',null,null,state.unavailable);
      if(frameKeys.length){
        // Keep the FPS card ID so existing saved chart order survives the merge.
        var id='platform-'+(history?'history':'live')+'-'+frameKeys[0].replace(/[^a-z0-9_-]/gi,'_');
        var combined=window.PerfCharts.createMetricCard(plotRoot,{id:id,plotId:id+'-plot',
          cardClass:'chart-card platform-metric-card frame-chart-card',title:'帧率与卡顿'});
        combined.frameKeys=frameKeys;combined.title='帧率与卡顿';combined.items=[];
        state.cards.push(combined);
      }
      groups.forEach(function(group){
        var byUnit={};group[1].forEach(function(k,i){if(descriptors[k]){var u=group[0]==='整机 GPU'?'GPU':displayUnit(descriptors[k],k)||'unknown';(byUnit[u]||(byUnit[u]=[])).push({key:k,color:group[2][i]});}});
        Object.keys(byUnit).forEach(function(u){
          var id='platform-'+(history?'history':'live')+'-'+byUnit[u][0].key.replace(/[^a-z0-9_-]/gi,'_');
          var parts=window.PerfCharts.createMetricCard(plotRoot,{
            id:id,plotId:id+'-plot',cardClass:'chart-card platform-metric-card',
            networkTotals:group[0]==='进程网络速率'||group[0]==='网络流量',
            title:group[0]+(Object.keys(byUnit).length>1?' · '+u:'')
          });
          var card=parts.card,heading=parts.heading,value=parts.value,plot=parts.plot;
          var diskNote=byUnit[u].every(function(item){return diskRate(item.key);})?node('p','platform-chart-note',null,card):null;
          state.cards.push({items:byUnit[u],unit:u,title:group[0],scaleKey:JSON.stringify([group[0],u]),heading:heading,card:card,value:value,plot:plot,chart:null,diskNote:diskNote,totals:parts.totals});
        });
      });
      if (!history || state.labelHistory) {
        state.visibility=window.PerfChartViewport({
          margin:'200px',
          afterDraw:function(card){
            if(history && (state.start!==0 || state.end!==100))
              card.chart.dispatchAction({type:'dataZoom',start:state.start,end:state.end,escapeConnect:true},{silent:true});
          },
          afterBatch:function(){
            if(history)drawLabels(state);
            if(state.pinTime!=null)setPin(state,state.pinTime);
          }
        });
        if(state.visibility)state.cards.forEach(function(c){
          if(history)c.inView=false;
          state.visibility.observe(c.card,c);
        });
      }
      var newFrameTime = history && platform === 'harmonyos' && combined && state.cards.find(function(c){
        return c.title === '帧时间';
      });
      window.PerfCharts.initSortable(plotRoot,'platform-main',newFrameTime && {
        predecessor: combined.card, card: newFrameTime.card
      });
    }
    state.points=points;state.descriptors=descriptors;state.origin=origin;state.unit=unit;state.changed=changed;
    state.scale={ns:1e9,us:1e6,ms:1e3,s:1}[unit]||1;state.timeLabel=({ns:1,us:1,ms:1,s:1}[unit]?'秒':unit||'源时间差');
    var displayPoints=platformDisplayPoints(points,state.scale,changed,descriptors,platform);
    var observedCounts=Object.create(null);
    points.forEach(function(p){Object.keys(p.values).forEach(function(k){
      if(finite(p.values[k]))observedCounts[k]=(observedCounts[k]||0)+1;
    });});
    var unavailable=[];
    active.forEach(function(k){
      if(diskRate(k)||frameKeys.includes(k)||k==='stutter.coreprofile_system_graphics')return;
      var m=descriptors[k];
      var has=observedCounts[k];
      if(!has || !m.unit || m.unit==='unknown' || changed.indexOf(k)>=0)
        unavailable.push(metricName(k,m)+'：'+(!has?'当前窗口无有效观测':changed.indexOf(k)>=0?'会话内口径发生变化':'单位未确认')+
          (m.availability?'；可用性 '+m.availability:'')+(typeof m.reason==='string'?'；'+m.reason.slice(0,512):''));
    });
    var tails=history?window.PerfCharts.frameTails(points):aggregates&&aggregates.frame_tails||window.PerfCharts.frameTails([]);
    var items=historyOverview
      ? historyItems(platform,{descriptors,points,changed,aggregates,unit},tails,frameKeys)
      : overviewItems(descriptors,points,changed,history,aggregates,platform,tails);
    if(!history){
      var tailIndex=jankKeys.length?items.findLastIndex(item=>jankKeys.includes(item.key))+1:Math.min(items.length,1);
      items.splice(tailIndex,0,...frameTailCards(tails));
    }
    window.PerfCharts.renderSummaryCards(state.summary,items,session);
    state.summary.hidden=!items.length;
    state.summary.title=[history?'整份报告汇总；缩放只改变曲线范围':'当前观测与本次会话累计；新卡顿短暂高亮，缺测不补零',window.PerfCharts.frameTailHint(tails)].filter(Boolean).join(' · ');
    var missingCount=unavailable.length, timingCount=0;
    if(platform==='harmonyos')points.forEach(function(p){
      var gap=p.round_gap;
      if(!gap)return;
      timingCount++;
      if(timingCount>16)return;
      var stage=gap.device_ms>3000?'设备采样时刻有间隔':'主机接收延迟';
      unavailable.push(fmt((p.time-origin)/state.scale)+' 秒 '+stage+'（设备 '+fmt(gap.device_ms/1000)+' 秒，主机到达 '+fmt(gap.arrival_ms/1000)+' 秒）');
    });
    state.unavailable.hidden=!unavailable.length;
    state.unavailableTitle.textContent=[missingCount?missingCount+' 项指标暂无曲线':'',timingCount?timingCount+' 处采集时序异常':''].filter(Boolean).join(' · ')+' · 查看原因';
    state.unavailableBody.textContent=unavailable.join('；');
    state.cards.forEach(function(c){
      var drawable=c.items.filter(function(item){var m=descriptors[item.key];return m.unit&&m.unit!=='unknown'&&changed.indexOf(item.key)<0&&observedCounts[item.key];});
      c.drawable=drawable;
      var rowCache=new Map();
      c.plotRows=function(key){
        if(!rowCache.has(key)){
          var rows=data(displayPoints,key,origin,unit),divisor=factor(descriptors[key],key);
          if(divisor!==1)rows.forEach(row=>{if(finite(row[1]))row[1]/=divisor;});
          rowCache.set(key,rows);
        }
        return rowCache.get(key);
      };
      c.tooltipTime=function(sec){
        if(c.frameKeys)return window.PerfCharts.nearestFramePoint(c.frameRows,sec)?.time ?? sec;
        var hit=null;
        for(var item of drawable){
          var candidate=window.PerfCharts.tooltipPoint(c.plotRows(item.key),sec);
          if(candidate && (!hit || Math.abs(candidate[0]-sec)<Math.abs(hit[0]-sec) ||
              (Math.abs(candidate[0]-sec)===Math.abs(hit[0]-sec) && candidate[0]<hit[0])))hit=candidate;
        }
        return hit?hit[0]:sec;
      };
      if(c.frameKeys)c.frameRows=platformFramePoints(points,c.frameKeys,descriptors,changed,origin,state.scale);
      var hasData=c.frameKeys?c.frameRows.length>0:drawable.length>0;
      c.card.hidden=!hasData&&!c.diskNote;
      if(c.totals){
        var nativeRate=platform==='harmonyos',traffic=aggregates&&aggregates.network_totals;
        var trafficKeys=nativeRate?['net_up_delta','net_down_delta']:['network.process_tx_bytes','network.process_rx_bytes'];
        var totals={},colors={};
        trafficKeys.forEach(function(key,i){
          var direction=i?'down':'up', item=c.items.find(function(it){return it.key===key;});
          if(!item)return;
          colors[direction]=item.color;
          var metric=descriptors[key];
          if(metric && changed.indexOf(key)<0 && metric.statistic===(nativeRate?'native_rate':'counter_rate')){
            totals[direction]=traffic?.[direction];
          }
        });
        var trafficHint=nativeRate?'按相邻有效观测的源时间差和本窗整机速率估算，间隔超过 3 秒跳过。':
          '累计同一进程实例相邻有效收发计数的增量。缺测和计数重置后重新建立基线。';
        trafficHint+=' 范围为本次采集，缩放只改变曲线；1 MB = 1,000,000 字节。';
        window.PerfCharts.updateNetworkTotals(c.totals,totals,nativeRate,trafficHint,colors);
        if(!hasData)c.value.textContent='';
        c.plot.hidden=!hasData;
        if(finite(totals.up)||finite(totals.down))c.card.hidden=false;
      }
      if(c.diskNote){
        var missing=c.items.filter(function(item){return !drawable.includes(item);});
        var reasons=missing.map(function(item){return diskMissingReason(descriptors[item.key],changed.includes(item.key));});
        c.diskNote.hidden=!missing.length;
        c.diskNote.textContent=missing.length===2&&reasons[0]===reasons[1]?'读写均无数据 · '+reasons[0]:missing.map(function(item,i){
          return metricName(item.key,descriptors[item.key],descriptors)+'无数据 · '+reasons[i];
        }).join('；');
        c.plot.hidden=!drawable.length;
        c.value.hidden=!drawable.length;
      }
      c.pendingDraw=null;
      if(c.title==='FPS')c.heading.textContent=metricName('fps',descriptors.fps);
      if(!hasData){
        if(c.chart){
          rememberScale(c);
          window.PerfCharts.forgetAxisScales([c.chart]);
          c.chart.dispose();c.chart=null;
        }
        return;
      }
      function drawCard(){
        if(!c.chart){
          c.chart=window.PerfCharts.makeChart(c.plot.id,state.group);
          if(history){
            window.PerfCharts.linkPlatformPointer(state,c.chart);
            c.chart.getZr().on('click',function(e){
              var x=c.plot.__historyGridMotion && finite(e.event?.clientX)
                ? window.PerfCharts.plotLocalX(c.plot,e.event.clientX) : e.offsetX;
              var pos=[x,e.offsetY];
              if(!c.chart.containPixel({gridIndex:0},pos))return;
              var value=c.chart.convertFromPixel({xAxisIndex:0},x);
              value=c.tooltipTime(value);
              setPin(state,state.origin+value*state.scale,true);});
            c.chart.getZr().on('dblclick',function(){setPin(state,null);});
          }
          c.chart.on('datazoom',function(e){
            var range=e.batch?e.batch[0]:e;
            if(!state.slider||!finite(range.start)||!finite(range.end))return;
            if(range.start===state.start&&range.end===state.end)return;
            zoom(state,range.start,range.end);
          });
        }
        var scale=state.scale;
        var axis={type:'value',splitLine:{show:false},name:state.timeLabel,nameTextStyle:{fontSize:10},axisLabel:{fontSize:10,formatter:fmt},min:points.length?(points[0].time-origin)/scale:0,max:points.length>1?(points[points.length-1].time-origin)/scale:(points.length?(points[0].time-origin)/scale:0)+1};
        if(c.frameKeys){
          var fpsKey=c.frameKeys[0],fpsMetric=descriptors[fpsKey],totals=[null,null];
          c.frameRows.forEach(function(row){[row.jank,row.big].forEach(function(n,i){if(finite(n))totals[i]=(totals[i]||0)+n;});});
          var weighted=gameLayerFps(fpsMetric)||metricView(fpsKey,fpsMetric)?.summary.includes('weighted_mean');
          var details=[fpsMetric?window.PerfCharts.rangeStatsLine(metricName(fpsKey,fpsMetric,descriptors),
            c.frameRows.map(row=>row.displayZero?null:row.fps),'FPS',weighted?'weighted_mean':'mean',weighted?c.frameRows.map(row=>row.weight):null):null,
            'Jank '+(totals[0]===null?'—':totals[0]+' 次')+'，其中 BigJank '+(totals[1]===null?'—':totals[1]+' 次')];
          c.value.textContent=details.filter(Boolean).join('  /  ');
          c.value.title='按当前曲线的有效窗口统计，BigJank 已计入 Jank。';
          window.PerfCharts.renderFrameChart(c.chart,{points:c.frameRows,xAxis:axis,zoom:history,live:!history,origin:state.origin/scale,fpsWeighted:weighted,
            fpsName:fpsMetric?metricName(fpsKey,fpsMetric,descriptors):'FPS'}, {replaceMerge:['series']});
          if(!c.chart.getWidth || c.chart.getWidth()!==c.plot.clientWidth || c.chart.getHeight()!==c.plot.clientHeight)window.PerfCharts.resizeChart(c.chart);
          return;
        }
        var statsItems=drawable.slice(0,1);
        c.value.textContent=statsItems.map(function(item){var m=descriptors[item.key];
          var view=metricView(item.key,m);
          if(view&&view.summary.some(function(s){return s==='sum'||s==='weighted_mean';})){
            var selected={};selected[item.key]=m;
            return summaryItems(selected,points,changed).map(function(s){return s.label+' '+s.value+' '+s.unit;}).join(' · ');
          }
          var divisor=factor(m,item.key);
          var values=points.map(function(p){var v=p.values[item.key];return finite(v)?v/divisor:null;});
          var statsText=window.PerfCharts.metricStatsText(values,' '+displayUnit(m,item.key),1,diskRate(item.key)?formatDiskRate:null);

          if(systemMemory(m)){var st=window.PerfCharts.valueStats(values);statsText='平均 '+memoryText(st.mean)+' · 最低 '+memoryText(st.min)+' · 最高 '+memoryText(st.max);}
          if(m.unit==='fps')statsText=statsText.split(' · P95')[0];
          return metricName(item.key,m,descriptors)+' '+statsText;}).join('  /  ');
        c.value.title='统计栏为首个有效指标，按指标声明汇总；其他序列见图例、悬停和原始观测统计。';
        c.chart.__rangeSource = {
          origin:state.origin/state.scale,
          pixel:function(sec) {return c.chart.convertToPixel({xAxisIndex:0},sec);},
          seconds:function(x) {return c.chart.convertFromPixel({xAxisIndex:0},x);},
          lines:function(a,b) {
            var selected=state.points.filter(function(p){var t=(p.time-state.origin)/state.scale;return t>=a && t<=b;});
            var lines=c.drawable.flatMap(function(item){return rangeStats(item.key,state.descriptors[item.key],state.descriptors,selected);});
            if(c.totals)lines.push(window.PerfCharts.networkSelectionLine(state.points,state.origin,state.scale,a,b,platform==='harmonyos'));
            return lines;
          }
        };
        var frameTimeMs = c.unit === 'ms' && (c.title === '帧时间' ||
          drawable.every(item => item.key.startsWith('frame_time.')));
        var gapNotes;
        if(frameTimeMs && platform==='harmonyos'){
          gapNotes=new Map();
          points.forEach(function(p){
            if(p.interval_reason)gapNotes.set((p.time-origin)/state.scale,frameGapText(p.interval_reason));
          });
        }
        var integerAxis = drawable.every(function(item){
          var m=descriptors[item.key];
          return factor(m,item.key)===1 && (m.unit==='count' || (m.unit==='bytes' && m.statistic==='cumulative_counter'));
        });
        var tickFormat = c.title==='系统内存' ? memoryText :
          integerAxis ? value => Number.isInteger(value) ? fmt(value) : '' : undefined;
        window.PerfCharts.renderMetric(c.chart, {
          zoom: history, live: !history, session:session,
          frameTimeMs: frameTimeMs, scaleEligible: frameTimeMs, axisMode: frameTimeMs ? state.scaleModes.get(c.scaleKey) : undefined,
          xAxis: axis,
          yAxis: {type:'value',name:c.title==='系统内存'?'':c.unit,nameLocation:'middle',nameGap:36,min:0,
            minInterval:integerAxis?1:undefined,axisLabel:{fontSize:10,formatter:tickFormat}},
          series: drawable.map(function(item){var m=descriptors[item.key];var line={
            id:item.key,name:metricName(item.key,m,descriptors),
            missingLabel:diskRate(item.key)?'—':undefined, gapNotes:gapNotes,
            valueFormatter:isFpsUnit(m.unit)?formatFps:diskRate(item.key)?function(v){return formatDiskRate(v)+' '+c.unit;}:systemMemory(m)?memoryText:integerAxis?v=>fmt(v)+' '+c.unit:undefined,
            showSymbol:observedCounts[item.key]===1,symbolSize:6,
            color:item.color,
            data:c.plotRows(item.key)
          };
            if(c.title==='整机 GPU'){
              line.gpuAxis=item.key==='gpu_load'?'load':'frequency';
              line.valueFormatter=v=>displayChartValue(v,m,item.key);
            }
            if(displayUnit(m,item.key)==='KB/s')line.rateDirection=networkDirection(item.key,m);
            return line;
          })
        }, {replaceMerge:['series']});
        c.plottedItems=drawable;
        if(!c.chart.getWidth || c.chart.getWidth()!==c.plot.clientWidth || c.chart.getHeight()!==c.plot.clientHeight)window.PerfCharts.resizeChart(c.chart);
      }
      if(c.inView===false)c.pendingDraw=drawCard;
      else drawCard();
    });
    state.networkObservations=networkObservations||[];
    if(history){zoom(state,state.start,state.end);drawWave(state);}else drawLabels(state);
    if(state.pinTime!=null)setPin(state,state.pinTime);
  }
  if(window.addEventListener)window.addEventListener('resize',function(){owners.forEach(function(state){drawWave(state);setPin(state,state.pinTime);drawLabels(state);});});
  if(window.addEventListener)window.addEventListener('keydown',function(e){if(e.key==='Escape')owners.forEach(function(s){if(s.pinTime!==null)setPin(s,null);});});
  window.PerfPlatformCards={displayPoints:platformDisplayPoints,displayText:displayText,displayUnit:displayUnit,factor:factor,metricView:metricView,viewGroups:viewGroups,labelRows:labelRows,iosChartData:iosChartData,keys:keys,requestKeys:requestKeys,render:render,dispose:dispose,data:data,summaryItems:summaryItems,reportSummaryItems:reportSummaryItems,overviewItems:overviewItems,historyItems:historyItems,metricName:metricName,harmonyReportStutter:harmonyReportStutter};
})();
