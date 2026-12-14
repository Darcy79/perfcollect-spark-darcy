import json
from pathlib import Path
import tempfile
import unittest
from urllib.request import urlopen
from urllib.error import HTTPError

from perfcollect.reports.platform_export import chart_report_rows, export_model, render_platform_html
from perfcollect.workbench.web import WebServer


def report():
    return [{'event':'meta','format':'perfcollect-platform-v1','platform':'harmonyos','session_id':'fixture','execution':'synthetic'},
            {'event':'session_end','payload':{'status':'failed','reason':'target mismatch'}}]


class PlatformExportTests(unittest.TestCase):
    def test_ios_temperature_is_plotted_without_inflating_primary_count(self):
        rows = report()
        rows[0]['platform'] = 'ios'
        rows[1:1] = [
            {'event':'sample_batch', 'payload':{'samples':[{}, {}]}},
            {'event':'diagnostic', 'payload':{'kind':'ios_temperature_point_v1','samples':[{}]}},
        ]
        model = export_model(rows)
        self.assertEqual((model['sample_count'], len(model['samples'])), (2, 3))

    def test_legacy_game_frame_jank_reuses_evidence_across_chart_and_exports(self):
        import csv
        import io
        from perfcollect.reports.platform_export import render_platform_csv, render_report_csv
        jank, big = 'jank.game_frame_intervals', 'jank.game_frame_intervals_big'
        sample = {'sample_id':'game', 'source_timestamp':{'unit':'ms','value':2000},
                  'metrics':{'fps':{'value':12,'source':'RenderService.wagame_buffer','scope':'game_render_layer','unit':'fps'}},
                  'frame_intervals_ns':[10_000_000, 100_000_000, 300_000_000],
                  'frame_interval_observation':{'source':'RenderService.wagame_buffer.presentTime','scope':'game_render_layer',
                      'source_timestamp':{'unit':'ns','value':2_000_000_000,'clock_domain':'RenderService_present'},
                      'window_end_host_monotonic_ns':3_000_000_000,'window_duration_ns':1_000_000_000}}
        rows = report()
        rows.insert(1, {'event':'sample_batch','payload':{'samples':[sample]}})
        values = chart_report_rows(rows)[1]['payload']['samples'][0]['metrics']
        self.assertEqual([values[k]['value'] for k in (jank,big)], [2,1])
        long_form = {r['metric']:r['value'] for r in csv.DictReader(io.StringIO(render_platform_csv(rows).lstrip('\ufeff')))}
        self.assertEqual((long_form[jank],long_form[big]), ('2','1'))
        self.assertIn(jank, render_report_csv(rows))
        self.assertEqual(set(sample['metrics']), {'fps'})
        sample['metrics'][jank] = {**values[jank], 'value':None, 'reason':'recorded_gap'}
        partial = chart_report_rows(rows)[1]['payload']['samples'][0]['metrics']
        self.assertIsNone(partial[jank]['value'])
        self.assertEqual(partial[big]['value'], 1)

    def test_chart_projection_preserves_frames_and_attribution_without_native_dump(self):
        old = {'value':[100,200], 'raw':'100;;200', 'source':'SP_daemon.fpsJitters', 'unit':'ns'}
        metric = {'value':None, 'unit':'fps', 'reason_code':'waiting_for_window',
                  'source':'RenderService.wagame_buffer', 'native_observation':{'large':'evidence'}}
        sample = {'source_timestamp':{'value':1,'unit':'ms'}, 'observation_mode':'metric_update',
                  'target':{'app_id':'app','recording_process_instance':'instance','native':{'raw':'evidence'}},
                  'metrics':{'fps':metric,'frame_intervals_ns':old}, 'native':'evidence',
                  'payload':{'frame_intervals_ns':[300]}, 'metric_timing':{'raw':'evidence'}}
        rows = report()
        rows.insert(1, {'event':'sample_batch','payload':{'samples':[sample],'raw_evidence':'evidence'}})
        projected = chart_report_rows(iter(rows))
        point = projected[1]['payload']['samples'][0]
        self.assertEqual(point['frame_intervals_ns'], [300])
        self.assertEqual(point['metrics']['frame_intervals_ns'], old)
        self.assertEqual(point['metrics']['fps']['reason_code'], 'waiting_for_window')
        self.assertEqual(point['target'], {'app_id':'app','recording_process_instance':'instance'})
        self.assertNotIn('evidence', json.dumps(projected))
        self.assertEqual(sample['native'], 'evidence')

    def test_compact_metrics_follow_projection_even_on_source_change(self):
        rows = report()
        samples = []
        for source in ('SP_daemon.fpsJitters', 'other', 'SP_daemon.fpsJitters'):
            samples.append({'source_timestamp':{'value':len(samples),'unit':'ms'},'metrics':{
                'frame_intervals_ns':{'value':[10,20], 'raw':'10;;20', 'source':source},
                'some':{'value':0, 'aggregation':{'count':1}, 'raw':'native', 'native_observation':'native',
                        'scope':'process', 'source':source, 'sampling':{'requested_interval_ms':2000}}}})
        rows.insert(1, {'event':'sample_batch','payload':{'samples':samples}})
        compact = chart_report_rows(rows, compact=True)
        templates = compact[0]['chart_metric_templates']
        projected = chart_report_rows(rows)[1]['payload']['samples']
        for src, packed in zip(projected, compact[1]['payload']['samples'], strict=True):
            metrics = {key:{**templates[index], **values} for key, (index,values) in packed['metrics'].items()}
            self.assertEqual(metrics, src['metrics'])
        self.assertNotIn('native', json.dumps(compact))

    def test_streamed_ios_matches_compact_reader_with_late_cpu_and_temperature(self):
        from platform_capture import (encoded, storage_record, STORAGE_ENCODING, IOS_CONTINUOUS_PROFILE,
                                      read_report_rows, read_events)
        from perfcollect.reports.platform_export import history_chart_body
        import hashlib
        rows = report()
        rows[0].update(platform='ios', storage_encoding=STORAGE_ENCODING,
                       event_capacity_profile=IOS_CONTINUOUS_PROFILE, device_info={'fields':{}})
        def point(t, key, **metric):
            return {'sample_id':str(t), 'source_timestamp':{'value':t,'unit':'ms'},
                    'metrics':{key:{'value':10, **metric}}, 'native':'x'*900}
        cpu = point(2000, 'cpu.process_percent_of_device_capacity',
                    cpu_count=6, cpu_count_source='pymobiledevice3.sysmontap.CPUCount')
        rows[1:1] = [
            {'event':'session_info','payload':{'capture_mode':'app_recording'}},
            {'event':'sample_batch','payload':{'samples':[point(0, 'fps')]}},
            {'event':'diagnostic','payload':{'kind':'ios_temperature_point_v1',
                                             'samples':[point(1000, 'temperature.battery_c')]}},
            {'event':'sample_batch','payload':{'samples':[cpu]}},
        ]
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / 'capture.jsonl'
            for selected, expected_end in ((rows[:-1], False), (rows, True)):
                data = b''.join(storage_record(row, encoded(row)) + b'\n' for row in selected)
                self.assertIn(b'compressed_event', data)
                p.write_bytes(data)
                digest = hashlib.sha256()
                body, complete = history_chart_body(read_events(p, digest=digest))
                self.assertEqual(digest.digest(), hashlib.sha256(data).digest())
                self.assertEqual(complete, expected_end)
                result = json.loads(body)
                self.assertEqual(result, read_report_rows(p, verify_evidence=False, chart_view='compact'))
                self.assertEqual(result[0]['device_info']['cpu_count'], 6)
                if complete:
                    self.assertEqual(export_model(result)['sample_count'], 2)
                else:
                    with self.assertRaisesRegex(ValueError, '尚未收尾'):
                        export_model(result)
                self.assertEqual(result[3]['payload']['kind'], 'ios_temperature_point_v1')
            p.write_bytes(data[:-1])
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                history_chart_body(read_events(p))
        history_chart_body(iter(rows))
        self.assertEqual(rows[0]['device_info'], {'fields':{}})

    def test_history_cache_follows_finished_report_content(self):
        from unittest.mock import patch
        from perfcollect.history.history_chart_cache import lookup, publish, report_key
        with tempfile.TemporaryDirectory() as root, patch('perfcollect.history.history_chart_cache.tempfile.gettempdir', return_value=root):
            path = Path(root) / 'capture.jsonl'
            path.write_bytes(b'first')
            first = report_key(path)
            rows = report()
            publish(first, rows[:-1])
            self.assertIsNone(lookup(first))
            payload = publish(first, rows)
            self.assertEqual(json.loads(payload), rows)
            self.assertEqual(lookup(first), payload)
            from perfcollect.reports.platform_export import history_chart_body
            from perfcollect.storage.platform_evidence import pending_chart_verification
            rows.insert(1, {'event':'session_info','payload':{'capture_mode':'app_recording'}})
            for events, completed in ((rows, True), (rows[:-1], False)):
                stream_body, terminal = history_chart_body(iter(events))
                expected = chart_report_rows(events, compact=True)
                expected[0]['evidence_status'] = pending_chart_verification()
                self.assertEqual(json.loads(stream_body), expected)
                self.assertEqual(terminal, completed)
            path.write_bytes(b'later')
            self.assertIsNone(lookup(report_key(path)))
            with patch('perfcollect.history.history_chart_cache.MAX_CACHE', 1):
                publish(report_key(path), rows)
            self.assertIsNone(lookup(first))

    def test_live_export_waits_for_durable_end_and_preserves_late_scope(self):
        from perfcollect.reports.platform_export import RecordingExport, render_platform_csv
        from unittest.mock import patch
        rows = report()
        first = {'source_timestamp': {'value': 1, 'unit': 'ms'}, 'metrics': {'cpu': {'value': 12}}}
        second = {'source_timestamp': {'value': 2, 'unit': 'ms'},
                  'metrics': {'cpu': {'value': None, 'scope_reason': 'unknown'}}}
        rows.insert(1, {'event':'diagnostic','payload':{'context':'x' * (140 * 1024)}})
        for i, sample in enumerate((first, second), 2):
            rows.insert(i, {'event':'sample_batch','payload':{'samples':[sample]}})
        with tempfile.TemporaryDirectory() as root, patch('perfcollect.history.history_chart_cache.MIN_REPORT', 1), patch('perfcollect.history.history_chart_cache.publish'):
            path = Path(root) / 'capture.jsonl'
            for completed in (False, True):
                job = RecordingExport(path)
                with path.open('wb') as fp:
                    for row in rows:
                        fp.write(json.dumps(row).encode() + b'\n')
                        fp.flush()
                        job.advance(fp.tell())
                self.assertFalse(path.with_suffix('.csv').exists())
                job.finish(completed)
                self.assertEqual(path.with_suffix('.html').is_file(), completed)
                self.assertEqual(path.with_suffix('.csv').is_file(), completed)
            import csv
            from perfcollect.reports.platform_export import render_report_csv
            sheet = path.with_suffix('.csv').read_text('utf-8-sig').splitlines()
            header, point, missing = list(csv.reader(sheet))
            self.assertTrue(header[-1].startswith('cpu |'))
            self.assertEqual(point[1:], ['1', 'ms', '', '12'])
            self.assertEqual(missing[1:], ['2', 'ms', '', ''])
            self.assertEqual(path.with_suffix('.csv').read_bytes(), render_report_csv(rows).encode('utf-8'))
            self.assertIn('unknown', render_platform_csv(rows))
            second['metrics']['cpu'].update(value=0, scope='device', unit='%')
            second['metrics']['late'] = {'value': '=unsafe'}
            wide = list(csv.reader(render_report_csv(rows).lstrip('\ufeff').splitlines()))
            self.assertEqual(wide[1][4:], ['12', '', ''])
            self.assertEqual(wide[2][4:], ['', '0', "'=unsafe"])
            self.assertIn('device', wide[0][5])
            from platform_capture import IOS_CONTINUOUS_PROFILE
            from perfcollect.reports.platform_export import ensure_report_exports
            rows[0].update(platform='ios', event_capacity_profile=IOS_CONTINUOUS_PROFILE)
            for source, sample in [('sysmon', first), ('network', second)]:
                sample.update(observation_source=source, observation_mode='metric_update')
            ios_path = Path(root) / 'ios.jsonl'
            ios_path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
            ensure_report_exports(ios_path)
            csv_bytes = ios_path.with_suffix('.csv').read_bytes()
            self.assertEqual(csv_bytes, render_report_csv(rows).encode('utf-8'))
            header, point, later = list(csv.reader(csv_bytes.decode('utf-8-sig').splitlines()))
            self.assertEqual(header[4:6], ['observation_source', 'observation_mode'])
            self.assertEqual(point[4:], ['sysmon', 'metric_update', '12', '', ''])
            self.assertEqual(later[4:], ['network', 'metric_update', '', '0', "'=unsafe"])
            self.assertIn('unknown', render_platform_csv(rows))
            rows[0].pop('event_capacity_profile')
            self.assertEqual(render_report_csv(rows), render_platform_csv(rows))

    def test_unfinished_and_android_legacy_are_not_mislabeled(self):
        with self.assertRaisesRegex(ValueError,'尚未收尾'):export_model(report()[:1])
        with self.assertRaisesRegex(ValueError,'仅支持'):export_model([{'event':'meta'}])

    def test_failure_and_untrusted_text_are_preserved_without_script_injection(self):
        rows=report();attack='</script><script>window.injected=true</script>'
        rows[0]['device_info']={'model':attack}
        rows.insert(1,{'event':'diagnostic','payload':{'raw_evidence':'MUST_NOT_EMBED_RAW'}})
        html=render_platform_html(rows)
        self.assertNotIn(attack,html)
        self.assertIn('window.PerfMetricContract=',html)
        self.assertIn('window.PerfChartViewport=',html)
        self.assertIn('window.PerfReportModel=',html)
        self.assertNotIn('MUST_NOT_EMBED_RAW',html)
        self.assertIn('target mismatch',html)
        self.assertIn('PerfPlatformCards.render',html)
        self.assertIn('PerfPlatformSummary.render',html)
        self.assertIn('\\u003c/script',html)

        # Only the admitted auxiliary observations belong in the offline charts;
        # the diagnostic's raw payload must not leak into the exported page.
        point={'source_timestamp':{'value':1,'unit':'ns','clock_domain':'host.perf_counter'},
               'metrics':{'temperature.battery_c':{'value':32.5,'unit':'c'}}}
        rows.insert(1,{'event':'diagnostic','payload':{'kind':'ios_temperature_point_v1',
                     'samples':[point],'observation':{'private_raw':'MUST_NOT_EMBED_RAW'}}})
        self.assertEqual(export_model(rows)['samples'],[point])
        html=render_platform_html(rows)
        self.assertIn('temperature.battery_c',html)
        self.assertNotIn('MUST_NOT_EMBED_RAW',html)
        network = [dict(state=state, availability='supported', observed_host_perf_ns=stamp)
                   for stamp,state in ((1,'wifi'),(2,'cellular'),(3,'wifi'))]
        rows.extend({'event':'diagnostic','payload':{'kind':'ios_network_state_v1','observation':item}}
                    for item in network)
        self.assertEqual(export_model(rows)['network_observations'],network)
        self.assertIn('cellular',render_platform_html(rows))

    def test_http_export_is_read_only_and_uses_report_path_validation(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'fixture.jsonl';content=''.join(json.dumps(r)+'\n' for r in report())
            path.write_text(content,encoding='utf-8')
            server=WebServer(port=0,output_dir=root);port=server.start()
            try:
                with urlopen(f'http://127.0.0.1:{port}/api/platform-html?name=fixture.jsonl') as response:
                    self.assertIn('text/html',response.headers['Content-Type'])
                    self.assertIn(b'target mismatch',response.read())
                with self.assertRaises(HTTPError) as error:
                    urlopen(f'http://127.0.0.1:{port}/api/platform-html?name=../outside.jsonl')
                with error.exception as response:
                    self.assertEqual(response.code,400)
                with urlopen(f'http://127.0.0.1:{port}/api/platform-csv?name=fixture.jsonl') as response:
                    self.assertIn('text/csv',response.headers['Content-Type'])
                    self.assertIn('clock_domain',response.read().decode('utf-8-sig'))
                with self.assertRaises(HTTPError) as error:
                    urlopen(f'http://127.0.0.1:{port}/api/platform-csv?name=../outside.jsonl')
                with error.exception as response:
                    self.assertEqual(response.code,400)
                self.assertEqual(path.read_text(encoding='utf-8'),content)
                self.assertEqual(len(list(Path(root).iterdir())),1)
            finally:server.stop()
