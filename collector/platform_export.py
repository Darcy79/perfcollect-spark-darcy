"""Self-contained batch report using the public platform charts, without Android formulas."""
import json
from pathlib import Path
import re
import csv
import io
import os
import tempfile
from itertools import chain
from metric_registry import event_samples


def ensure_report_exports(report):
    """Publish missing sibling exports for a finished batch report, including older captures."""
    from platform_capture import FORMAT, MAX_BYTES, read_report_rows
    report = Path(report)
    missing = [(report.with_suffix(ext), render) for ext, render in
               (('.csv', render_platform_csv), ('.html', render_platform_html))
               if not report.with_suffix(ext).is_file()]
    if not missing:
        return
    with report.open('rb') as stream:
        first = stream.readline(MAX_BYTES + 2)
    if len(first) > MAX_BYTES + 1 or not first.strip():
        return
    meta = json.loads(first)
    if not isinstance(meta, dict) or meta.get('format') != FORMAT:
        return
    # Offline charts and CSV are derived from normalized observations. The ZIP
    # export independently verifies the raw evidence before including it.
    rows = read_report_rows(report, verify_evidence=False)
    if not rows or rows[-1].get('event') != 'session_end':
        return
    for dest, render in missing:
        with tempfile.NamedTemporaryFile(dir=report.parent, delete=False, suffix='.tmp') as tmp:
            temporary = Path(tmp.name)
        try:
            temporary.write_bytes(render(rows).encode('utf-8'))
            try:
                # Both operations publish a complete file and refuse to overwrite an existing export.
                if os.name == 'nt':
                    os.rename(temporary, dest)
                else:
                    os.link(temporary, dest)
            except FileExistsError:
                if not dest.is_file():
                    raise
        finally:
            temporary.unlink(missing_ok=True)


def render_platform_csv(rows):
    """Long-form raw observations, preserving each metric's native semantics."""
    model = export_model(rows)
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    has_scope_reason = any(metric.get('scope_reason') for sample in model['samples']
                           for metric in sample['metrics'].values())
    writer.writerow(('sample_id', 'source_time', 'time_unit', 'clock_domain',
                     'metric', 'label', 'value', 'unit', 'scope', 'source', 'statistic', 'reason',
                     'aggregation_weight', 'native_window') + (('scope_reason',) if has_scope_reason else ()))
    def cell(value):
        if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value
    for sample in model['samples']:
        stamp = sample['source_timestamp']
        for key, metric in sample['metrics'].items():
            row = (sample.get('sample_id'), stamp['value'], stamp['unit'], stamp.get('clock_domain'),
                   key, (metric.get('view') or {}).get('label', metric.get('display_name', key)),
                   metric.get('value'), metric.get('unit'), metric.get('scope'), metric.get('source'),
                   metric.get('statistic'), metric.get('reason'),
                   (metric.get('aggregation') or {}).get('weight'),
                   json.dumps(metric['native_window'], ensure_ascii=False, sort_keys=True) if 'native_window' in metric else None)
            if has_scope_reason:
                row += (metric.get('scope_reason'),)
            writer.writerow([cell(value) for value in row])
    return '\ufeff' + stream.getvalue()


def export_model(rows):
    if not rows or rows[0].get('format') != 'perfcollect-platform-v1':
        raise ValueError('仅支持公共批次报告')
    ends = [r['payload'] for r in rows if r.get('event') == 'session_end']
    if not ends:
        raise ValueError('采集尚未收尾，暂不能导出离线报告')
    return {'meta': rows[0], 'end': ends[-1],
            'network_observations':[r['payload']['observation'] for r in rows if r.get('event')=='diagnostic' and r.get('payload',{}).get('kind')=='ios_network_state_v1'],
            'public_notice': next((r['payload']['public_notice'] for r in rows
                                   if r.get('event') == 'session_info' and r['payload'].get('public_notice')), None),
            'samples': [sample for r in rows for sample in event_samples(r)],
            'hosted_target': next((r['payload']['hosted_target'] for r in rows
                                  if isinstance(r.get('payload'), dict) and r['payload'].get('hosted_target')), None)}


def chart_sample(sample):
    """Fields used by the live-style charts, scope checks and historical quality table."""
    projected = {k: sample[k] for k in ('sample_id', 'source_timestamp', 'observation_mode',
                 'observation_source', 'frame_intervals_ns', 'frame_interval_observation') if k in sample}
    if 'frame_intervals_ns' not in projected and 'frame_intervals_ns' in (sample.get('payload') or {}):
        projected['frame_intervals_ns'] = sample['payload']['frame_intervals_ns']
    target = sample.get('target') or {}
    projected['target'] = {k: target[k] for k in ('app_id', 'recording_process_instance') if k in target}
    fields = ('value', 'unit', 'scope', 'scope_reason', 'source', 'source_version', 'window', 'semantic_status',
              'statistic', 'scale', 'sampling', 'quality', 'reason', 'reason_code', 'aggregation',
              'label', 'display_name', 'view', 'attribution_varied',
              'cpu_count', 'cpu_count_source', 'cpu_count_observation')
    metrics = {}
    for key, metric in sample['metrics'].items():
        item = {k: metric[k] for k in fields if k in metric}
        # Older SmartPerf reports authenticate the interval list against its original text.
        if key == 'frame_intervals_ns' and metric.get('source') == 'SP_daemon.fpsJitters' and 'raw' in metric:
            item['raw'] = metric['raw']
        metrics[key] = item
    projected['metrics'] = metrics
    return projected


