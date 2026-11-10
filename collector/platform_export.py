"""Self-contained batch report using the public platform charts, without Android formulas."""
import json
from pathlib import Path
import re
import csv
import io
from metric_registry import event_samples


def render_platform_csv(rows):
    """Long-form raw observations, preserving each metric's native semantics."""
    model = export_model(rows)
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(('sample_id', 'source_time', 'time_unit', 'clock_domain',
                     'metric', 'label', 'value', 'unit', 'scope', 'source', 'statistic', 'reason',
                     'aggregation_weight', 'native_window'))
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


def render_platform_html(rows, assets_dir=None):
    model = export_model(rows)
    assets = Path(assets_dir) if assets_dir else Path(__file__).resolve().parents[1] / 'web' / 'assets'
    def script(name):
        return re.sub(r'</script', r'<\\/script', (assets / name).read_text(encoding='utf-8'), flags=re.I)
    data = json.dumps(model, ensure_ascii=False, allow_nan=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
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
 var meta=d.meta, device=meta.device_info||{}, end=d.end;
 document.getElementById('title').textContent=({android:'Android',ios:'iOS',harmonyos:'HarmonyOS'}[meta.platform]||meta.platform)+' · '+samples.length+' 个原始样本 · '+window.PerfFormats.executionLabel(meta.execution);
 document.getElementById('context').textContent=window.PerfCharts.deviceInfoLines(device).map(function(row){return row.label+'：'+row.value;}).join(' · ');
 document.getElementById('outcome').textContent='采集终态：'+end.status+' · '+(end.reason||'');
 document.getElementById('scope').textContent='时钟：'+(samples.length?Array.from(new Set(samples.map(function(s){return s.source_timestamp.clock_domain;}))).join(' / '):'无样本')+(d.hosted_target?' · 场景备注：'+(d.hosted_target.requested_scene_ref||'未填写'):'')+(d.public_notice?' · '+d.public_notice:'')+(meta.evidence_status?' · '+meta.evidence_status.reason:'');
 if(!samples.length)document.getElementById('empty').textContent='没有有效样本，无法绘图。'+((end.failure||{}).reason||end.reason||'');
 var model=window.PerfReportModel.fromSamples(samples);
 window.PerfPlatformSummary.render(document.getElementById('quality'),samples);
 if(samples.length)window.PerfPlatformCards.render(document.getElementById('cards'),model.descriptors,model.points,model.origin,model.unit,model.changed,true,meta.session_id,meta.platform,false,d.network_observations);
})();
</script></body></html>'''
