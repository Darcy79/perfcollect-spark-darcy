"""Self-contained batch report using the public platform charts, without Android formulas."""
import base64
import gzip
import json
from pathlib import Path
from platform_paths import PROJECT_ROOT
import re
import csv
import io
import os
import tempfile
import threading
import logging
from itertools import chain
from contextlib import ExitStack
from copy import deepcopy
from perfcollect.workbench.dashboard_assets import dashboard_asset, dashboard_script
from perfcollect.metrics.metric_registry import event_samples
from perfcollect.metrics.network_traffic import NetworkTraffic
from perfcollect.capture.platform_live import chart_instance, chart_timestamp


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
    from perfcollect.history.history_chart_cache import MIN_REPORT, report_key
    key = (report_key(report) if meta.get('platform') == 'harmonyos' and
           report.stat().st_size >= MIN_REPORT and any(p.suffix == '.html' for p, _ in missing) else None)
    if key is not None:
        _stream_harmony_exports(report, missing, key)
        return
    rows = read_report_rows(report, verify_evidence=False)
    if not rows or rows[-1].get('event') != 'session_end':
        return
    wide = _uses_wide_csv(meta)
    if wide:
        rows = chart_report_rows(rows, compact=True)
    for dest, render in missing:
        with tempfile.NamedTemporaryFile(dir=report.parent, delete=False, suffix='.tmp') as tmp:
            temporary = Path(tmp.name)
        try:
            if dest.suffix == '.csv':
                with temporary.open('w', encoding='utf-8-sig', newline='') as stream:
                    if wide:
                        _write_wide_csv(rows, stream)
                    else:
                        write_platform_csv(rows, stream)
            else:
                html = _platform_html(export_model(rows), rows[0]['chart_metric_templates'], None) if wide else render(rows)
                temporary.write_bytes(html.encode('utf-8'))
            _publish_export(temporary, dest)
        finally:
            temporary.unlink(missing_ok=True)


def _publish_export(temporary, dest):
    try:
        if os.name == 'nt':
            os.rename(temporary, dest)
        else:
            os.link(temporary, dest)
    except FileExistsError:
        if not dest.is_file():
            raise


class _UnfinishedRecording(Exception):
    pass


class RecordingExport:
    """Follow the durable file boundary without queuing samples on the capture thread."""
    def __init__(self, report):
        self.report = Path(report)
        self.changed = threading.Condition()
        self.boundary = 0
        self.closed = False
        self.complete = False
        self.worker = None

    def advance(self, offset):
        from perfcollect.history.history_chart_cache import MIN_REPORT
        if self.closed or offset < MIN_REPORT or offset - self.boundary < 128 * 1024:
            return
        with self.changed:
            self.boundary = offset
            if self.worker is None:
                self.worker = threading.Thread(target=self._run, daemon=True)
                try:
                    self.worker.start()
                except (OSError, RuntimeError):
                    self.worker = None
                    self.closed = True
                    logging.getLogger(__name__).exception('Report preparation deferred to stop')
                    return
            self.changed.notify()

    def _available(self, position):
        with self.changed:
            self.changed.wait_for(lambda: self.closed or self.boundary > position)
            if self.closed and not self.complete:
                raise _UnfinishedRecording
            return self.boundary

    def _run(self):
        try:
            missing = [(self.report.with_suffix(ext), None) for ext in ('.csv', '.html')]
            _stream_harmony_exports(self.report, missing, None, self._available)
        except _UnfinishedRecording:
            pass
        except Exception:
            logging.getLogger(__name__).exception('Incremental report export deferred to finalization')

    def finish(self, complete):
        if self.worker is not None:
            with self.changed:
                try:
                    self.boundary = self.report.stat().st_size
                    self.complete = complete
                finally:
                    self.closed = True
                    self.changed.notify()
            self.worker.join()