def chart_report_rows(rows):
    stream = iter(rows)
    meta = next(stream, None)
    if meta is None:
        return []
    if meta.get('format') != 'perfcollect-platform-v1':
        return list(chain([meta], stream))
    result = [meta]
    for row in stream:
        kind = row.get('event')
        payload = row.get('payload') or {}
        samples = event_samples(row)
        if samples:
            body = {'samples': [chart_sample(s) for s in samples]}
            if kind == 'diagnostic':
                body['kind'] = payload['kind']
        elif kind == 'session_end':
            body = {k: payload[k] for k in ('status', 'reason', 'failure', 'capability_status',
                                             'sample_count', 'batch_count') if k in payload}
        elif kind == 'session_info':
            body = {k: payload[k] for k in ('capture_mode', 'public_notice', 'hosted_target') if k in payload}
        elif kind == 'diagnostic' and payload.get('kind') == 'ios_network_state_v1':
            body = {'kind': payload['kind'], 'observation': payload['observation']}
        else:
            continue
        result.append({'event': kind, 'payload': body})
    return result


def render_platform_html(rows, assets_dir=None):
    model = export_model(chart_report_rows(rows))
    # The standalone viewer consumes normalized metrics and frame intervals.
    # Per-metric native evidence remains in the original session JSONL.
    templates = {}
    descriptor_fields = ('unit', 'display_name', 'sampling', 'scale', 'scope', 'scope_reason',
                         'semantic_status', 'source', 'source_version', 'statistic', 'view', 'window')
    samples = []
    for sample in model['samples']:
        metrics = {}
        for key, metric in sample['metrics'].items():
            values = {k: v for k, v in metric.items() if k not in ('native_observation', 'native_window')}
            descriptor = {k: values.pop(k) for k in descriptor_fields if k in values}
            signature = json.dumps(descriptor, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            if signature not in templates:
                templates[signature] = len(templates)
            metrics[key] = [templates[signature], values]
        samples.append({**sample, 'metrics': metrics})
    model['samples'] = samples
    model['metric_templates'] = [json.loads(signature) for signature in templates]
    assets = Path(assets_dir) if assets_dir else Path(__file__).resolve().parents[1] / 'web' / 'assets'
    def script(name):
        return re.sub(r'</script', r'<\\/script', (assets / name).read_text(encoding='utf-8'), flags=re.I)
    data = json.dumps(model, ensure_ascii=False, allow_nan=False, separators=(',', ':')).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    style = (assets / 'style.css').read_text(encoding='utf-8')
    return '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PerfCollect 离线性能报告</title>
<style>''' + style + '''
body{padding:20px;box-sizing:border-box}main{max-width:1600px;margin:auto}h1{font-size:24px;margin-bottom:12px}p{line-height:1.7;overflow-wrap:anywhere}
</style></head><body><main><h1 id="title"></h1><p id="context"></p><p id="outcome"></p>
<p id="scope"></p><p>内嵌标准化观测与终态；完整原始命令证据请同时保存原始 ZIP。人工场景备注不证明独立小程序归属。</p>
<div id="quality"></div><div id="cards"></div><p id="empty"></p></main>
<script id="report-data" type="application/json">''' + data + '''</script>
<script>''' + script('echarts.min.js') + '''</script><script>''' + script('app.js') + '''</script>
<script>
(function(){
 var d=JSON.parse(document.getElementById('report-data').textContent), samples=d.samples;
 samples.forEach(function(sample){Object.keys(sample.metrics).forEach(function(key){
   var pair=sample.metrics[key];
   sample.metrics[key]={...d.metric_templates[pair[0]],...pair[1]};
 });});
 var meta=d.meta, device=window.PerfNetworkStatus.reportDevice(meta.device_info,d.network_observations), end=d.end;
 document.getElementById('title').textContent=({android:'Android',ios:'iOS',harmonyos:'HarmonyOS'}[meta.platform]||meta.platform)+' · '+samples.length+' 个原始样本 · '+window.PerfFormats.executionLabel(meta.execution);
 document.getElementById('context').textContent=window.PerfCharts.deviceInfoLines(device).map(function(row){return row.label+'：'+row.value;}).join(' · ');
 document.getElementById('outcome').textContent='采集终态：'+end.status+' · '+(end.reason||'');
 document.getElementById('scope').textContent='时钟：'+(samples.length?Array.from(new Set(samples.map(function(s){return s.source_timestamp.clock_domain;}))).join(' / '):'无样本')+(d.hosted_target?' · 场景备注：'+(d.hosted_target.requested_scene_ref||'未填写'):'')+(d.public_notice?' · '+d.public_notice:'')+(meta.evidence_status?' · '+meta.evidence_status.reason:'');
 if(!samples.length)document.getElementById('empty').textContent='没有有效样本，无法绘图。'+((end.failure||{}).reason||end.reason||'');
 var model=window.PerfReportModel.fromSamples(samples,meta);
 window.PerfPlatformSummary.render(document.getElementById('quality'),samples);
 if(samples.length)window.PerfPlatformCards.render(document.getElementById('cards'),model.descriptors,model.points,model.origin,model.unit,model.changed,true,meta.session_id,meta.platform,false,d.network_observations);
})();
</script></body></html>'''
