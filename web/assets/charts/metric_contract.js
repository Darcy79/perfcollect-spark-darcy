// Public display contract. No DOM, raw-row mutation or writes to the report.
// Keep Android block clocks and independent platform events distinct at ingestion.
(function () {
  'use strict';

  function diskRate(key) {
    return key==='io.process_disk_read_bytes_per_second'||key==='io.process_disk_write_bytes_per_second';
  }
  function metricSignature(m,key) {
    var w=m.window;
    if(w&&typeof w==='object'&&!Array.isArray(w)){
      // Disk rates carry the measured duration and clock evidence of each window.
      var measuredDuration=diskRate(key)&&m.unit==='bytes/s';
      var normalized={};Object.keys(w).sort().forEach(function(k){
        if(k!=='reason'&&!(measuredDuration&&['value','clock_domain','clock_validation','counter_source'].includes(k)))normalized[k]=w[k];
      });w=normalized;
    }
    return JSON.stringify([m.unit,m.scope,m.source,m.source_version,w,m.semantic_status,m.statistic,m.scale]);
  }

  function metricIsFresh(row, key) {
    var meta = row && row.metric_meta && row.metric_meta[key];
    return !(meta && meta.is_reused === true);
  }

  var gameJankKeys=['jank.game_frame_intervals','jank.game_frame_intervals_big'];
  var smartPerfJankKeys=['jank.sp_frame_intervals','jank.sp_frame_intervals_big'];
  function smartPerfMemory(m) { return m.unit==='kB' && String(m.source||'').indexOf('SP_daemon.')===0; }
  // Resolve the display unit and divisor together. Preserve unrecognised units.
  function conversion(m,key) {
    if(m.unit==='count' && (gameJankKeys.includes(key)||smartPerfJankKeys.includes(key)||
       key==='jank.coreprofile_system_graphics'||key==='jank.coreprofile_system_graphics_big'))return ['次',1];
    if(key==='process.thread_count'&&m.unit==='count')return ['个',1];
    if(diskRate(key)&&m.unit==='bytes/s')return ['MB/s',1000000];
    if(m.unit==='Hz'&&(key==='gpu_cur_freq'||m.source==='SP_daemon.gpuFrequency'))return ['MHz',1000000];
    if(m.unit==='bytes/s'&&m.statistic==='native_rate')return ['KB/s',1024];
    if(smartPerfMemory(m))return ['MB',1024];
    if(m.unit==='ratio')return ['%',.01];
    if(m.unit==='c'||m.unit==='C')return ['°C',1];
    if(m.unit==='KiB')return ['MiB',1024];
    if(m.unit==='bytes'&&m.statistic!=='cumulative_counter')return ['MiB',1048576];
    return [m.unit,1];
  }
  function displayUnit(m,key) { return conversion(m,key)[0]; }
  function factor(m,key) { return conversion(m,key)[1]; }

  // Only rate series share direction labels. Retain original counter and delta names.
  function networkDirection(key, metric) {
    if (key === 'rx_kbps') return '下行';
    if (key === 'tx_kbps') return '上行';
    if (metric?.statistic === 'counter_rate') {
      if (key === 'network.process_rx_bytes') return '下行';
      if (key === 'network.process_tx_bytes') return '上行';
    }
    if (metric?.statistic === 'native_rate' && metric.unit === 'bytes/s') {
      if (key === 'net_down_delta') return '下行';
      if (key === 'net_up_delta') return '上行';
    }
    return '';
  }

  // Legacy flat keys are qualified by their block. Unknown metrics stay raw
  // unless their descriptor explicitly carries a supported conversion.
  var androidFields={
    cpu:[['进程','cpu_proc_pct','%'],['整机','cpu_total_pct','%']],
    mem:[['PSS','pss_kb','KB'],['RSS','vmrss_kb','KB']],
    net:['rx_kbps','tx_kbps'].map(key => [networkDirection(key),key,'KB/s']),
    gpu:[['GPU 负载','load_pct','%']],
    therm:[['温度','temp_c','°C']]
  };
  var androidMetrics=new Map(),androidGauges={};
  for(var [group,items] of Object.entries(androidFields)){
    androidGauges[group]=items.map(function([label,key,unit]){
      androidMetrics.set(key,{group,label,unit});
      return key;
    });
  }
  function describe(key,metric,platform,periodSeconds) {
    var field=platform==='android' && androidMetrics.get(key);
    var m=metric||field||{};
    var [unit,divisor]=field && field.unit==='KB'?['MB',1024]:conversion(m,key);
    var hold=platform==='android'?!!field:gaugeKeys.test(key)||m.statistic==='counter_rate';
    return {key,source:m.source||field?.group,sourceUnit:m.unit,unit,divisor,hold,
      periodSeconds:periodSeconds??(field?.group ? .5 : gaugePeriod(key,m,platform))};
  }
  function androidRangeFields(group) {
    return androidFields[group].map(function([label,key]){
      var rule=describe(key,null,'android');
      return [label,group,key,rule.unit,rule.divisor];
    });
  }

  // The chart adapters supply source time, target identity and explicit gauge
  // observations. Store only the original value; a held value cannot propagate.
  var heldLabel='（沿用上一窗）';
  function gaugeWindowReader() {
    var previous=new Map();
    return function(key,value,time,instance,source,healthy,period,meta){
      var prior=previous.get(key);
      var same=healthy && prior && instance===prior.instance && source===prior.source;
      var seq=meta?.seq;
      if(meta?.is_reused){
        // Another view of this observation is neither a new sample nor a second loss.
        if(!same || !Number.isSafeInteger(seq) || seq!==prior.seq || time!==prior.time ||
           meta.age_ms>1.5*period)previous.delete(key);
        else if(value===null && prior.held)return prior.value;
        return;
      }
      if(healthy && Number.isFinite(value)){
        previous.set(key,{value,time,instance,source,seq});
        return;
      }
      previous.delete(key);
      if(value===null && same && !prior.held && time>prior.time && time-prior.time<=1.5*period &&
         ((seq==null && prior.seq==null) || (Number.isSafeInteger(seq) && seq===prior.seq+1))){
        if(seq!=null)previous.set(key,{value:prior.value,time,instance,source,seq,held:true});
        return prior.value;
      }
    };
  }

  var androidDisplayByRaw=new WeakMap();
  function androidGaugePeriod(rows,group,fallback) {
    // Older rows lack a source clock. Never infer a slow source from a stall or a skipped sequence.
    var gaps=[],prev;
    for(var i=0;i<Math.min(rows.length,65);i++){
      var m=rows[i].metric_meta?.[group];
      if(!m || m.is_reused || !Number.isFinite(m.sampled_at_ms))continue;
      if(prev && m.seq===prev.seq+1 && m.sampled_at_ms>prev.sampled_at_ms)
        gaps.push(m.sampled_at_ms-prev.sampled_at_ms);
      prev=m;
    }
    if(gaps.length<2)return fallback;
    gaps.sort((a,b)=>a-b);
    return Math.min(2000,gaps[(gaps.length-1)>>1]);
  }
  function androidDisplayRows(rows) {
    var carry=gaugeWindowReader(), periods=[];
    for(var i=1;i<Math.min(rows.length,65);i++){
      var dt=rows[i].t_ms-rows[i-1].t_ms;
      if(dt>0)periods.push(dt);
    }
    periods.sort((a,b)=>a-b);
    var period=Math.min(1000,periods[periods.length>>1]||500);
    var groups=Object.keys(androidGauges),cadence={};
    groups.forEach(function(group){cadence[group]=androidGaugePeriod(rows,group,period);});
    return rows.map(function(row){
      var display=row;
      var instance=JSON.stringify([row.target,row.target_generation,row.cpu?.pid??row.mem?.pid??row.net?.pid]);
      var healthy=(metricIsFresh(row,'cpu') && Number.isFinite(row.cpu?.cpu_proc_pct)) ||
        (metricIsFresh(row,'mem') && Number.isFinite(row.mem?.pss_kb));
      for(var group of groups){
        var block=row[group],meta=row.metric_meta?.[group];
        var time=Number.isFinite(meta?.sampled_at_ms)?meta.sampled_at_ms:row.t_ms;
        var usable=healthy && (!block?.error || (group==='gpu' && block.error==='gpu_unavailable'));
        for(var key of androidGauges[group]){
          var value=block?.[key];
          var last=carry(key,value,time,instance,group,usable,cadence[group],meta);
          if(last===undefined)continue;
          if(display===row)display=Object.assign({},row,{held:new Set(),sourceRow:row});
          if(display[group]===block)display[group]=Object.assign({},block);
          display[group][key]=last;display.held.add(key);
        }
      }
      if(display===row)androidDisplayByRaw.delete(row);
      else androidDisplayByRaw.set(row,display);
      return display;
    });
  }

  function processResourceObserved(point) {
    var v=point.values;
    return !point.round_gap && point.fps_reason!=='render_link_interrupted' &&
      (Number.isFinite(v.cpu_process_pct) || Number.isFinite(v.mem_pss_kb));
  }

  var gaugeKeys=/^(?:cpu_process_pct|cpu_total_pct|cpu\.(?:system_total_pct|process_percent_of_core|process_percent_of_device_capacity)|mem_\w+_kb|sys_mem_\w+_kb|therm_\w+_c|gpu_load|gpu_cur_freq|net_(?:up|down)_delta|io\.process_disk_(?:read|write)_bytes_per_second|memory\.(?:resident_bytes|phys_footprint_bytes)|gpu\.(?:device|renderer|tiler)_utilization|temperature\.battery_c|process\.thread_count)$/;
  // A slow source can be absent from several unrelated batches. Do not infer
  // its period from a stall, or lengthen the independent stream health check.
  function gaugePeriod(key, metric, platform) {
    var requested=metric?.sampling?.requested_interval_ms;
    if (Number.isFinite(requested) && requested > 0) return Math.min(2,requested/1000);
    if (platform==='ios' && key==='temperature.battery_c') return 2;
    if (platform==='harmonyos' && (diskRate(key) || key==='cpu.process_percent_of_device_capacity')) return 2;
    return 1;
  }
  // A missing observation may borrow once. A broken counter pair, unknown
  // source or untrusted timestamp cannot establish continuity.
  var invalidWindow=/first_window|warm.up|baseline|reset|regress|discontinu|source_(?:changed|unknown|unavailable)|instance.changed|identity|target_unverified|permission_denied|reconnect|timeout|disconnect|interrupted|clock[ _]unavailable|arrival_unverified|delta_invalid|invalid_snapshot/i;
  function platformDisplayPoints(points,scale,changed,descriptors,platform) {
    var carry=gaugeWindowReader(), excluded=new Set(changed);
    var rules=new Map();
    var lastResourceTime=-Infinity;
    return points.map(function(p){
      var values, held;
      if(p.round_gap || p.fps_reason==='render_link_interrupted')carry=gaugeWindowReader();
      var broken=p.round_gap || p.fps_reason==='render_link_interrupted';
      var processRound=Object.hasOwn(p.values,'cpu_process_pct') || Object.hasOwn(p.values,'mem_pss_kb');
      var observed=processRound ? processResourceObserved(p) : Object.values(p.values).some(Number.isFinite);
      // A sparse source can publish a missing gauge in its own event. Another
      // resource event in the same period confirms the stream is still active.
      if(broken || (processRound && !observed))lastResourceTime=-Infinity;
      else if(observed)lastResourceTime=p.time;
      var valid=!broken && (observed || (!processRound && p.observation_mode==='metric_update' &&
        p.time>=lastResourceTime && p.time-lastResourceTime<=1.5*scale));
      var source=p.observation_source||'';
      for(var key of Object.keys(p.values)){
        if(excluded.has(key))continue;
        if(!rules.has(key))rules.set(key,describe(key,descriptors[key],platform));
        var rule=rules.get(key);
        if(!rule.hold)continue;
        var reason=p.missingReasons?.[key];
        var healthy=valid && !p.rateBaseline?.has(key) && !(reason && invalidWindow.test(reason));
        var last=carry(key,p.values[key],p.time,p.instance,source,healthy,rule.periodSeconds*scale);
        if(last===undefined)continue;
        if(!values){values=Object.assign({},p.values);held=new Set();}
        values[key]=last;held.add(key);
      }
      return values?Object.assign({},p,{values:values,held:held}):p;
    });
  }
  window.PerfMetricContract=Object.freeze({
    describe, displayUnit, factor, diskRate, metricSignature, smartPerfMemory, gameJankKeys, smartPerfJankKeys,
    metricIsFresh, heldLabel, gaugeWindowReader, androidRangeFields, androidDisplayRows, networkDirection,
    androidPoint:row=>androidDisplayByRaw.get(row)||row, processResourceObserved, platformDisplayPoints
  });
})();