def _stream_harmony_exports(report, missing, key, available=None):
    """Project batches once and derive both local exports from the finished projection."""
    from platform_capture import read_events
    from perfcollect.storage.platform_evidence import pending_chart_verification, requires_archive
    from perfcollect.history.history_chart_cache import harmony_chart_key, publish, report_key
    with ExitStack() as stack:
        paths = {}
        for dest, _ in missing:
            with tempfile.NamedTemporaryFile(dir=report.parent, delete=False, suffix='.tmp') as tmp:
                paths[dest.suffix] = Path(tmp.name)
            stack.callback(paths[dest.suffix].unlink, missing_ok=True)
        csv_file = (stack.enter_context(paths['.csv'].open('w', newline='', encoding='utf-8-sig'))
                    if '.csv' in paths else None)
        events = read_events(report, available=available)
        if available is None:
            packed = chart_report_rows(events, compact=True)
        else:
            # Hold only the descriptor table between batches. Materialize the
            # much smaller chart projection once, after the producer has closed.
            with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as spool:
                projected = _chart_rows(events, compact=True)
                meta = next(projected)
                for row in projected:
                    spool.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
                spool.seek(0)
                packed = [meta]
                packed.extend(json.loads(line) for line in spool)
        if not packed or packed[-1]['event'] != 'session_end':
            return
        if requires_archive(packed):
            packed[0]['evidence_status'] = pending_chart_verification()
        html = _platform_html(export_model(packed), packed[0]['chart_metric_templates'], None)
        paths['.html'].write_bytes(html.encode('utf-8'))
        if csv_file:
            _write_wide_csv(packed, csv_file)
            csv_file.close()
        for dest, _ in missing:
            _publish_export(paths[dest.suffix], dest)
        final_key = report_key(report)
        if key is None or key == final_key:
            publish(harmony_chart_key(final_key, packed[0].get('device_info') or {}), packed)

def _uses_wide_csv(meta):
    from platform_capture import IOS_CONTINUOUS_PROFILE
    return meta.get('platform') == 'harmonyos' or (
        meta.get('platform') == 'ios' and meta.get('event_capacity_profile') == IOS_CONTINUOUS_PROFILE)


def _write_wide_csv(packed, stream):
    """Analysis sheet: one row per observation. Keep scope and unit changes distinct."""
    templates = packed[0]['chart_metric_templates']
    columns = {}
    indices = {}
    samples = [s for row in packed for s in event_samples(row)]
    for sample in samples:
        for key, (index, _) in sample['metrics'].items():
            pair = (key, index)
            if pair not in indices:
                descriptor = templates[index]
                signature = (key, descriptor.get('unit'), descriptor.get('scope'),
                             descriptor.get('source'), descriptor.get('statistic'))
                indices[pair] = columns.setdefault(signature, len(columns))
    writer = csv.writer(stream)
    header = ['sample_id', 'source_time', 'time_unit', 'clock_domain']
    observation_fields = ('observation_source', 'observation_mode') if packed[0]['platform'] == 'ios' else ()
    header.extend(observation_fields)
    for key, unit, scope, source, statistic in columns:
        header.append(_csv_cell(' | '.join(str(v or '') for v in (key, unit, scope, source, statistic))))
    writer.writerow(header)
    for sample in samples:
        stamp = sample['source_timestamp']
        values = [None] * len(columns)
        for key, (index, fields) in sample['metrics'].items():
            value = fields.get('value')
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
            values[indices[key, index]] = _csv_cell(value)
        writer.writerow([_csv_cell(sample.get('sample_id')), _csv_cell(stamp['value']),
                         _csv_cell(stamp['unit']), _csv_cell(stamp.get('clock_domain')),
                         *(_csv_cell(sample.get(k)) for k in observation_fields), *values])


def render_report_csv(rows):
    if not _uses_wide_csv(rows[0]):
        return render_platform_csv(rows)
    stream = io.StringIO(newline='')
    _write_wide_csv(chart_report_rows(rows, compact=True), stream)
    return '\ufeff' + stream.getvalue()


def render_platform_csv(rows):
    """Long-form raw observations, preserving each metric's native semantics."""
    stream = io.StringIO(newline='')
    write_platform_csv(rows, stream)
    return '\ufeff' + stream.getvalue()


def write_platform_csv(rows, stream):
    model = export_model(rows)
    writer = csv.writer(stream)
    has_scope_reason = any(metric.get('scope_reason') for sample in model['samples']
                           for metric in sample['metrics'].values())
    _csv_header(writer, has_scope_reason)
    for sample in model['samples']:
        if model['meta'].get('platform') == 'harmonyos':
            sample = _with_harmony_frame_metrics(sample)
        _csv_sample(writer, sample, has_scope_reason)


def _csv_header(writer, has_scope_reason):
    writer.writerow(('sample_id', 'source_time', 'time_unit', 'clock_domain',
                     'metric', 'label', 'value', 'unit', 'scope', 'source', 'statistic', 'reason',
                     'aggregation_weight', 'native_window') + (('scope_reason',) if has_scope_reason else ()))


def _csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def _csv_sample(writer, sample, has_scope_reason):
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
        writer.writerow([_csv_cell(value) for value in row])


