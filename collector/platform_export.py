"""Self-contained batch report using the public platform charts, without Android formulas."""
import json
from pathlib import Path
import re


def export_model(rows):
    if not rows or rows[0].get('format') != 'perfcollect-platform-v1':
        raise ValueError('仅支持公共批次报告')
    ends = [r['payload'] for r in rows if r.get('event') == 'session_end']
    if not ends:
        raise ValueError('采集尚未收尾，暂不能导出离线报告')
    return {'meta': rows[0], 'end': ends[-1],
            'public_notice': next((r['payload']['public_notice'] for r in rows
                                   if r.get('event') == 'session_info' and r['payload'].get('public_notice')), None),
            'samples': [sample for r in rows if r.get('event') == 'sample_batch'
                        for sample in r['payload']['samples']],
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
 document.getElementById('context').textContent='设备：'+(device.model||'未获取')+' · 系统：'+(device.system_version||'未获取')+' · 会话：'+meta.session_id;
 document.getElementById('outcome').textContent='采集终态：'+end.status+' · '+(end.reason||'');
 document.getElementById('scope').textContent='时钟：'+(samples.length?Array.from(new Set(samples.map(function(s){return s.source_timestamp.clock_domain;}))).join(' / '):'无样本')+(d.hosted_target?' · 场景备注：'+(d.hosted_target.requested_scene_ref||'未填写'):'')+(d.public_notice?' · '+d.public_notice:'')+(meta.evidence_status?' · '+meta.evidence_status.reason:'');
 if(!samples.length)document.getElementById('empty').textContent='没有有效样本，无法绘图。'+((end.failure||{}).reason||end.reason||'');
 var descriptors={}, signatures={}, changed=[];
 var points=samples.map(function(s){var values={};Object.keys(s.metrics).forEach(function(k){var m=s.metrics[k],sig=window.PerfCharts.metricSignature(m);if(signatures[k]&&signatures[k]!==sig&&changed.indexOf(k)<0)changed.push(k);signatures[k]=sig;descriptors[k]=m;values[k]=m.value;});return {time:s.source_timestamp.value,values:values,observation_mode:s.observation_mode,observation_source:s.observation_source};});
 if(samples.some(function(s){return !!s.observation_source;}))points.sort(function(a,b){return a.time-b.time;});
 window.PerfPlatformSummary.render(document.getElementById('quality'),samples);
 if(samples.length)window.PerfPlatformCards.render(document.getElementById('cards'),descriptors,points,points[0].time,samples[0].source_timestamp.unit,changed,true,meta.session_id);
})();
</script></body></html>'''
