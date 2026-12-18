# -*- coding: utf-8 -*-
"""WebServer 真实 HTTP/SSE 端到端回归（仅本机随机端口）。"""

import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from android_web_services import attach_android_services
from perfcollect.workbench.web import RING_SIZE, WebServer, WEB_DIR, report_run_id  # noqa: E402
from perfcollect.storage.run_lock import CaptureRunLock  # noqa: E402


class TestWebHttp(unittest.TestCase):
    def test_android_network_totals_cover_the_session_history_and_export(self):
        from pathlib import Path
        from export_report import export_html, script_safe_json

        def point(seq, rx, tx, *, error=None, reused=False, target="game"):
            net = {"scope": "device", "rx_kbps": rx, "tx_kbps": tx}
            if error:
                net["error"] = error
            return {"target": target, "t_ms": seq * 1000, "net": net,
                    "metric_meta": {"net": {"seq": seq, "sampled_at_ms": seq * 1000, "is_reused": reused}}}

        header = {"event": "meta", "platform": "android", "schema_version": 3,
                  "frame_interval_mode": "surfaceflinger_observed"}
        rows = [header, point(1, None, None), point(2, 1, 2), point(2, 1, 2, reused=True),
                point(3, None, 3, error="counter_reset"), point(5, 999, 999),
                point(6, 0, None), point(7, None, None, error="read_fail"), point(8, 999, 999),
                {"event": "target_switch", "to": "other"}, point(9, 999, 999, target="other"),
                point(10, 2, 1, target="other")]
        expected = {"up": 6144.0, "down": 3072.0}
        with patch("web.RING_SIZE", 1):
            for row in rows[1:]:
                if row.get("event") == "target_switch":
                    self.server.clear_latest()
                else:
                    self.server.add_sample(dict(row))
        self.assertEqual(len(self.server.latest), 1)
        for _ in range(2):
            self.assertEqual(self.request_json("GET", "/api/status")[1]["android_network_totals"], expected)

        name, filename = self.make_timestamp_run("20261204_160208", "android/20261204_160208")
        report = Path(filename)
        def history():
            return self.request_json("GET", "/api/report?" + urlencode({
                "name": name, "view": "charts", "compact": 1}))[1]
        report.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        with patch("perfcollect.history.history_chart_cache.MIN_REPORT", 0):
            self.assertEqual(history()[0]["android_network_totals"], expected)
            self.assertEqual(history()[0]["android_network_totals"], expected)
        self.assertNotIn("android_network_totals", self.request_json("GET", "/api/report?" + urlencode({"name":name}))[1][0])
        exported = report.with_suffix(".html")
        export_html(rows, str(exported))
        html = exported.read_text(encoding="utf-8")
        self.assertIn("networkTotals:" + script_safe_json(expected), html)
        self.assertIn("window.PerfMetricContract=", html)
        self.assertIn("window.PerfChartViewport=", html)
        self.assertIn("window.PerfReportModel=", html)
        self.server.set_status(phase="initializing")
        self.assertNotIn("android_network_totals", self.request_json("GET", "/api/status")[1])
        report.write_text(json.dumps(header) + '\n{"t_ms":0,"net":{"rx_kbps":1,"tx_kbps":2}}\n',
                          encoding="utf-8")
        self.assertNotIn("android_network_totals", history()[0])

    def test_favorite_follows_rename_and_delete_without_changing_report(self):
        from pathlib import Path
        name, filename = self.make_timestamp_run("20261201_093657", "harmonyos/20261201_093657")
        report = Path(filename)
        before = report.read_bytes(), report.stat().st_mtime_ns

        def favorite(target, value):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                body = json.dumps({"file": target, "favorite": value})
                conn.request("POST", "/api/report-favorite", body, {"Content-Type": "application/json"})
                response = conn.getresponse()
                return response.status, json.load(response)
            finally:
                conn.close()

        self.assertFalse(self.request_json("GET", "/api/runs")[1][0]["favorite"])
        for state in (True, True, False, False, True):
            self.assertEqual(favorite(name, state), (200, {"ok": True, "favorite": state}))
            self.assertEqual(self.request_json("GET", "/api/runs")[1][0]["favorite"], state)
        self.assertEqual((report.read_bytes(), report.stat().st_mtime_ns), before)
        for target, value in ((name, 1), ("../old.jsonl", True), ("a.samples.jsonl", True), ("a\x00.jsonl", True)):
            self.assertEqual(favorite(target, value)[0], 400)
        self.assertEqual(favorite("missing.jsonl", True)[0], 404)
        _, renamed = self.rename_run(name, "团竞")
        self.assertTrue(self.request_json("GET", "/api/runs")[1][0]["favorite"])
        url = "/api/delete-report?" + urlencode({"name": renamed["name"]})
        self.assertEqual(self.request_json("POST", url)[0], 200)
        self.assertFalse((Path(self.tempdir.name) / renamed["name"]).parent.exists())

    def test_harmony_history_refresh_reuses_versioned_projection(self):
        from fixtures.owned_evidence_fixture import write_owned_report
        import perfcollect.reports.platform_export as platform_export
        report, _ = write_owned_report(os.path.join(self.tempdir.name, "history-case"))
        url = "/api/report?" + urlencode({"name": "history-case/" + os.path.basename(report),
                                           "view": "charts", "compact": "1"})
        with patch("perfcollect.history.history_chart_cache.MIN_REPORT", 1), patch(
                "perfcollect.history.history_chart_cache.tempfile.gettempdir", return_value=self.tempdir.name), patch(
                "perfcollect.reports.platform_export.history_chart_body", wraps=platform_export.history_chart_body) as build:
            first = self.request_json("GET", url)
            self.assertIsInstance(first[1], list)
            self.assertEqual(self.request_json("GET", url), first)
            self.assertEqual(build.call_count, 1)

    def test_history_projection_tracks_nominal_ram_without_rewriting_capture(self):
        from pathlib import Path
        from perfcollect.history.history_chart_cache import report_key
        from fixtures.owned_evidence_fixture import write_owned_report
        import perfcollect.reports.platform_export as platform_export
        path, _ = write_owned_report(Path(self.tempdir.name) / "ram-case")
        path = Path(path)
        head, rest = path.read_bytes().split(b"\n", 1)
        meta = dict(json.loads(head), device_info={"model": "test-model"})
        path.write_bytes(json.dumps(meta).encode() + b"\n" + rest)
        original = report_key(path)
        url = "/api/report?" + urlencode({"name": "ram-case/" + path.name, "view": "charts", "compact": "1"})
        catalogue = {}
        with patch("perfcollect.history.history_chart_cache.MIN_REPORT", 1), patch(
                "perfcollect.history.history_chart_cache.tempfile.gettempdir", return_value=self.tempdir.name), patch(
                "perfcollect.devices.device_specs._read", return_value=catalogue), patch(
                "perfcollect.reports.platform_export.history_chart_body", wraps=platform_export.history_chart_body) as build:
            for size in (None, 12, 12, 16, None):
                catalogue["report:" + meta["session_id"]] = {
                    "model": "test-model", "ram_gb": size, "source": "confirmed"}
                status, rows = self.request_json("GET", url)
                self.assertEqual(status, 200)
                self.assertEqual(rows[0]["device_info"].get("ram_nominal_gb"), size)
                self.assertEqual(report_key(path), original)
            self.assertEqual(build.call_count, 3)

    def test_prepared_zip_download_consumes_verified_file_once(self):
        name, _ = self.make_timestamp_run("20261201_101010")
        query = urlencode({"name": name})
        from perfcollect.reports.report_zip import build_report_zip
        with patch("web.build_report_zip", wraps=build_report_zip) as build:
            code, prepared = self.request_json("POST", "/api/prepare-zip?" + query)
            self.assertEqual(code, 200, prepared)
            path = "/api/zip?token=" + prepared["token"]
            code, mime, data = self.request("GET", path)
            self.assertEqual((code, mime), (200, "application/zip"))
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                self.assertEqual(archive.namelist(), [name])
                self.assertIsNone(archive.testzip())
            self.assertEqual(self.request("GET", path)[0], 410)
            self.assertEqual(build.call_count, 1)
        with patch("web.build_report_zip", side_effect=ValueError("测试校验失败")):
            code, result = self.request_json("POST", "/api/prepare-zip?" + query)
            self.assertEqual(code, 500)
            self.assertFalse(result["ok"])
            self.assertNotIn("token", result)
        self.assertEqual(self.request_json("POST", "/api/prepare-zip?name=../x.jsonl")[0], 400)

    def test_delete_report_uses_session_ownership_and_protects_active_runs(self):
        from pathlib import Path
        root = Path(self.tempdir.name)
        stamp = "20261201_135811"
        for platform in ("android", "ios", "harmonyos"):
            folder = root / platform / ("对局_" + stamp)
            folder.mkdir(parents=True)
            report = folder / ("perfcollect_" + stamp + ".jsonl")
            report.write_text("{}\n", encoding="utf8")
            (folder / "_details").mkdir()
            (folder / "_details" / "sample.bin").write_bytes(b"sample")
            name = report.relative_to(root).as_posix()
            url = "/api/delete-report?" + urlencode({"name": name})
            self.server.set_status(report_name=name, running=False, phase="saving")
            self.assertEqual(self.request_json("POST", url)[0], 409)
            self.server.set_status(phase="stopped")
            self.assertEqual(self.request_json("POST", url), (200, {"ok": True}))
            self.assertFalse(folder.exists())
            self.assertTrue(folder.parent.is_dir())

        for filename in ("old.jsonl", "old.html", "keep.jsonl", "keep.html"):
            (root / filename).write_text("{}")
        self.assertEqual(self.request_json("POST", "/api/delete-report?name=old.jsonl")[0], 200)
        self.assertFalse((root / "old.html").exists())
        self.assertTrue((root / "keep.jsonl").exists())
        self.assertTrue((root / "keep.html").exists())
        self.assertEqual(self.request_json("POST", "/api/delete-report?name=../keep.jsonl")[0], 400)

    def test_android_chart_bytes_accounted_and_released_on_rename_and_delete(self):
        from pathlib import Path
        name, filename = self.make_timestamp_run('20261214_110000', 'android/20261214_110000')
        meta = {'event':'meta', 'schema_version':3, 'platform':'android',
                'frame_interval_mode':'surfaceflinger_observed'}
        rows = [meta, {'t_ms':0, 'sample':'测试'}]
        Path(filename).write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        cache = self.server._report_cache
        def fetch_bytes(report):
            query = urlencode({'name':report,'view':'charts','compact':'1'})
            status, _, body = self.request('GET', '/api/report?' + query)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), rows)
            return sys.getsizeof(body)
        with patch('perfcollect.history.history_chart_cache.MIN_REPORT', 1):
            size = fetch_bytes(name)
            self.assertEqual((cache.bytes_used, cache.points), (size, len(rows)))
            status, info = self.rename_run(name, '新名称')
            self.assertEqual(status, 200)
            self.assertEqual((cache.bytes_used, cache.points), (0, 0))
            name = info['name']
            cache.max_bytes = size - 1
            self.assertEqual(fetch_bytes(name), size)
            self.assertEqual(cache.bytes_used, 0)
            cache.max_bytes = size
            self.assertEqual(fetch_bytes(name), size)
            self.assertEqual(cache.bytes_used, size)
            self.assertEqual(self.request_json('POST', '/api/delete-report?' + urlencode({'name':name}))[0], 200)
            self.assertEqual((cache.bytes_used, cache.points), (0, 0))

    def test_raw_cache_counts_nested_content_and_bypasses_large_documents(self):
        from pathlib import Path
        name, filename = self.make_timestamp_run('20261214_110500')
        url = '/api/report?' + urlencode({'name':name})
        cache = self.server._report_cache
        for length in (512, 300000):
            row = {'extra':[{'description':'x'*length}]}
            Path(filename).write_text(json.dumps(row) + '\n', encoding='utf-8')
            self.assertEqual(self.request_json('GET', url), (200,[row]))
            if length < 1024:
                self.assertGreater(cache.bytes_used, sys.getsizeof(row) + length)
            else:
                self.assertEqual((cache.bytes_used, cache.points), (0,0))

    def test_compact_history_reuses_only_self_contained_legacy_rows(self):
        from pathlib import Path
        from platform_capture import read_report_rows
        meta = {'event': 'meta', 'platform': 'android', 'schema_version': 3,
                'frame_interval_mode': 'surfaceflinger_observed'}
        path = Path(self.tempdir.name) / 'run.jsonl'
        sample = {'t_ms': 0, 'frame_intervals_ns': [16666667]}
        url = '/api/report?view=charts&compact=1&name=run.jsonl'
        with patch('perfcollect.history.history_chart_cache.MIN_REPORT', 1), patch(
                'platform_capture.read_report_rows', wraps=read_report_rows) as read:
            for expected_reads in (1, 2):
                path.write_text(json.dumps(meta) + '\n' + json.dumps(sample) + '\n', encoding='utf-8')
                read.reset_mock()
                for _ in range(2):
                    self.assertEqual(self.request_json('GET', url), (200, [meta, sample]))
                self.assertEqual(read.call_count, expected_reads)
                meta.pop('frame_interval_mode', None)

    def test_platform_series_deltas_recover_from_missed_and_expired_cursors(self):
        from perfcollect.capture.platform_live import LiveBatchProjection
        live = LiveBatchProjection(3)
        self.server.set_status(platform='ios', capture_format='perfcollect-platform-v1',
                               report_name='a', run_id='a')
        def publish(*times):
            samples = [{'observation_source': 'sysmon', 'source_timestamp': {'unit':'ms','value':t},
                        'metrics': {'cpu': {'value': None if t == 2 else t, 'unit': '%', 'reason_code':'reset'},
                                    'other': {'value': None, 'unit': '%', 'reason':'other_gap'}}} for t in times]
            self.server.set_status(**live.accept(samples, 0, readonly_status=True))
        def fetch(cursor=''):
            return self.request_json('GET', '/api/status?series_since=' + cursor)[1]
        publish(5, 2)
        base = fetch()
        self.assertIsNone(base['platform_series_base'])
        self.assertEqual([p['time'] for p in base['platform_series_arrivals']], [5, 2])
        self.assertIsNone(base['platform_series_arrivals'][1]['values']['cpu'])
        self.assertEqual(base['platform_series_arrivals'][1]['missingReasons'],
                         {'cpu':'reset', 'other':'other_gap'})
        filtered = self.request_json('GET', '/api/status?live_metric=cpu')[1]['platform_series']
        self.assertEqual(next(p for p in filtered if p['time']==2)['missingReasons'], {'cpu':'reset'})
        self.assertNotIn('platform_series', base)
        _, legacy = self.request_json('GET', '/api/status')
        self.assertEqual([p['time'] for p in legacy['platform_series']], [2, 5])
        self.assertNotIn('_series_window', legacy)
        cursor = base['platform_series_cursor']
        self.assertEqual(fetch(cursor)['platform_series_arrivals'], [])
        publish(2)
        publish(1)
        self.assertEqual(fetch(cursor)['platform_series_base'], cursor)
        self.assertEqual([p['time'] for p in fetch(cursor)['platform_series_arrivals']], [2, 1])
        publish(6, 7)
        restored = fetch(cursor)
        self.assertIsNone(restored['platform_series_base'])
        self.assertEqual([p['time'] for p in restored['platform_series_arrivals']], [1, 6, 7])
        self.assertEqual(restored['platform_session_aggregates']['cpu']['count'], 4)
        self.server.set_status(report_name='b', run_id='b')
        publish(8)
        self.assertIsNone(fetch(restored['platform_series_cursor'])['platform_series_base'])
        # JS cannot reliably sort large neighboring int64 timestamps from different sources.
        publish(2**53+1, 2**53)
        self.assertIn('platform_series', fetch())

    def test_android_session_jank_survives_display_ring_and_resets_for_new_target(self):
        with patch('web.RING_SIZE', 1):
            for count in (2, 0, 3):
                self.server.add_sample({'t_ms': count, 'fps_window_summary': {'jank_count': count, 'jank_total': 10}})
            self.server.add_sample({'t_ms': 4, 'fps_window_summary': {'jank_count': None}})
        code, body = self.request_json('GET', '/api/status')
        self.assertEqual(code, 200)
        self.assertEqual(body['android_session_jank'], {'count': 5, 'total': 30})
        self.assertEqual(len(self.server.latest), 1)
        self.server.clear_latest()
        self.assertNotIn('android_session_jank', self.server.status)

    def test_unfiltered_status_keeps_all_sources_beyond_the_metric_filter_limit(self):
        objects={f'fps.object_{i:012x}':60 for i in range(64)}
        points=[{'time':1,'values':objects,'observation_mode':'metric_update','observation_source':'app_frames'},
            {'time':2,'values':{'cpu.process_percent_of_core':127.5,'memory.phys_footprint_bytes':1048576},
             'observation_mode':'metric_update','observation_source':'sysmon'},
            {'time':3,'values':{'network.process_rx_bytes':0},'observation_mode':'metric_update','observation_source':'network'},
            {'time':4,'values':{'gpu.device_utilization':None},'observation_mode':'metric_update','observation_source':'graphics'}]
        self.server.set_status(platform_series=points)
        code,body=self.request_json('GET','/api/status')
        self.assertEqual(code,200)
        self.assertEqual(body['platform_series'],points)
        self.assertNotIn('platform_series_metric',body)
        self.assertEqual(self.server.status['platform_series'],points)

    def test_live_series_cursor_reuses_only_the_current_complete_window(self):
        url = '/api/status?series_cursor='
        first = [{'time': 1, 'values': {'cpu': 3}}]
        second = [{'time': 2, 'values': {'cpu': 7}}]
        self.server.set_status(platform='ios', capture_format='perfcollect-platform-v1',
                               report_name='run-a', platform_series=first, platform_batches=1)
        _, initial = self.request_json('GET', url)
        cursor = initial['platform_series_cursor']
        self.assertEqual(initial['platform_series'], first)

        self.server.set_status(phase='saving', running=False)
        _, unchanged = self.request_json('GET', url + cursor)
        self.assertNotIn('platform_series', unchanged)
        self.assertEqual((unchanged['platform_series_cursor'], unchanged['phase'], unchanged['running']),
                         (cursor, 'saving', False))
        _, reconnect = self.request_json('GET', url)
        self.assertEqual(reconnect, dict(unchanged, platform_series=first))
        _, legacy = self.request_json('GET', '/api/status')
        self.assertEqual(legacy['platform_series'], first)
        self.assertNotIn('platform_series_cursor', legacy)
        _, filtered = self.request_json('GET', url + cursor + '&live_metric=cpu')
        self.assertEqual(filtered['platform_series'], first)
        self.assertNotIn('platform_series_cursor', filtered)

        # Counts can stay equal while the published window is replaced.
        self.server.set_status(platform_series=second)
        _, replaced = self.request_json('GET', url + cursor)
        self.assertEqual(replaced['platform_series'], second)
        self.assertNotEqual(replaced['platform_series_cursor'], cursor)
        self.server.set_status(report_name='run-b', platform_series=[], platform_batches=0)
        _, cleared = self.request_json('GET', url + replaced['platform_series_cursor'])
        self.assertEqual((cleared['report_name'], cleared['platform_series']), ('run-b', []))
        self.server.set_status(run_id='another-run')
        _, renamed = self.request_json('GET', url + cleared['platform_series_cursor'])
        self.assertEqual(renamed['platform_series'], [])
        self.assertNotEqual(renamed['platform_series_cursor'], cleared['platform_series_cursor'])

    def test_live_series_cursor_and_control_fields_share_one_snapshot(self):
        self.server.set_status(platform='ios', capture_format='perfcollect-platform-v1',
                               report_name='run-a', platform_series=[0], platform_batches=0)
        stopped = threading.Event()

        def publish():
            for batch in range(1, 100):
                if stopped.wait(.001):
                    break
                self.server.set_status(platform_batches=batch, platform_series=[batch])

        writer = threading.Thread(target=publish)
        writer.start()
        cursor = ''
        window = None
        try:
            for _ in range(20):
                _, state = self.request_json('GET', '/api/status?series_cursor=' + cursor)
                if 'platform_series' in state:
                    window = state['platform_series']
                else:
                    self.assertEqual(state['platform_series_cursor'], cursor)
                self.assertEqual(window, [state['platform_batches']])
                cursor = state['platform_series_cursor']
        finally:
            stopped.set()
            writer.join()

    def test_ios_fps_raw_archive_is_not_listed_as_separate_reports(self):
        from pathlib import Path
        root=Path(self.tempdir.name)
        report=root/'ios'/'run'/'perfcollect_20261104_134957.jsonl'
        report.parent.mkdir(parents=True)
        report.write_text('{"fps":60}\n',encoding='utf8')
        raw=report.parent/'ios-fps-native'/'source'/'activity-long'/'selected-events.jsonl'
        raw.parent.mkdir(parents=True)
        raw.write_text('{"event":"raw"}\n',encoding='utf8')
        segmented=report.parent/'ios-continuous'/'source'/'continuous'/'segments'/'sysmon'/'000000'/'projections.jsonl'
        segmented.parent.mkdir(parents=True)
        segmented.write_text('{"event":"raw"}\n',encoding='utf8')
        preparation=root/'_preparation'/'ios'/'snapshot'/'source'/'preparation-sysmon.jsonl'
        preparation.parent.mkdir(parents=True)
        preparation.write_text('{"event":"raw"}\n',encoding='utf8')
        code,body=self.request_json('GET','/api/runs')
        self.assertEqual(code,200)
        self.assertIn(report.relative_to(root).as_posix(),[r['name'] for r in body])
        self.assertNotIn(raw.relative_to(root).as_posix(),[r['name'] for r in body])
        self.assertNotIn(segmented.relative_to(root).as_posix(),[r['name'] for r in body])
        self.assertNotIn(preparation.relative_to(root).as_posix(),[r['name'] for r in body])
        self.assertTrue(raw.exists())

    def test_status_preserves_sparse_source_updates_without_inserting_missing_metrics(self):
        points=[{'time':1,'values':{'fps':0},'observation_mode':'metric_update','observation_source':'graphics'},
                {'time':2,'values':{'cpu':None},'observation_mode':'metric_update','observation_source':'sysmon'},
                {'time':3,'values':{'cpu':8}}]
        self.server.set_status(platform_series=points)
        code,body=self.request_json('GET','/api/status?live_metric=fps&live_metric=cpu')
        self.assertEqual(code,200)
        self.assertEqual(body['platform_series'][:2],points[:2])
        self.assertEqual(body['platform_series'][2]['values'],{'fps':None,'cpu':8})
        self.assertEqual(self.server.status['platform_series'],points)

    def test_large_ios_diagnostic_history_html_and_zip_use_persisted_capacity(self):
        from platform_capture import BatchReceiver, IOS_BOUNDED_PROFILE, MAX_BYTES, CONTRACT
        name = 'ios-large.jsonl'
        path = os.path.join(self.tempdir.name, name)
        receiver = BatchReceiver(path, 'large-synthetic', 'ios', execution='synthetic',
                                 capacity_profile=IOS_BOUNDED_PROFILE)
        def event(seq, kind, payload):
            return {'contract_version':CONTRACT,'session_id':'large-synthetic','platform':'ios',
                    'adapter_id':'synthetic','adapter_version':'test','event_seq':seq,
                    'event':kind,'payload':payload}
        try:
            receiver.emit(event(0,'session_info',{}))
            receiver.emit(event(1,'diagnostic',{'raw':'\\'*(MAX_BYTES//2+100)}))
            receiver.emit(event(2,'session_end',{'status':'complete','sample_count':0,'batch_count':0}))
        finally:
            receiver.close()
        code, rows = self.request_json('GET','/api/report?'+urlencode({'name':name}))
        self.assertEqual(code,200)
        self.assertEqual(len(rows[2]['payload']['raw']),MAX_BYTES//2+100)
        self.assertFalse(self.server._report_cache.entries)
        code, _, body = self.request('GET','/api/platform-html?'+urlencode({'name':name}))
        self.assertEqual(code,200)
        self.assertIn('离线性能报告',body.decode('utf-8'))
        code, _, body = self.request('GET','/api/zip?'+urlencode({'name':name}))
        self.assertEqual(code,200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            archived = [entry for entry in archive.namelist() if entry.endswith('/'+name)]
            self.assertEqual(len(archived),1)
            with open(path,'rb') as source:
                self.assertEqual(archive.read(archived[0]),source.read())

    def test_status_projects_only_requested_metric_without_mutating_snapshot(self):
        points = [{'time':10, 'values':{'fast':3, 'slow':None}}]
        self.server.set_status(platform_series=points)
        _, body = self.request_json('GET', '/api/status?live_metric=slow')
        self.assertEqual(body['platform_series'], [{'time':10, 'values':{'slow':None}}])

        self.assertEqual(body['platform_series_metric'], 'slow')
        self.assertEqual(self.server.status['platform_series'], points)
        _, full = self.request_json('GET', '/api/status')
        self.assertEqual(full['platform_series'], points)
        _, multiple = self.request_json('GET', '/api/status?live_metric=slow&live_metric=fast')
        self.assertEqual(multiple['platform_series'], points)
        self.assertEqual(multiple['platform_series_metrics'], ['slow', 'fast'])
        extra=[f'metric{i}' for i in range(80)]
        self.server.set_status(platform_series=[{'time':0,'values':{k:i for i,k in enumerate(extra)}}])
        _, expanded=self.request_json('GET','/api/status?'+urlencode({'live_metric':extra},doseq=True))
        self.assertEqual(expanded['platform_series'][0]['values']['metric16'],16)
        self.assertEqual(len(expanded['platform_series'][0]['values']),64)
        self.assertEqual(len(self.server.status['platform_series'][0]['values']),80)

    def test_status_preserves_selected_metric_weights(self):
        points = [{'time':10, 'values':{'fps':60, 'other':3}, 'weights':{'fps':1000,'other':2}}]
        self.server.set_status(platform_series=points)
        _, body = self.request_json('GET', '/api/status?live_metric=fps')
        self.assertEqual(body['platform_series'], [{'time':10,'values':{'fps':60},'weights':{'fps':1000}}])
        self.assertEqual(self.server.status['platform_series'], points)

    def test_start_accepts_opaque_selection_and_rejects_ambiguous_input(self):
        policy = Mock()
        policy.select_token.return_value = ({'target_token': 'opaque', 'name': 'worker'}, None)
        self.server._target_queries = policy
        _, body = self.request_json('POST', '/api/start?selection_id=opaque-worker')
        self.assertTrue(body['ok'])
        self.assertEqual(self.server.take_start_request()['target_token'], 'opaque')
        self.assertEqual(policy.select_token.call_args.args[1], 'opaque-worker')
        _, body = self.request_json('POST', '/api/start?selection_id=opaque-worker&pid=42')
        self.assertFalse(body['ok'])
        self.assertIsNone(self.server.take_start_request())

    def test_target_capabilities_reject_hot_switch_and_process_mode(self):
        self.server.switch_cb = Mock(return_value=(True, None))
        self.server.set_status(phase='running', target_capabilities={'hot_switch': False, 'target_modes': ['application']})
        _, body = self.request_json('POST', '/api/switch-target?package=game.app')
        self.assertFalse(body['ok'])
        self.server.set_status(phase='waiting')
        _, body = self.request_json('POST', '/api/switch-target?package=game.app&process_pattern=appbrand')
        self.assertFalse(body['ok'])
        self.server.switch_cb.assert_not_called()
        _, body = self.request_json('POST', '/api/switch-target?package=game.app')
        self.assertTrue(body['ok'])
        self.server.switch_cb.assert_called_once_with('game.app', '')

    def test_capture_profile_requires_advertised_waiting_plan(self):
        policy=Mock();policy.select.return_value=({'name':'fixture.app'},None)
        self.server._target_queries=policy
        self.server.set_status(phase='waiting',platform='ios',capture_format='perfcollect-platform-v1',
                               platform_capture_profiles_platform='ios',platform_capture_profiles=[{'id':'graphics'}])
        _,result=self.request_json('POST','/api/start?capture_profile=unknown')
        self.assertFalse(result['ok']);self.assertIsNone(self.server.take_start_request())
        _,result=self.request_json('POST','/api/start?capture_profile=graphics')
        self.assertTrue(result['ok'])
        self.assertEqual(self.server.take_start_request()['capture_profile'],'graphics')
        self.server.set_status(phase='waiting',platform='android',capture_format='android-samples-v3')
        _,result=self.request_json('POST','/api/start?capture_profile=graphics')
        self.assertFalse(result['ok'])
        self.server.set_status(phase='running')
        _,result=self.request_json('POST','/api/start?capture_profile=graphics')
        self.assertFalse(result['ok'])

    def test_capture_options_require_explicit_advertised_boolean_option(self):
        policy=Mock();policy.select.return_value=({'name':'fixture.app'},None)
        self.server._target_queries=policy
        self.server.set_status(phase='waiting',platform='ios',capture_format='perfcollect-platform-v1',
            platform_capture_profiles_platform='ios',platform_capture_profiles=[{'id':'combined','options':[{'id':'include_gpu'}]}])
        for raw in ('null','[]','true','{','{"other":true}','{"include_gpu":1}','{"include_gpu":"true"}'):
            _,result=self.request_json('POST','/api/start?'+urlencode({'capture_profile':'combined','capture_options':raw}))
            self.assertFalse(result['ok'],raw);self.assertIsNone(self.server.take_start_request())
        _,result=self.request_json('POST','/api/start?'+urlencode({'capture_options':'{"include_gpu":true}'}))
        self.assertFalse(result['ok'])
        _,result=self.request_json('POST','/api/start?'+urlencode({'capture_profile':'combined','capture_options':'{"include_gpu":true}'}))
        self.assertTrue(result['ok'])
        self.assertEqual(self.server.take_start_request()['capture_options'],{'include_gpu':True})
        self.server.set_status(phase='running')
        _,result=self.request_json('POST','/api/start?'+urlencode({'capture_profile':'combined','capture_options':'{}'}))
        self.assertFalse(result['ok'])

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.server = WebServer(port=0, output_dir=self.tempdir.name)
        self.port = self.server.start()

    def tearDown(self):
        self.server.stop()
        if self.server._httpd:
            self.server._httpd.server_close()
        if self.server._thread:
            self.server._thread.join(1)
        self.tempdir.cleanup()

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        body = response.read()
        status = response.status
        content_type = response.getheader("Content-Type")
        conn.close()
        return status, content_type, body

    def request_json(self, method, path, headers=None):
        status, content_type, body = self.request(method, path, headers)
        self.assertIn("application/json", content_type)
        return status, json.loads(body.decode("utf-8"))

    def request_full(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result

    def test_sample_detail_reads_sidecar_and_handles_legacy(self):
        from pathlib import Path
        name, path = self.make_timestamp_run("20261008_100000")
        endpoint = "/api/sample-detail?" + urlencode({"name": name})
        code, result = self.request_json("GET", endpoint)
        self.assertEqual(code, 200)
        self.assertFalse(result["available"])
        with open(path[:-6] + ".samples.jsonl", "w", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": "metric_sample", "metric": "cpu",
                "timing": {"host_received_at": 1}, "data": {"cpu_proc_pct": 9}}) + "\n")
        code, result = self.request_json("GET", endpoint)
        self.assertTrue(result["available"])
        self.assertEqual(result["cpu"][0]["cpu_proc_pct"], 9)
        # Compact and legacy report folders use the same history actions.
        details = Path(path).parent / "_details"
        details.mkdir()
        nested = details / Path(path).with_suffix(".samples.jsonl").name
        Path(path).with_suffix(".samples.jsonl").rename(nested)
        _, result = self.request_json("GET", endpoint)
        self.assertEqual(result["cpu"][0]["cpu_proc_pct"], 9)
        code, _, body = self.request("GET", "/api/zip?" + urlencode({"name": name}))
        self.assertEqual(code, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertIn(Path(path).parent.name + "/_details/" + nested.name, archive.namelist())
        import gzip
        compressed = nested.with_name(nested.name + ".gz")
        compressed.write_bytes(gzip.compress(nested.read_bytes()))
        nested.unlink()
        _, packed_result = self.request_json("GET", endpoint)
        self.assertEqual(packed_result, result)
        code, _, body = self.request("GET", "/api/zip?" + urlencode({"name": name}))
        self.assertEqual(code, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertIn(Path(path).parent.name + "/_details/" + compressed.name, archive.namelist())
        for bad in ("../outside.jsonl", name[:-6] + ".samples.jsonl", "C:/outside.jsonl"):
            _, result = self.request_json("GET", "/api/sample-detail?" + urlencode({"name": bad}))
            self.assertIn("error", result)

    def test_open_folder_validates_origin_and_path(self):
        name, path = self.make_timestamp_run("20260929_100000")
        endpoint = "/api/open-folder?" + urlencode({"name": name})
        with patch("web.open_report_folder") as opener:
            code, result = self.request_json("POST", endpoint)
            self.assertEqual(code, 200)
            self.assertTrue(result["ok"])
            opener.assert_called_once_with(os.path.realpath(os.path.dirname(path)))
            code, _ = self.request_json("POST", endpoint, {
                "Origin": "https://external.example",
                "Host": f"127.0.0.1:{self.port}",
            })
            self.assertEqual(code, 403)
            code, _ = self.request_json("POST", "/api/open-folder?name=../outside")
            self.assertEqual(code, 400)
            code, _ = self.request_json(
                "POST", "/api/open-folder?name=" + name + ".missing")
            self.assertEqual(code, 404)
            self.assertEqual(opener.call_count, 1)
        with patch("web.open_report_folder", side_effect=OSError("文件管理器不可用")):
            code, result = self.request_json("POST", endpoint)
            self.assertEqual(code, 500)
            self.assertIn("文件管理器不可用", result["error"])

    def test_report_zip_is_complete_isolated_and_read_only(self):
        run_id = "20260929_100001"
        name, path = self.make_timestamp_run(run_id, "登录页_" + run_id)
        folder = os.path.dirname(path)
        stem = f"perfcollect_{run_id}"
        suffixes = (".html", ".csv", ".annotations.json", ".events.jsonl",
                    ".samples.jsonl", ".crash.log", ".jsonl.remark.txt")
        for suffix in suffixes:
            with open(os.path.join(folder, stem + suffix), "wb") as stream:
                stream.write(suffix.encode("utf-8"))
        with open(os.path.join(folder, "perfcollect_20260929_100002.jsonl"), "wb") as stream:
            stream.write(b"other run")
        before = {entry: (os.stat(os.path.join(folder, entry)).st_mtime_ns,
                          os.stat(os.path.join(folder, entry)).st_size)
                  for entry in os.listdir(folder)}
        code, headers, body = self.request_full(
            "GET", "/api/zip?" + urlencode({"name": name}))
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertIn("filename*=UTF-8''", headers["Content-Disposition"])
        self.assertIn("%E7%99%BB", headers["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            expected = {"登录页_" + run_id + "/" + stem + suffix
                        for suffix in (".jsonl",) + suffixes}
            self.assertEqual(set(archive.namelist()), expected)
            self.assertEqual(
                archive.read("登录页_" + run_id + "/" + stem + ".jsonl").replace(b"\r\n", b"\n"),
                b'{"event":"meta"}\n{"t_ms":0}\n')
        after = {entry: (os.stat(os.path.join(folder, entry)).st_mtime_ns,
                         os.stat(os.path.join(folder, entry)).st_size)
                 for entry in os.listdir(folder)}
        self.assertEqual(before, after)
        invalid, _, _ = self.request("GET", "/api/zip?name=../outside.jsonl")
        missing, _, _ = self.request("GET", "/api/zip?name=missing.jsonl")
        self.assertEqual((invalid, missing), (400, 404))
        with patch("perfcollect.reports.report_zip.zipfile.ZipFile", side_effect=OSError("压缩失败")):
            failed, _, body = self.request(
                "GET", "/api/zip?" + urlencode({"name": name}))
        self.assertEqual(failed, 500)
        self.assertIn("压缩失败", body.decode("utf-8"))

    def test_batch_shortcut_reuses_saved_html_without_rereading_report(self):
        from pathlib import Path
        for platform in ("ios", "harmonyos"):
            with self.subTest(platform=platform):
                name, path = self.make_timestamp_run("20261214_090000", platform + "/大厅 & 联调_20261214_090000")
                html = Path(path).with_suffix(".html")
                saved = "<html><head><title>原档</title></head><body><main>已保存的图表</main></body></html>"
                html.write_text(saved, encoding="utf-8")
                url = "/api/raw?" + urlencode({"name":name.removesuffix(".jsonl") + ".html", "batch":"1"})
                with patch("perfcollect.reports.report_view.read_report_facts") as facts, patch.object(self.server._report_cache, "read") as read:
                    code, kind, body = self.request("GET", url)
                self.assertEqual(code, 200)
                self.assertIn("text/html", kind)
                page = body.decode("utf-8")
                self.assertIn("已保存的图表", page)
                self.assertIn("perfcollect·大厅 &amp; 联调", page)
                self.assertEqual(page.count('id="open-report-folder"'), 1)
                self.assertEqual(page.count('id="download-report-zip"'), 1)
                self.assertIn("report_page_motion.js", page)
                facts.assert_not_called()
                read.assert_not_called()
                self.assertEqual(html.read_text(encoding="utf-8"), saved)

    def test_batch_shortcut_renders_only_completed_reports_without_writing(self):
        from pathlib import Path
        for platform in ("ios", "harmonyos"):
            with self.subTest(platform=platform):
                name, path = self.make_timestamp_run("20261214_090000", platform)
                primary = Path(path)
                html = primary.with_suffix(".html")
                url = "/api/raw?" + urlencode({"name":name.removesuffix(".jsonl") + ".html"})
                meta = {"event":"meta", "format":"perfcollect-platform-v1", "platform":platform,
                        "session_id":"fixture", "execution":"synthetic"}
                primary.write_text(json.dumps(meta)+"\n", encoding="utf-8")
                self.assertEqual(self.request("GET", url+"&batch=1")[0], 400)
                end = {"event":"session_end", "payload":{"status":"complete","reason":"finished-fixture"}}
                saved = json.dumps(meta)+"\n"+json.dumps(end)+"\n"
                primary.write_text(saved, encoding="utf-8")
                self.assertEqual(self.request("GET", url)[0], 404)
                code, kind, body = self.request("GET", url+"&batch=1")
                self.assertEqual(code, 200)
                self.assertIn("text/html", kind)
                self.assertIn(b"finished-fixture", body)
                self.assertIn(b'id="report-data"', body)
                self.assertIn(b'id="open-report-folder"', body)
                self.assertIn(b'id="download-report-zip"', body)
                self.assertFalse(html.exists())
                self.assertEqual(primary.read_text(encoding="utf-8"), saved)
        self.assertEqual(self.request("GET", "/api/raw?name=../outside.html&batch=1")[0], 400)

    def test_open_old_report_tab_enhances_response_without_rewriting_file(self):
        run_id = "20260918_143847"
        name, jsonl_path = self.make_timestamp_run(run_id)
        with open(jsonl_path, "w", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "event": "meta", "ts": 1789700000, "proc_name": "com.example.game",
                "cores": 8, "device": {"market_name": "Test Model A"},
            }, ensure_ascii=False) + "\n")
            stream.write('{"t_ms":0,"target":"com.example.game"}\n')
            stream.write('{"t_ms":2000,"target":"com.example.game"}\n')
        html_path = jsonl_path[:-len(".jsonl")] + ".html"
        old_html = ("<html><head><title>旧报告</title></head><body>"
                    "<header><h1>性能采集报告</h1></header>"
                    "<main><div id='chart-fps'>原有图表</div></main>"
                    '<script>var preview = "</body>"; window.chartReady = true;</script>'
                    "</body></html>")
        with open(html_path, "w", encoding="utf-8") as stream:
            stream.write(old_html)
        before = os.stat(html_path)
        code, ctype, body = self.request(
            "GET", "/api/raw?" + urlencode({"name": name.replace(".jsonl", ".html")}))
        page = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("<title>perfcollect·" + run_id + "</title>", page)
        for value in ("Test Model A", "com.example.game", run_id, "2.0 秒",
                      "打开所在文件夹", "下载 ZIP", "report_actions.js", "原有图表",
                      '<script>var preview = "</body>"; window.chartReady = true;</script>'):
            self.assertIn(value, page)
        self.assertGreater(page.index("report_actions.js"), page.index("window.chartReady"))
        self.assertIn("report_page_motion.css?v=89", page)
        self.assertGreater(page.index("report_page_motion.js"), page.index("window.chartReady"))
        self.assertEqual(page.count('id="open-report-folder"'), 1)
        self.assertEqual((os.stat(html_path).st_mtime_ns, os.stat(html_path).st_size),
                         (before.st_mtime_ns, before.st_size))
        with open(html_path, encoding="utf-8") as stream:
            self.assertEqual(stream.read(), old_html)
        _, renamed = self.rename_run(name, "迁移后复测冒烟")
        code, _, body = self.request(
            "GET", "/api/raw?" + urlencode({
                "name": renamed["name"].replace(".jsonl", ".html")}))
        self.assertEqual(code, 200)
        renamed_page = body.decode("utf-8")
        self.assertIn("迁移后复测冒烟_" + run_id, renamed_page)
        self.assertIn("<title>perfcollect·迁移后复测冒烟</title>", renamed_page)

    def make_timestamp_run(self, run_id, directory=None):
        directory = directory or run_id
        run_dir = os.path.join(self.tempdir.name, directory)
        os.makedirs(run_dir)
        filename = f"perfcollect_{run_id}.jsonl"
        report = os.path.join(run_dir, filename)
        with open(report, "w", encoding="utf-8") as stream:
            stream.write('{"event":"meta"}\n{"t_ms":0}\n')
        return directory + "/" + filename, report

    def rename_run(self, name, label):
        return self.request_json("POST", "/api/rename?" + urlencode({
            "name": name, "newname": label,
        }))

    def test_platform_directory_round_trip_and_legacy_coexistence(self):
        from perfcollect.storage.capture_storage import capture_paths
        run_id = "20261014_120000"
        legacy, _ = self.make_timestamp_run("20261013_120000")
        for platform in ("android", "ios", "harmonyos"):
            with self.subTest(platform=platform):
                paths = capture_paths(self.tempdir.name, platform, run_id)
                name, path = self.make_timestamp_run(run_id, platform + "/" + run_id)
                self.assertEqual(name, paths.report_name)
                with open(path[:-6] + ".html", "w", encoding="utf-8") as stream:
                    stream.write("<html>fixture</html>")
                lock = CaptureRunLock(self.tempdir.name, run_id, platform).acquire()
                try:
                    code, _ = self.rename_run(name, "采集中")
                    self.assertEqual(code, 409)
                    code, _ = self.rename_run("./" + name, "路径别名")
                    self.assertEqual(code, 409)
                finally:
                    lock.release()
                code, renamed = self.rename_run(name, "平台/联调／回归")
                self.assertEqual(code, 200)
                new_name = renamed["name"]
                self.assertEqual(new_name, f"{platform}/平台／联调／回归_{run_id}/perfcollect_{run_id}.jsonl")
                self.assertEqual(renamed["remark"], "平台／联调／回归")
                _, runs = self.request_json("GET", "/api/runs")
                current = next(r for r in runs if r["name"] == new_name)
                self.assertEqual(current["remark"], renamed["remark"])
                code, rows = self.request_json("GET", "/api/report?" + urlencode({"name": new_name}))
                self.assertEqual(code, 200)
                self.assertEqual(rows[-1]["t_ms"], 0)
                code, _, body = self.request("GET", "/api/zip?" + urlencode({"name": new_name}))
                self.assertEqual(code, 200)
                with zipfile.ZipFile(io.BytesIO(body)) as archive:
                    self.assertEqual(len(archive.namelist()), 2)
                code, cleared = self.rename_run(new_name, "")
                self.assertEqual(code, 200)
                self.assertEqual(cleared["name"], name)
        _, runs = self.request_json("GET", "/api/runs")
        self.assertEqual({r["name"] for r in runs}, {legacy} | {
            capture_paths(self.tempdir.name, p, run_id).report_name
            for p in ("android", "ios", "harmonyos")})

    def test_owned_archive_zip_contains_three_portable_raw_files(self):
        from fixtures.owned_evidence_fixture import write_owned_report
        import perfcollect.storage.platform_evidence as platform_evidence
        report,rows=write_owned_report(os.path.join(self.tempdir.name,'owned-case'))
        name='owned-case/capture.jsonl'
        with patch.object(platform_evidence, 'archive_files', wraps=platform_evidence.archive_files) as verify:
            code,_,body=self.request('GET','/api/zip?'+urlencode({'name':name}))
            self.assertEqual(verify.call_count, 1)
        self.assertEqual(code,200,body)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertIn('owned-case/owned-raw/raw.bin',archive.namelist())
            self.assertIn('owned-case/owned-raw/segments.jsonl',archive.namelist())
            self.assertIn('owned-case/owned-raw/manifest.json',archive.namelist())
            html = archive.read('owned-case/capture.html').decode('utf-8')
            import base64
            import gzip
            import re
            kind, data = re.search(r'<script id="report-data" type="([^"]+)">([^<]+)</script>', html).groups()
            if kind == 'application/gzip':
                data = gzip.decompress(base64.b64decode(data))
            status = json.loads(data)['meta']['evidence_status']
            self.assertIn('原始证据校验通过', status['reason'])
        _,runs=self.request_json('GET','/api/runs')
        self.assertEqual(len(runs),1)
        self.assertFalse(any('segments.jsonl' in r['name'] for r in runs))
        (report.parent/'owned-raw/raw.bin').write_bytes(b'altered')
        code,_,_=self.request('GET','/api/zip?'+urlencode({'name':name}))
        self.assertNotEqual(code,200)

    def test_platform_capture_history_counts_reads_and_downloads(self):
        from pathlib import Path
        from platform_cli import main
        fixture = os.path.join(os.path.dirname(__file__), "..", "fixtures", "harmony_adapter_synthetic.jsonl")
        self.assertEqual(main(["--replay", fixture, "--output", self.tempdir.name]), 0)
        _, runs = self.request_json("GET", "/api/runs")
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual((run["platform"], run["points"], run["format"]),
                         ("harmonyos", 2, "perfcollect-platform-v1"))
        primary = Path(self.tempdir.name) / run["name"]
        self.assertTrue(primary.with_suffix(".csv").is_file())
        html = primary.with_suffix(".html")
        self.assertTrue(html.is_file())
        html.unlink()  # An older report may have only some of its exports.
        with patch("web.open_report_folder") as opener:
            code, _ = self.request_json("POST", "/api/open-folder?" + urlencode({"name": run["name"]}))
        self.assertEqual(code, 200)
        opener.assert_called_once_with(str(primary.parent.resolve()))
        self.assertTrue(html.is_file())
        _, rows = self.request_json("GET", "/api/report?" + urlencode({"name": run["name"]}))
        self.assertEqual(len([r for r in rows if r.get("event") == "sample_batch"]), 1)
        code, renamed = self.rename_run(run["name"], "Harmony离线联调")
        self.assertEqual(code, 200)
        code, _, body = self.request("GET", "/api/zip?" + urlencode({"name": renamed["name"]}))
        self.assertEqual(code, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            prefix = renamed["name"].split("/", 1)[1].removesuffix(".jsonl")
            self.assertEqual(set(archive.namelist()), {prefix + ext for ext in (".jsonl", ".csv", ".html")})
            self.assertIn(b"sample_id,source_time", archive.read(prefix + ".csv"))
            self.assertIn(b'id="report-data"', archive.read(prefix + ".html"))
        _, updated = self.request_json("GET", "/api/runs")
        self.assertEqual(updated[0]["platform"], "harmonyos")

    def test_status_and_latest_round_trip(self):
        self.server.set_status(running=True, target="com.example.game", pid=123)
        self.server.add_sample({"t_ms": 1000, "fps": {"fps": 60}})
        status_code, status = self.request_json("GET", "/api/status")
        latest_code, latest = self.request_json("GET", "/api/latest")
        self.assertEqual(status_code, 200)
        self.assertEqual((status["running"], status["target"], status["pid"]),
                         (True, "com.example.game", 123))
        self.assertEqual(latest_code, 200)
        self.assertEqual(latest[0]["fps"]["fps"], 60)
        self.assertEqual(latest[0]["_seq"], 1)

    def test_dashboard_report_assets_and_favicon_are_served(self):
        index_code, index_type, index = self.request("GET", "/")
        report_code, report_type, report = self.request("GET", "/report.html")
        asset_code, asset_type, asset = self.request("GET", "/assets/app.js")
        report_js_code, report_js_type, report_js = self.request(
            "GET", "/assets/report.js")
        icon_code, icon_type, icon = self.request("GET", "/favicon.ico")
        self.assertEqual(
            (index_code, report_code, asset_code, report_js_code, icon_code),
            (200, 200, 200, 200, 200))
        self.assertIn("text/html", index_type)
        self.assertIn("text/html", report_type)
        self.assertIn("javascript", asset_type)
        self.assertIn("javascript", report_js_type)
        self.assertIn("image/svg+xml", icon_type)
        self.assertIn(b"<!DOCTYPE html", index)
        self.assertIn(b"<!DOCTYPE html", report)
        from perfcollect.workbench.dashboard_assets import dashboard_script
        self.assertEqual(asset, dashboard_script(os.path.join(WEB_DIR, 'assets')).encode('utf-8'))
        self.assertIn(b"window.PerfMetricContract", asset)
        self.assertIn(b"window.PerfReportModel", asset)
        self.assertIn(b"PerfCollect", report_js)
        self.assertIn(b"<svg", icon)

    def test_broken_script_package_only_fails_the_asset_request(self):
        with patch("web.dashboard_script", side_effect=FileNotFoundError("missing module")):
            self.assertEqual(self.request("GET", "/assets/app.js")[0], 500)
            self.assertEqual(self.request("GET", "/api/status")[0], 200)
        self.assertEqual(self.request("GET", "/assets/app.js")[0], 200)

    def test_stop_and_shutdown_callbacks_are_reached_over_http(self):
        stopped = threading.Event()
        shutdown = threading.Event()
        self.server.set_stop_callback(stopped.set)
        self.server.set_shutdown_callback(shutdown.set)
        stop_code, stop_body = self.request_json("POST", "/api/stop")
        shutdown_code, shutdown_body = self.request_json("POST", "/api/shutdown")
        self.assertEqual((stop_code, shutdown_code), (200, 200))
        self.assertTrue(stop_body["ok"])
        self.assertTrue(shutdown_body["ok"])
        self.assertTrue(stopped.is_set())
        self.assertTrue(shutdown.is_set())

    def test_switch_target_validates_and_calls_callback(self):
        calls = []

        def switch(package, pattern):
            calls.append((package, pattern))
            return True, "switched"

        self.server.set_switch_callback(switch)
        query = urlencode({"package": "com.example.game", "process_pattern": ":render"})
        code, body = self.request_json("POST", "/api/switch-target?" + query)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(calls, [("com.example.game", ":render")])

    def test_pending_apk_target_can_start_without_wechat_candidate_pid(self):
        def switch(package, pattern):
            self.server.set_pending_target(package, pattern)
            return True, "selected"

        self.server.set_switch_callback(switch)
        query = urlencode({"package": "com.example.game", "process_pattern": ""})
        switch_code, switched = self.request_json(
            "POST", "/api/switch-target?" + query)
        candidates_code, candidates = self.request_json("GET", "/api/candidates")
        start_code, started = self.request_json("POST", "/api/start")
        request = self.server.take_start_request()

        self.assertEqual((switch_code, candidates_code, start_code), (200, 200, 200))
        self.assertTrue(switched["ok"])
        self.assertTrue(candidates["ok"])
        self.assertTrue(candidates["direct"])
        self.assertEqual(candidates["target"], "com.example.game")
        self.assertTrue(started["ok"])
        self.assertEqual(request["pid"], None)
        self.assertEqual(request["name"], "com.example.game")

        # 切回带进程模式的微信目标后，仍必须选择有效候选 pid，不能被直启逻辑放宽。
        self.server.set_pending_target("com.tencent.mm", "appbrand")
        _, wechat_start = self.request_json("POST", "/api/start")
        self.assertFalse(wechat_start["ok"])
        self.assertIsNone(self.server.take_start_request())

    def test_injected_device_queries_preserve_http_apps_candidates_and_start(self):
        adb = Mock(serial="fixture")
        queries = Mock()
        services = attach_android_services(self.server, adb, queries=queries)
        queries.scan_apps.return_value = ([{"pkg": "game", "apk": "/game.apk"}], None)
        queries.probe_candidates.return_value = {
            "ok": True, "candidates": [{"pid": 42, "name": "game:appbrand0"}],
            "layer": {"name": "SurfaceView[game]#8", "appbrand_index": 0}}
        with patch.object(services.apps, "_load_app_labels", return_value={"game": "游戏"}):
            code, apps = self.request_json("GET", "/api/device-apps?force=1")
        self.assertEqual(code, 200)
        self.assertEqual(apps, {"ok": True, "apps": [{"pkg": "game", "label": "游戏"}], "resolving": False})
        queries.scan_apps.assert_called_once_with(adb, force=True)
        self.server.set_pending_target("game", "appbrand")
        _, candidates = self.request_json("GET", "/api/candidates?force=1")
        self.assertEqual(candidates["candidates"][0]["pid"], queries.probe_candidates.return_value["candidates"][0]["pid"])
        _, start = self.request_json("POST", "/api/start?pid=42")
        self.assertTrue(start["ok"])
        self.assertEqual(self.server.take_start_request()["pid"], 42)
        self.assertEqual(queries.probe_candidates.call_count, 1)

    def test_offline_target_device_apps_candidates_and_start(self):
        self.server.set_pending_target("com.example.game", ":render")
        self.server.set_status(
            running=False, target="com.example.game", process_pattern=":render",
            device="offline-serial")
        target_code, target = self.request_json("GET", "/api/target")
        apps_code, apps = self.request_json("GET", "/api/device-apps")
        candidates_code, candidates = self.request_json("GET", "/api/candidates")
        start_code, start = self.request_json("POST", "/api/start?pid=123")

        self.assertEqual((target_code, apps_code, candidates_code, start_code),
                         (200, 200, 200, 200))
        self.assertEqual(target, {
            "running": False,
            "package": "com.example.game",
            "process_pattern": ":render",
            "device": "offline-serial",
        })
        self.assertFalse(apps["ok"])
        self.assertEqual(apps["apps"], [])
        self.assertFalse(candidates["ok"])
        self.assertEqual(candidates["candidates"], [])
        self.assertFalse(start["ok"])

    def test_cross_origin_post_is_rejected_without_callback(self):
        called = threading.Event()
        self.server.set_stop_callback(called.set)
        code, body = self.request_json(
            "POST", "/api/stop", headers={"Origin": "https://attacker.example"})
        self.assertEqual(code, 403)
        self.assertIn("cross-origin", body["error"])
        self.assertFalse(called.is_set())

    def test_runs_and_report_use_real_files(self):
        run_dir = os.path.join(self.tempdir.name, "run1")
        os.makedirs(run_dir)
        path = os.path.join(run_dir, "capture.jsonl")
        rows = [
            {"event": "meta", "schema_version": 3},
            {"t_ms": 0, "fps": {"fps": 60}},
            {"t_ms": 1000, "fps": {"fps": 59}},
        ]
        with open(path, "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

        _, runs = self.request_json("GET", "/api/runs")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["name"], "run1/capture.jsonl")
        self.assertEqual(runs[0]["points"], 2)
        _, report = self.request_json(
            "GET", "/api/report?" + urlencode({"name": "run1/capture.jsonl"}))
        self.assertEqual(report, rows)

    def test_live_run_count_is_independent_of_history_file_scan(self):
        name = 'capture.jsonl'
        with open(os.path.join(self.tempdir.name, name), 'w', encoding='utf-8') as stream:
            for row in [{'event':'meta','platform':'ios','format':'perfcollect-platform-v1'},
                        {'event':'sample_batch','payload':{'samples':[{}, {}]}}]:
                stream.write(json.dumps(row)+'\n')
        self.server.set_status(running=True, capture_format='perfcollect-platform-v1',
                               report_name=name, platform='ios', platform_samples=1)
        self.assertEqual(self.request_json('GET','/api/runs')[1][0]['points'], 1)
        self.server.set_status(running=False)
        self.assertEqual(self.request_json('GET','/api/runs')[1][0]['points'], 2)

    def test_event_sidecar_is_not_listed_or_loadable_as_report(self):
        run_dir = os.path.join(self.tempdir.name, "run1")
        os.makedirs(run_dir)
        report_path = os.path.join(run_dir, "capture.jsonl")
        events_path = os.path.join(run_dir, "capture.events.jsonl")
        with open(report_path, "w", encoding="utf-8") as stream:
            stream.write('{"t_ms": 1}\n')
        with open(events_path, "w", encoding="utf-8") as stream:
            stream.write('{"type": "jank", "t_ms": 1}\n')

        _, runs = self.request_json("GET", "/api/runs")
        self.assertEqual([run["name"] for run in runs], ["run1/capture.jsonl"])
        _, report = self.request_json(
            "GET", "/api/report?" + urlencode({"name": "run1/capture.events.jsonl"}))
        self.assertEqual(report, {"error": "bad name"})

    def test_sample_sidecar_is_not_listed_or_loadable_as_report(self):
        run_dir = os.path.join(self.tempdir.name, "run1")
        os.makedirs(run_dir)
        for filename in ("capture.jsonl", "capture.samples.jsonl", "stream-session.native.jsonl"):
            with open(os.path.join(run_dir, filename), "w", encoding="utf-8") as stream:
                stream.write('{"t_ms": 1}\n')
        _, runs = self.request_json("GET", "/api/runs")
        self.assertEqual([run["name"] for run in runs], ["run1/capture.jsonl"])
        _, result = self.request_json("GET", "/api/report?" + urlencode({"name": "run1/capture.samples.jsonl"}))
        self.assertEqual(result, {"error": "bad name"})
        _, result = self.request_json("GET", "/api/report?" + urlencode({"name":"run1/stream-session.native.jsonl"}))
        self.assertEqual(result, {"error":"bad name"})

    def test_rename_events_and_raw_report_round_trip(self):
        run_dir = os.path.join(self.tempdir.name, "run1")
        os.makedirs(run_dir)
        jsonl_path = os.path.join(run_dir, "capture.jsonl")
        events_path = os.path.join(run_dir, "capture.events.jsonl")
        html_path = os.path.join(run_dir, "capture.html")
        with open(jsonl_path, "w", encoding="utf-8") as stream:
            stream.write('{"t_ms": 1}\n')
        with open(events_path, "w", encoding="utf-8") as stream:
            stream.write('{"type": "jank", "t_ms": 1}\n')
        with open(html_path, "w", encoding="utf-8") as stream:
            stream.write("<!doctype html><title>capture</title>")

        rename_path = "/api/rename?" + urlencode({
            "name": "run1/capture.jsonl", "newname": " 场景/A\nB "})
        rename_code, renamed = self.request_json("POST", rename_path)
        self.assertEqual(rename_code, 200)
        self.assertTrue(renamed["ok"])
        with open(jsonl_path + ".remark.txt", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "场景／AB")

        _, runs = self.request_json("GET", "/api/runs")
        capture_run = next(
            run for run in runs if run["name"] == "run1/capture.jsonl")
        self.assertEqual(capture_run["remark"], "场景／AB")
        _, events = self.request_json(
            "GET", "/api/events?" + urlencode({"name": "run1/capture.jsonl"}))
        self.assertEqual(events, [{"type": "jank", "t_ms": 1}])
        raw_code, raw_type, raw = self.request(
            "GET", "/api/raw?" + urlencode({"name": "run1/capture.html"}))
        self.assertEqual(raw_code, 200)
        self.assertIn("text/html", raw_type)
        self.assertIn(b"<title>capture</title>", raw)

        _, cleared = self.request_json(
            "POST", "/api/rename?" + urlencode({
                "name": "run1/capture.jsonl", "newname": ""}))
        self.assertTrue(cleared["ok"])
        self.assertFalse(os.path.exists(jsonl_path + ".remark.txt"))

    def test_directory_rename_keeps_files_and_report_sidecars_accessible(self):
        run_id = "20260928_120000"
        name, path = self.make_timestamp_run(run_id)
        directory = os.path.dirname(path)
        filenames = [
            os.path.basename(path),
            f"perfcollect_{run_id}.html",
            f"perfcollect_{run_id}.csv",
            f"perfcollect_{run_id}.events.jsonl",
            f"perfcollect_{run_id}.crash.log",
        ]
        for filename in filenames[1:]:
            with open(os.path.join(directory, filename), "w", encoding="utf-8") as stream:
                stream.write('{"kind":"app_log","t_ms":0}\n'
                             if filename.endswith(".events.jsonl") else "example")
        code, result = self.rename_run(name, "登录页压测")
        self.assertEqual(code, 200)
        renamed = result["name"]
        self.assertEqual(renamed, f"登录页压测_{run_id}/perfcollect_{run_id}.jsonl")
        self.assertEqual(sorted(os.listdir(os.path.join(self.tempdir.name,
                                                         f"登录页压测_{run_id}"))),
                         sorted(filenames))
        _, rows = self.request_json("GET", "/api/report?" + urlencode({"name": renamed}))
        self.assertEqual(rows[1]["t_ms"], 0)
        _, events = self.request_json("GET", "/api/events?" + urlencode({"name": renamed}))
        self.assertEqual(events[0]["kind"], "app_log")
        raw_code, _, _ = self.request(
            "GET", "/api/raw?" + urlencode({"name": renamed.replace(".jsonl", ".html")}))
        self.assertEqual(raw_code, 200)
        _, created = self.request_json("POST", "/api/annotations?" + urlencode({
            "name": renamed, "start_ms": 1, "end_ms": 10,
            "text": "场景", "color": "#ff7043",
        }))
        self.assertTrue(created["ok"])
        _, annotations = self.request_json(
            "GET", "/api/annotations?" + urlencode({"name": renamed}))
        self.assertEqual(annotations[0]["text"], "场景")

    def test_clear_name_restores_directory_and_clears_legacy_sidecar(self):
        run_id = "20260928_120001"
        name, path = self.make_timestamp_run(run_id)
        with open(path + ".remark.txt", "w", encoding="utf-8") as stream:
            stream.write("旧备注")
        _, renamed = self.rename_run(name, "新名称")
        _, runs = self.request_json("GET", "/api/runs")
        self.assertEqual(runs[0]["remark"], "新名称")
        code, cleared = self.rename_run(renamed["name"], "")
        self.assertEqual(code, 200)
        self.assertEqual(cleared["name"], name)
        self.assertTrue(os.path.isdir(os.path.join(self.tempdir.name, run_id)))
        self.assertFalse(os.path.exists(path + ".remark.txt"))

    def test_sort_uses_run_id_even_when_mtime_is_reversed_and_after_rename(self):
        older, older_path = self.make_timestamp_run("20260928_100000")
        newer, newer_path = self.make_timestamp_run("20260928_120000")
        unknown_dir = os.path.join(self.tempdir.name, "legacy")
        os.makedirs(unknown_dir)
        with open(os.path.join(unknown_dir, "capture.jsonl"), "w") as stream:
            stream.write('{"t_ms":0}\n')
        os.utime(older_path, (2_000_000_000, 2_000_000_000))
        os.utime(newer_path, (1_000_000_000, 1_000_000_000))
        _, before = self.request_json("GET", "/api/runs")
        self.assertEqual([item["name"] for item in before], [newer, older, "legacy/capture.jsonl"])
        self.assertTrue(before[-1]["timestamp_unknown"])
        _, renamed = self.rename_run(older, "大厅")
        _, after = self.request_json("GET", "/api/runs")
        self.assertEqual([item["name"] for item in after],
                         [newer, renamed["name"], "legacy/capture.jsonl"])

    def test_run_id_prefers_filename_then_falls_back_to_directory(self):
        self.assertEqual(
            report_run_id("场景_20260928_120000/perfcollect_20260928_110000.jsonl"),
            "20260928_110000")
        self.assertEqual(report_run_id("场景_20260928_120000/capture.jsonl"),
                         "20260928_120000")
        self.assertIsNone(report_run_id("legacy/capture.jsonl"))

    def test_active_run_returns_409_even_when_web_status_is_false(self):
        run_id = "20260928_120002"
        name, path = self.make_timestamp_run(run_id)
        active = CaptureRunLock(self.tempdir.name, run_id).acquire()
        try:
            self.server.set_status(running=False)
            code, result = self.rename_run(name, "交易行")
            self.assertEqual(code, 409)
            self.assertIn("采集中", result["error"])
            self.assertTrue(os.path.isfile(path))
        finally:
            active.release()

    def test_invalid_names_and_collision_suffix(self):
        run_id = "20260928_120003"
        name, path = self.make_timestamp_run(run_id)
        for invalid in ("CON", "NUL.txt", "bad.", "bad ", "   ", "/"):
            code, _ = self.rename_run(name, invalid)
            self.assertEqual(code, 400, invalid)
        occupied = os.path.join(self.tempdir.name, f"大／厅_{run_id}")
        os.makedirs(occupied)
        code, renamed = self.rename_run(name, "大/厅")
        self.assertEqual(code, 200)
        self.assertEqual(renamed["name"],
                         f"大／厅(2)_{run_id}/perfcollect_{run_id}.jsonl")
        self.assertFalse(os.path.exists(path))

    def test_failed_move_leaves_original_directory_and_remark(self):
        from unittest.mock import patch
        run_id = "20260928_120004"
        name, path = self.make_timestamp_run(run_id)
        with open(path + ".remark.txt", "w", encoding="utf-8") as stream:
            stream.write("旧备注")
        with patch("web.os.rename", side_effect=OSError("模拟权限错误")):
            code, result = self.rename_run(name, "新名称")
        self.assertEqual(code, 500)
        self.assertIn("模拟权限错误", result["error"])
        self.assertTrue(os.path.isfile(path))
        with open(path + ".remark.txt", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "旧备注")

    def test_annotation_create_load_delete_round_trip(self):
        run_dir = os.path.join(self.tempdir.name, "run-ann")
        os.makedirs(run_dir)
        report = os.path.join(run_dir, "capture.jsonl")
        with open(report, "w", encoding="utf-8") as stream:
            stream.write('{"t_ms":0}\n{"t_ms":5000}\n')
        name = "run-ann/capture.jsonl"
        create = urlencode({
            "name": name, "start_ms": 1000, "end_ms": 4000,
            "text": "Boss 战", "color": "#ff7043"})
        code, result = self.request_json("POST", "/api/annotations?" + create)
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        annotation_id = result["annotation"]["id"]
        _, items = self.request_json(
            "GET", "/api/annotations?" + urlencode({"name": name}))
        self.assertEqual(items[0]["text"], "Boss 战")
        delete = urlencode({"name": name, "action": "delete", "id": annotation_id})
        _, deleted = self.request_json("POST", "/api/annotations?" + delete)
        self.assertTrue(deleted["ok"])
        _, items = self.request_json(
            "GET", "/api/annotations?" + urlencode({"name": name}))
        self.assertEqual(items, [])

    def test_annotation_pin_and_rename_workflow(self):
        run_dir = os.path.join(self.tempdir.name, "run-label")
        os.makedirs(run_dir)
        report = os.path.join(run_dir, "capture.jsonl")
        with open(report, "w", encoding="utf-8") as stream:
            stream.write('{"t_ms":0}\n{"t_ms":5000}\n')
        name = "run-label/capture.jsonl"
        _, first = self.request_json("POST", "/api/annotations?" + urlencode({
            "name": name, "action": "pin", "at_ms": 1000}))
        _, second = self.request_json("POST", "/api/annotations?" + urlencode({
            "name": name, "action": "pin", "at_ms": 4000}))
        self.assertTrue(first["ok"])
        self.assertEqual(first["annotations"][0]["text"], "Label1")
        self.assertEqual(first["annotations"][0]["end_ms"], 1000)
        self.assertEqual(second["annotations"][1]["end_ms"], 4000)
        self.assertEqual(second["annotation"]["text"], "Label3")
        _, renamed = self.request_json("POST", "/api/annotations?" + urlencode({
            "name": name, "action": "rename",
            "id": first["annotations"][0]["id"], "text": "Boss 战"}))
        self.assertEqual(renamed["annotation"]["text"], "Boss 战")
    def test_report_and_raw_reject_path_traversal(self):
        report_code, report = self.request_json(
            "GET", "/api/report?" + urlencode({"name": "../outside.jsonl"}))
        raw_code, _, raw = self.request(
            "GET", "/api/raw?" + urlencode({"name": "../outside.html"}))
        self.assertEqual(report_code, 200)
        self.assertEqual(report["error"], "bad path")
        self.assertEqual(raw_code, 400)
        self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "bad path")

    def test_latest_ring_is_bounded_over_http(self):
        for index in range(RING_SIZE + 5):
            self.server.add_sample({"t_ms": index})
        _, latest = self.request_json("GET", "/api/latest")
        self.assertEqual(len(latest), RING_SIZE)
        self.assertEqual(latest[0]["t_ms"], 5)
        self.assertEqual(latest[-1]["_seq"], RING_SIZE + 5)

    def test_unknown_and_traversal_paths_return_404(self):
        code, _, _ = self.request("GET", "/does-not-exist")
        traversal_code, _, _ = self.request("GET", "/assets/../README.md")
        self.assertEqual(code, 404)
        self.assertEqual(traversal_code, 404)

    def test_sse_pushes_incremental_sample(self):
        handler_errors = []
        self.server._httpd.handle_error = (
            lambda request, client: handler_errors.append(sys.exc_info()[1]))
        self.server.add_sample({"t_ms": 1234, "fps": {"fps": 58}})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        conn.request("GET", "/api/stream")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.getheader("Content-Type"))
        line = response.readline().decode("utf-8").strip()
        self.assertTrue(line.startswith("data: "), line)
        payload = json.loads(line[len("data: "):])
        self.assertEqual(payload["t_ms"], 1234)
        self.assertEqual(payload["_seq"], 1)
        conn.close()
        time.sleep(0.45)  # 让 handler 在下一次写入时观察到客户端已断开。
        self.assertEqual(handler_errors, [])

    def test_sse_batch_preserves_all_points_and_timestamps(self):
        for value in (12.5, 262.5, 513.5):
            self.server.add_sample({"t_ms": value, "fps": {"fps": 60}})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        conn.request("GET", "/api/stream?batch=1")
        response = conn.getresponse()
        try:
            self.assertEqual(response.status, 200)
            line = response.readline().decode("utf-8").strip()
            payload = json.loads(line[len("data: "):])
            self.assertEqual([row["t_ms"] for row in payload["rows"]], [12.5, 262.5, 513.5])
            self.assertEqual([row["_seq"] for row in payload["rows"]], [1, 2, 3])
        finally:
            conn.close()

    def test_stop_releases_port_and_is_idempotent(self):
        port = self.port
        thread = self.server._thread
        self.server.stop()
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.server._httpd)
        self.assertIsNone(self.server._thread)
        self.server.stop()

        replacement = WebServer(port=port, output_dir=self.tempdir.name)
        try:
            self.assertEqual(replacement.start(), port)
        finally:
            replacement.stop()

    def test_second_server_cannot_silently_share_listening_port(self):
        duplicate = WebServer(port=self.port, output_dir=self.tempdir.name)
        with self.assertRaises(OSError):
            duplicate.start()
        duplicate.stop()


if __name__ == "__main__":
    unittest.main()