def export_model(rows):
    if not rows or rows[0].get('format') != 'perfcollect-platform-v1':
        raise ValueError('仅支持公共批次报告')
    ends = [r['payload'] for r in rows if r.get('event') == 'session_end']
    if not ends:
        raise ValueError('采集尚未收尾，暂不能导出离线报告')
    meta = rows[0]
    if meta.get('platform') == 'harmonyos':
        from perfcollect.capture.platform_live import harmony_cpu_device
        meta = {**meta, 'device_info': harmony_cpu_device(meta.get('device_info'),
                (s for row in rows for s in event_samples(row)))}
    return {'meta': meta, 'end': ends[-1],
            'sample_count': sum(len(event_samples(r)) for r in rows if r.get('event') == 'sample_batch'),
            'network_observations':[r['payload']['observation'] for r in rows if r.get('event')=='diagnostic' and r.get('payload',{}).get('kind')=='ios_network_state_v1'],
            'public_notice': next((r['payload']['public_notice'] for r in rows
                                   if r.get('event') == 'session_info' and r['payload'].get('public_notice')), None),
            'samples': [sample for r in rows for sample in event_samples(r)],
            'hosted_target': next((r['payload']['hosted_target'] for r in rows
                                  if isinstance(r.get('payload'), dict) and r['payload'].get('hosted_target')), None)}


def _with_harmony_frame_metrics(sample):
    """Derive window frame times and backfill legacy game Jank from recorded intervals."""
    from perfcollect.capture.platform_live import with_harmony_frame_times
    sample = with_harmony_frame_times(sample)
    metrics = sample['metrics']
    if (metrics.get('fps', {}).get('source') != 'RenderService.wagame_buffer'
            or ('jank.game_frame_intervals' in metrics and 'jank.game_frame_intervals_big' in metrics)):
        return sample
    from platform_paths import import_builtin_module
    frame_jank = import_builtin_module('harmonyos.src.perfcollectharmony.frame_jank')
    derived = frame_jank.game_frame_jank_metrics(sample)
    return {**sample, 'metrics': {**metrics, **derived}} if derived else sample


_CHART_DESCRIPTOR_FIELDS = ('unit', 'scope', 'scope_reason', 'source', 'source_version', 'window', 'semantic_status',
              'statistic', 'scale', 'sampling', 'quality', 'reason', 'reason_code',
              'label', 'display_name', 'view', 'attribution_varied',
              'cpu_count', 'cpu_count_source', 'cpu_count_observation')
_CHART_FIELDS = ('value', *_CHART_DESCRIPTOR_FIELDS, 'aggregation')


def _include_raw(key, metric):
    # Older SmartPerf reports authenticate the interval list against its original text.
    return (key == 'frame_intervals_ns' and metric.get('source') == 'SP_daemon.fpsJitters'
            and 'raw' in metric)


def chart_sample(sample, platform=None, traffic=None, timing=None, host_ns=None, *, packer=None):
    """Fields used by the live-style charts, scope checks and historical quality table."""
    if platform == 'harmonyos':
        sample = _with_harmony_frame_metrics(sample)
    projected = {k: sample[k] for k in ('sample_id', 'source_timestamp', 'observation_mode',
                 'observation_source', 'frame_intervals_ns', 'frame_interval_observation') if k in sample}
    projected['source_timestamp'] = chart_timestamp(sample)
    instance = chart_instance(sample)
    if instance is not None:
        projected['instance'] = instance
    if timing is not None:
        gap = timing.observe(sample, host_ns)
        if gap:
            projected['round_gap'] = gap
    windows = traffic.add(sample) if traffic is not None else None
    if windows:
        projected['network_windows'] = windows
    if 'frame_intervals_ns' not in projected and 'frame_intervals_ns' in (sample.get('payload') or {}):
        projected['frame_intervals_ns'] = sample['payload']['frame_intervals_ns']
    target = sample.get('target') or {}
    projected['target'] = {k: target[k] for k in ('app_id', 'recording_process_instance') if k in target}
    if packer is not None:
        # Project and intern in a single pass. A wide SmartPerf batch has more
        # than 180 metrics; building and filtering an intermediate dict per
        # metric used to cost a second walk through every observation.
        projected['metrics'] = packer.pack_metrics(sample['metrics'])
        return projected
    metrics = {}
    for key, metric in sample['metrics'].items():
        item = {k: metric[k] for k in _CHART_FIELDS if k in metric}
        if _include_raw(key, metric):
            item['raw'] = metric['raw']
        metrics[key] = item
    projected['metrics'] = metrics
    return projected


