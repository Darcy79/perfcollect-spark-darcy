import copy
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

from perfcollect.metrics.metric_registry import MetricRegistry, event_samples, validate_view
from platform_capture import BatchReceiver, read_events
from perfcollect.capture.platform_live import LiveBatchProjection
from perfcollect.reports.platform_export import export_model, render_platform_html, render_platform_csv


def registry():
    result = MetricRegistry()
    result.register('custom.latency', unit='ms', scope='process', source='synthetic',
                    semantic_status='synthetic_only', quality='synthetic',
                    label='自定义延迟', group='延迟', summary=('mean', 'max'))
    return result


class MetricRegistryTests(unittest.TestCase):
    def test_weighted_metric_keeps_weights_in_live_and_csv(self):
        reg = MetricRegistry()
        reg.register('custom.fps', unit='fps', scope='system', source='synthetic',
                     semantic_status='synthetic_only', quality='synthetic', label='帧率',
                     group='FPS', summary=('weighted_mean','sum'))
        samples = []
        for i, (value, weight) in enumerate(((60, 1), (120, 3))):
            metric = reg.metric('custom.fps', value)
            metric.update(aggregation={'weight':weight}, native_window={'duration_ns':weight})
            samples.append({'source_timestamp':{'value':i,'unit':'ns','clock_domain':'fixture'},
                            'metrics':{'custom.fps':metric}})
        live = LiveBatchProjection().accept(samples, 1)
        self.assertEqual([p['weights']['custom.fps'] for p in live['platform_series']], [1,3])
        self.assertEqual(live['platform_changed_metrics'], [])
        rows = [{'event':'meta','format':'perfcollect-platform-v1'},
                {'event':'sample_batch','payload':{'samples':samples}},
                {'event':'session_end','payload':{'status':'complete'}}]
        records = list(csv.DictReader(io.StringIO(render_platform_csv(rows).lstrip('\ufeff'))))
        self.assertEqual([r['aggregation_weight'] for r in records], ['1','3'])
        self.assertEqual(json.loads(records[1]['native_window']), {'duration_ns':3})

    def test_registered_metric_survives_durable_live_history_and_exports(self):
        fixture = Path(__file__).parents[1] / 'fixtures/harmony_adapter_synthetic.jsonl'
        events = list(read_events(fixture))
        reg = registry()
        live = LiveBatchProjection()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'capture.jsonl'
            receiver = BatchReceiver(path, events[0]['session_id'], 'harmonyos')
            try:
                for event in events:
                    for i, sample in enumerate(event_samples(event)):
                        sample['metrics'] = {'custom.latency': reg.metric('custom.latency', 0 if i == 0 else None)}
                    if event_samples(event):
                        rejected = copy.deepcopy(event)
                        rejected['payload']['samples'][0]['metrics']['custom.latency']['view']['color'] = 'invalid'
                        with self.assertRaises(ValueError): receiver.emit(rejected)
                    receiver.emit(event)
                    if event_samples(event):
                        status = live.accept(event_samples(event), 1)
            finally:
                receiver.close()
            before = path.read_bytes()
            rows = list(read_events(path))
            model = export_model(rows)
            self.assertEqual(model['samples'][0]['metrics']['custom.latency']['view'],
                             status['platform_latest']['custom.latency']['view'])
            self.assertEqual([p['values']['custom.latency'] for p in status['platform_series']], [0, None])
            from perfcollect.reports.platform_export import chart_report_rows
            plain = chart_report_rows(rows)
            compact = chart_report_rows(rows, compact=True)
            templates = compact[0].pop('chart_metric_templates')
            for row in compact:
                for sample in event_samples(row):
                    sample['metrics'] = {k: {**templates[index], **values}
                                         for k, (index, values) in sample['metrics'].items()}
            self.assertEqual(compact, plain)
            html = render_platform_html(rows)
            embedded = json.loads(html.split('<script id="report-data" type="application/json">', 1)[1].split('</script>', 1)[0])
            for packed, original in zip(embedded['samples'], model['samples'], strict=True):
                index, values = packed['metrics']['custom.latency']
                self.assertEqual({**embedded['metric_templates'][index], **values},
                                 original['metrics']['custom.latency'])
            self.assertIn('自定义延迟', html)
            # Large offline reports must unpack to exactly the same chart model.
            import base64
            import gzip
            from perfcollect.reports.platform_export import _platform_html
            large = dict(embedded, samples=embedded['samples'] * 200)
            packed_html = _platform_html(large.copy(), embedded['metric_templates'], None)
            data = packed_html.split('<script id="report-data" type="application/gzip">', 1)[1].split('</script>', 1)[0]
            self.assertEqual(json.loads(gzip.decompress(base64.b64decode(data))), large)
            records = list(csv.DictReader(io.StringIO(render_platform_csv(rows).lstrip('\ufeff'))))
            self.assertEqual([r['value'] for r in records], ['0', ''])
            self.assertEqual(records[0]['unit'], 'ms')
            self.assertEqual(records[0]['label'], '自定义延迟')
            self.assertEqual(path.read_bytes(), before)

    def test_registration_rejects_invalid_semantics_and_keeps_owned_copies(self):
        reg = registry()
        metric = reg.metric('custom.latency', 2)
        metric['view']['summary'].clear()
        self.assertEqual(reg.metric('custom.latency', 3)['view']['summary'], ['mean', 'max'])
        for value in (True, float('nan'), float('inf')):
            with self.assertRaises(ValueError): reg.metric('custom.latency', value)
        view = reg.metric('custom.latency', 0)['view']
        for change in ({'version': True}, {'summary': ['p95']}, {'color': 'url(evil)'}, {'label': ''}):
            with self.assertRaises(ValueError): validate_view({**view, **change})

    def test_view_changes_are_visible_and_unrelated_diagnostics_stay_out(self):
        reg = registry()
        sample = {'source_timestamp': {'value': 1, 'unit': 'ms', 'clock_domain': 'fixture'},
                  'metrics': {'custom.latency': reg.metric('custom.latency', 2)}}
        live = LiveBatchProjection()
        live.accept([sample], 1)
        changed = copy.deepcopy(sample)
        changed['source_timestamp']['value'] = 2
        changed['metrics']['custom.latency']['view']['label'] = 'Changed'
        self.assertEqual(live.accept([changed], 2)['platform_changed_metrics'], ['custom.latency'])
        self.assertEqual(event_samples({'event': 'diagnostic', 'payload': {'samples': [sample]}}), [])
        self.assertEqual(event_samples({'event': 'diagnostic', 'payload': {
            'kind': 'ios_temperature_point_v1', 'samples': [sample]}}), [sample])

    def test_export_escapes_labels_without_changing_numeric_values(self):
        metric = registry().metric('custom.latency', -2)
        metric['view']['label'] = '=HYPERLINK("bad")</script>'
        rows = [{'event': 'meta', 'format': 'perfcollect-platform-v1'},
                {'event': 'sample_batch', 'payload': {'samples': [{
                    'source_timestamp': {'value': 1, 'unit': 'ms'}, 'metrics': {'custom.latency': metric}}]}},
                {'event': 'session_end', 'payload': {'status': 'complete'}}]
        result = list(csv.DictReader(io.StringIO(render_platform_csv(rows).lstrip('\ufeff'))))[0]
        self.assertTrue(result['label'].startswith("'="))
        self.assertEqual(result['value'], '-2')
        self.assertNotIn(metric['view']['label'], render_platform_html(rows))