class ChartMetricPacker:
    """Store repeated chart metadata once, preserving per-observation changes."""
    def __init__(self):
        self.templates = []
        self.previous = {}
        self.indices = {}

    def pack(self, sample):
        return {**sample, 'metrics': self.pack_metrics(sample['metrics'])}

    def pack_metrics(self, metrics):
        packed = {}
        for key, metric in metrics.items():
            values = {'value': metric['value']} if 'value' in metric else {}
            if 'aggregation' in metric:
                values['aggregation'] = metric['aggregation']
            if _include_raw(key, metric):
                values['raw'] = metric['raw']
            descriptor = {k: metric[k] for k in _CHART_DESCRIPTOR_FIELDS if k in metric}
            prior = self.previous.get(key)
            if prior is None or prior[0] != descriptor:
                signature = json.dumps(descriptor, ensure_ascii=False, allow_nan=False,
                                       separators=(',', ':'), sort_keys=True)
                index = self.indices.get(signature)
                if index is None:
                    index = len(self.templates)
                    self.templates.append(descriptor)
                    self.indices[signature] = index
                self.previous[key] = (descriptor, index)
            else:
                index = prior[1]
            packed[key] = [index, values]
        return packed


def chart_report_rows(rows, compact=False):
    return list(_chart_rows(rows, compact))


def history_chart_body(events, *, confirmed_ram=None):
    """Serialize projected points as they arrive. The shared template table finishes last."""
    from perfcollect.storage.platform_evidence import pending_chart_verification, requires_archive
    rows = _chart_rows(events, compact=True, confirmed_ram=confirmed_ram)
    meta = next(rows)
    verify = requires_archive([meta])
    body = io.BytesIO()
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'))
    end = None
    need_cpu = meta.get('platform') == 'ios'
    if need_cpu:
        from perfcollect.capture.platform_live import apply_cpu_observation
        device = meta.get('device_info')
        meta['device_info'] = deepcopy(device) if isinstance(device, dict) else {}
    for row in rows:
        end = row['event']
        if end == 'session_info':
            verify = verify or requires_archive([meta, row])
        if need_cpu and end == 'sample_batch':
            need_cpu = not apply_cpu_observation(meta['device_info'], event_samples(row),
                                                 chart_templates=meta['chart_metric_templates'])
        body.write(b',')
        body.write(encoder.encode(row).encode('utf-8'))
    if verify:
        meta['evidence_status'] = pending_chart_verification()
    header = encoder.encode(meta).encode('utf-8')
    return b''.join((b'[', header, body.getbuffer(), b']')), end == 'session_end'


def _chart_rows(rows, compact, *, confirmed_ram=None):
    stream = iter(rows)
    meta = next(stream, None)
    if meta is None:
        return []
    if meta.get('format') != 'perfcollect-platform-v1':
        yield from chain([meta], stream)
        return
    from perfcollect.capture.platform_live import HarmonyRoundTiming
    timing = HarmonyRoundTiming() if meta.get("platform") == "harmonyos" else None
    packer = ChartMetricPacker() if compact else None
    traffic = NetworkTraffic()
    meta = {**meta, 'network_totals': traffic.totals}
    if confirmed_ram is None:
        from perfcollect.devices.device_specs import history_ram
        confirmed_ram = history_ram(meta)
    if confirmed_ram:
        meta['device_info'] = {**meta['device_info'], **confirmed_ram}
    if packer:
        meta = {**meta, "chart_metric_templates": packer.templates}
    yield meta
    for row in stream:
        kind = row.get('event')
        payload = row.get('payload') or {}
        samples = event_samples(row)
        if samples:
            if meta.get('platform') == 'harmonyos' and not (meta.get('device_info') or {}).get('cpu_count'):
                from perfcollect.capture.platform_live import harmony_cpu_device
                device = harmony_cpu_device(meta.get('device_info'), samples)
                if device is not None:
                    meta['device_info'] = device
            body = {'samples': [chart_sample(s, meta.get('platform'), traffic, timing,
                                             payload.get('host_received_monotonic_ns'), packer=packer)
                                for s in samples]}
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
        yield {'event': kind, 'payload': body}


def render_platform_html(rows, assets_dir=None):
    model = export_model(rows)
    model['end'] = {k: v for k, v in model['end'].items() if k in (
        'status', 'reason', 'failure', 'capability_status', 'sample_count', 'batch_count')}
    # The standalone viewer consumes normalized metrics and frame intervals.
    # Per-metric native evidence remains in the original session JSONL.
    packer = ChartMetricPacker()
    traffic = NetworkTraffic()
    packed = []
    from perfcollect.capture.platform_live import HarmonyRoundTiming
    platform = model['meta'].get('platform')
    timing = HarmonyRoundTiming() if platform == 'harmonyos' else None
    for row in rows:
        for sample in event_samples(row):
            packed.append(chart_sample(sample, platform, traffic, timing,
                                       row['payload'].get('host_received_monotonic_ns'), packer=packer))
    model['meta'] = {**model['meta'], 'network_totals': traffic.totals}
    model['samples'] = packed
    return _platform_html(model, packer.templates, assets_dir)


def _platform_html(model, templates, assets_dir):
    model['metric_templates'] = templates
    model['meta'] = {k: v for k, v in model['meta'].items() if k != 'chart_metric_templates'}
    assets = Path(assets_dir) if assets_dir else PROJECT_ROOT / 'web' / 'assets'
    def script(name):
        code = dashboard_script(assets) if name == 'app.js' else dashboard_asset(assets, name).read_text(encoding='utf-8')
        return re.sub(r'</script', r'<\\/script', code, flags=re.I)
    data = json.dumps(model, ensure_ascii=False, allow_nan=False, separators=(',', ':')).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    data_type = 'application/json'
    if len(data) >= 65536:
        packed = base64.b64encode(gzip.compress(data.encode('utf-8'), compresslevel=3, mtime=0))
        if len(packed) < len(data):
            data = packed.decode('ascii')
            data_type = 'application/gzip'
    style = dashboard_asset(assets, 'style.css').read_text(encoding='utf-8')
    return '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PerfCollect 离线性能报告</title>
<style>''' + style + '''
body{padding:20px;box-sizing:border-box}main{width:100%;max-width:1600px;margin:auto}h1{font-size:24px;margin-bottom:12px}p{line-height:1.7;overflow-wrap:anywhere}
</style></head><body><main><h1 id="title"></h1><p id="context"></p><p id="outcome"></p>
<p id="scope"></p><p>内嵌标准化观测与终态；完整原始命令证据请同时保存原始 ZIP。人工场景备注不证明独立小程序归属。</p>
<div id="quality"></div><div id="cards"></div><p id="empty"></p></main>
<script id="report-data" type="''' + data_type + '''">''' + data + '''</script>
<script>''' + script('echarts.min.js') + '''</script><script>''' + script('app.js') + '''</script>
<script>
(async function(){
 var node=document.getElementById('report-data'), text=node.textContent;
 if(node.type==='application/gzip'){
   var bytes=Uint8Array.from(atob(text),function(c){return c.charCodeAt(0);});
   var stream=new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
   text=await new Response(stream).text();
 }
 var d=JSON.parse(text), samples=d.samples;
 samples.forEach(function(sample){Object.keys(sample.metrics).forEach(function(key){
   var pair=sample.metrics[key];
   sample.metrics[key]={...d.metric_templates[pair[0]],...pair[1]};
 });});
 var meta=d.meta, device=window.PerfNetworkStatus.reportDevice(meta.device_info,d.network_observations), end=d.end;
 document.getElementById('title').textContent=({android:'Android',ios:'iOS',harmonyos:'HarmonyOS'}[meta.platform]||meta.platform)+' · '+d.sample_count+' 个采样点 · '+window.PerfFormats.executionLabel(meta.execution);
 document.getElementById('context').textContent=window.PerfCharts.deviceInfoLines(device).map(function(row){return row.label+'：'+row.value;}).join(' · ');
 document.getElementById('outcome').textContent='采集终态：'+end.status+' · '+(end.reason||'');
 document.getElementById('scope').textContent='时钟：'+(samples.length?Array.from(new Set(samples.map(function(s){return s.source_timestamp.clock_domain;}))).join(' / '):'无样本')+(d.hosted_target?' · 场景备注：'+(d.hosted_target.requested_scene_ref||'未填写'):'')+(d.public_notice?' · '+d.public_notice:'')+(meta.evidence_status?' · '+meta.evidence_status.reason:'');
 if(!samples.length)document.getElementById('empty').textContent='没有有效样本，无法绘图。'+((end.failure||{}).reason||end.reason||'');
 var model=window.PerfReportModel.fromSamples(samples,meta);
 window.PerfPlatformSummary.render(document.getElementById('quality'),samples);
 if(samples.length)window.PerfPlatformCards.render(document.getElementById('cards'),model.descriptors,model.points,model.origin,model.unit,model.changed,true,meta.session_id,meta.platform,false,d.network_observations,model.aggregates);
})().catch(function(error){document.getElementById('empty').textContent='离线报告加载失败：'+error.message;});
</script></body></html>'''
