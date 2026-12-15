"""Historical thread counts are a chart projection of the referenced Sysmon record."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from perfcollect.history.history_report_cache import ReportCache
from perfcollect.reports import platform_export
from platform_capture import (FORMAT, IOS_CONTINUOUS_PROFILE, IOS_STREAM_PROFILE, STORAGE_ENCODING, encoded,
                              read_report_rows, storage_record)
from platforms.ios.src.perfcollectios.stream_evidence import EvidenceSpool, StreamRecorder


RUN = 'thread-fixture'
CPU = 'cpu.process_percent_of_core'
THREADS = 'process.thread_count'
FILE = 'process-observations.jsonl'
MEMBER = 'sysmon/000000/' + FILE
MISSING = object()


class IOSHistoryThreadsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.report = Path(tmp.name) / 'capture.jsonl'
        root = self.report.parent / 'ios-continuous/source/continuous'
        self.bundle = root / 'segments.zip'
        self.loose = root / 'segments' / MEMBER
        self.records = bytearray()
        self.batches = []

    def add_point(self, count=MISSING, *, field='uniqueID', raw=None):
        seq = len(self.batches)
        window = {'clock_domain': 'device.mach_absolute_time', 'unit': 'ticks',
                  'start': 1000 + seq * 100, 'end': 1100 + seq * 100}
        attrs = [['pid', 42], [field, 1111]]
        if count is not MISSING:
            attrs.append(['threadCount', count])
        if raw is None:
            raw = encoded({'native_window': window, 'decoded_process': {'$type': 'dict', 'items': attrs}}) + b'\n'
        ref = {'run_id': RUN, 'source': 'sysmon', 'segment_id': 0, 'file': FILE,
               'source_seq': seq + 1, 'offset': len(self.records), 'length': len(raw),
               'sha256': hashlib.sha256(raw).hexdigest()}
        self.records.extend(raw)
        point = {'format': 'ios-continuous-point-v2', 'run_id': RUN, 'seq': seq,
                 'source': 'sysmon', 'source_seq': seq + 1, 'evidence_refs': {'derived': [ref]}}
        sample = {'sample_id': f'{RUN}:{seq}', 'index': seq, 'observation_source': 'sysmon',
                  'source_timestamp': {'clock_domain': 'host.perf_counter', 'unit': 'ns',
                                       'value': (seq + 1) * 10**9},
                  'target': {'app_id': 'com.example.game', 'process_id': 42,
                             'process_instance': {'source': 'sysmon', 'field': field, 'value': 1111}},
                  'native_window': window,
                  'metrics': {CPU: {'value': 20 + seq, 'unit': '%', 'source_version': 'fixture'}}}
        self.batches.append({'event': 'sample_batch', 'session_id': RUN,
                             'payload': {'continuous_point': point, 'samples': [sample]}})
        return sample, point

    def write_report(self, platform='ios'):
        meta = {'event': 'meta', 'format': FORMAT, 'session_id': RUN, 'platform': platform,
                'continuous_request': {'run_id': RUN}, 'device_info': {'ram_nominal_gb': 8}}
        if platform == 'ios':
            meta.update(storage_encoding=STORAGE_ENCODING, event_capacity_profile=IOS_CONTINUOUS_PROFILE)
        end = {'event': 'session_end', 'session_id': RUN, 'payload': {'status': 'completed'}}
        with self.report.open('wb') as stream:
            for row in [meta, *self.batches, end]:
                raw = encoded(row)
                stream.write((storage_record(row, raw) if platform == 'ios' else raw) + b'\n')

    def write_loose(self):
        self.loose.parent.mkdir(parents=True, exist_ok=True)
        self.loose.write_bytes(self.records)

    def write_zip(self):
        self.bundle.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(self.bundle, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MEMBER, bytes(self.records))

    def write_legacy_stream(self, *projections, memory_only=False):
        run = '01234567-89ab-4cde-8012-3456789abcde'
        meta = {'event': 'meta', 'format': FORMAT, 'session_id': run, 'platform': 'ios',
                'event_capacity_profile': IOS_STREAM_PROFILE}
        with closing(EvidenceSpool(self.report.parent, run)) as spool:
            recorder = StreamRecorder('minimal', spool)
            for seq, overrides in enumerate(projections):
                start, stamp = 1000 + seq * 100, (seq + 1) * 10**9
                # Only the first packet declares column order. The first PID is unrelated.
                packet = [] if seq else [{'ProcessesAttributes': ['uniqueID', 'pid', 'threadCount', 'physFootprint']}]
                packet.append({'StartMachAbsTime': start, 'EndMachAbsTime': start + 100,
                               'Processes': {91: (2222, 91, 88, 3000), 42: (1111, 42, seq * 10, 5000)}})
                recorder.record('sdk_packet', packet)
                ref = recorder.packet_reference()
                instance = ['uniqueID', 1111]
                projection = {'session_id': run, 'pid': 42, 'instance': instance, 'point_seq': seq,
                              'app_id': 'com.example.game', 'device_id': 'fixture', 'phys_footprint_bytes': 5000,
                              'host_observed_monotonic_ns': stamp, 'native_item_index': len(packet) - 1,
                              'process_observation': {'native_window': {'start': start, 'end': start + 100}},
                              **overrides}
                if memory_only:
                    projection.pop('process_observation')
                    projection['protocol'] = 'perfcollectios-live-v1'
                point = spool.append('point_projection', {'packet_ref': ref, 'projection': projection})
                refs = {'packet': ref, 'projection': point}
                sample = {'target': {'app_id': 'com.example.game', 'device_id': 'fixture', 'process_id': 42,
                                     'process_instance': {'value': str(instance)}},
                          'sequence': {'adapter_observation_seq': seq},
                          'source_timestamp': {'unit': 'ns', 'value': stamp, 'clock_domain': 'host.monotonic.sysmon_observation'},
                          'metrics': {CPU: {'value': 20 + seq, 'source_version': 'fixture'},
                                      'memory.phys_footprint_bytes': {'value': 5000}}}
                if memory_only:
                    del sample['metrics'][CPU]
                    sample['metrics']['memory.phys_footprint_bytes'].update(
                        source_version='fixture', source='pymobiledevice3.sysmontap.physFootprint')
                evidence = {'text': json.dumps({'native_evidence_ref': refs})}
                self.batches.append({'event': 'sample_batch', 'session_id': run,
                                     'payload': {'samples': [sample], 'raw_evidence': evidence}})
        end = {'event': 'session_end', 'session_id': run, 'payload': {'status': 'completed'}}
        self.report.write_bytes(b''.join(encoded(row) + b'\n' for row in [meta, *self.batches, end]))
        return spool.path

    def charts(self):
        return read_report_rows(self.report, verify_evidence=False, chart_view='compact')

    def metrics(self, rows, *, memory_only=False):
        templates = rows[0]['chart_metric_templates']
        self.assertEqual(rows[-1]['event'], 'session_end')
        result = []
        for row in rows[1:-1]:
            sample, = row['payload']['samples']
            result.append({key: {**templates[index], **values}
                           for key, (index, values) in sample['metrics'].items()})
        if memory_only:
            self.assertTrue(all(CPU not in m and m['memory.phys_footprint_bytes']['value'] == 5000 for m in result))
        else:
            self.assertEqual([m[CPU]['value'] for m in result], [20 + i for i in range(len(self.batches))])
        return result

    def test_loose_records_restore_only_chart_values_including_zero(self):
        self.add_point(17)
        self.add_point(0, field='startAbsTime')
        self.write_report()
        self.write_loose()
        original = self.report.read_bytes()
        first, second = self.metrics(self.charts())
        thread = first[THREADS]
        self.assertEqual([thread['value'], second[THREADS]['value']], [17, 0])
        self.assertEqual((thread['unit'], thread['scope'], thread['statistic']), ('count', 'process', 'gauge'))
        self.assertEqual((thread['source'], thread['source_version']), ('pymobiledevice3.sysmontap.threadCount', 'fixture'))
        self.assertEqual((thread['semantic_status'], thread['quality']), ('source_defined_unverified', 'unverified'))
        raw = read_report_rows(self.report, verify_evidence=False)
        self.assertEqual(raw[1:-1], self.batches)
        self.assertEqual(self.report.read_bytes(), original)
        self.assertEqual(self.loose.read_bytes(), self.records)

    def test_zip_rejects_wrong_digest_process_instance_and_native_window_per_point(self):
        self.add_point(11)
        _, point = self.add_point(12)
        point['evidence_refs']['derived'][0]['sha256'] = '0' * 64
        sample, _ = self.add_point(13)
        sample['target']['process_id'] += 1
        sample, _ = self.add_point(14)
        sample['target']['process_instance']['value'] += 1
        sample, _ = self.add_point(15)
        sample['native_window']['end'] += 1
        self.add_point(16)
        self.write_report()
        self.write_zip()
        points = self.metrics(self.charts())
        self.assertEqual([(i, m[THREADS]['value']) for i, m in enumerate(points) if THREADS in m],
                         [(0, 11), (5, 16)])

    def test_wrong_run_source_or_sample_identity_does_not_suppress_later_valid_points(self):
        _, point = self.add_point(11)
        point['evidence_refs']['derived'][0]['run_id'] = 'other'
        _, point = self.add_point(12)
        point['run_id'] = 'other'
        sample, _ = self.add_point(13)
        sample['observation_source'] = 'graphics'
        sample, _ = self.add_point(14)
        sample['sample_id'] = f'{RUN}:0'
        _, point = self.add_point(15)
        point['seq'] = '4'
        _, point = self.add_point(16)
        point['source'] = 'network'
        sample, _ = self.add_point(17)
        self.write_report()
        self.write_loose()
        points = self.metrics(self.charts())
        self.assertEqual([m[THREADS]['value'] for m in points if THREADS in m], [17])
        self.batches[-1]['payload']['samples'].append({**sample, 'sample_id': f'{RUN}:7'})
        self.write_report()
        multiple = self.charts()[-2]['payload']['samples']
        self.assertEqual(len(multiple), 2)
        for item in multiple:
            self.assertNotIn(THREADS, item['metrics'])

    def test_bad_counts_and_malformed_json_leave_gaps(self):
        for value in (True, -1, 2**32, 1.5, '27', None):
            self.add_point(value)
        self.add_point()
        self.add_point(raw=b'{"decoded_process":\n')
        self.add_point(21)
        self.write_report()
        self.write_loose()
        points = self.metrics(self.charts())
        self.assertEqual([m[THREADS]['value'] for m in points if THREADS in m], [21])

    def test_persisted_measurement_and_explicit_gap_take_precedence(self):
        saved = [{'value': 10, 'source': 'recorded'}, {'value': None, 'reason': 'missing threadCount'}]
        for metric in saved:
            sample, _ = self.add_point(99)
            sample['metrics'][THREADS] = metric
        self.write_report()
        self.write_loose()
        self.assertEqual([m[THREADS] for m in self.metrics(self.charts())], saved)

    def test_other_platforms_ignore_nearby_sysmon_evidence(self):
        self.add_point(32)
        self.write_loose()
        for platform in ('harmonyos', 'android'):
            with self.subTest(platform=platform):
                self.write_report(platform)
                self.assertNotIn(THREADS, self.charts()[1]['payload']['samples'][0]['metrics'])

    def test_legacy_stream_reuses_first_packet_columns_and_tracks_sidecar_loss(self):
        sidecar = self.write_legacy_stream({}, {}, {})
        rows = self.charts()
        self.assertEqual([m[THREADS]['value'] for m in self.metrics(rows)], [0, 10, 20])
        self.assertEqual(read_report_rows(self.report, verify_evidence=False)[1:-1], self.batches)
        cache = ReportCache()
        with (
            patch('perfcollect.history.history_chart_cache.MIN_REPORT', 1),
            patch('perfcollect.history.history_chart_cache.tempfile.gettempdir', return_value=str(self.report.parent)),
        ):
            self.assertEqual(json.loads(cache.read(self.report, self.report.stat(), chart_view='compact')), rows)
            sidecar.unlink()
            missing = json.loads(cache.read(self.report, self.report.stat(), chart_view='compact'))
            self.assertTrue(all(THREADS not in m for m in self.metrics(missing)))

    def test_memory_only_stream_requires_matching_observation_before_recovery(self):
        self.write_legacy_stream({}, {'host_observed_monotonic_ns': 42}, {'phys_footprint_bytes': 5020},
                                 {}, memory_only=True)
        self.assertEqual([m.get(THREADS, {}).get('value') for m in self.metrics(self.charts(), memory_only=True)],
                         [0, None, None, 30])

    def test_legacy_stream_rejects_mismatches_and_corrupt_packet_without_losing_next_point(self):
        sidecar = self.write_legacy_stream(
            {}, {'session_id': 'other'}, {'instance': ['uniqueID', 2222]}, {'point_seq': 0},
            {'process_observation': {'native_window': {'start': 1400, 'end': 1499}}},
            {'phys_footprint_bytes': 3000}, {}, {},
        )
        # Preserve byte ranges and valid JSON but invalidate one packet's digest.
        data = sidecar.read_bytes()
        self.assertIn(b'[1111,42,60,5000]', data)
        sidecar.write_bytes(data.replace(b'[1111,42,60,5000]', b'[1111,42,61,5000]'))
        points = self.metrics(self.charts())
        self.assertEqual([(i, m[THREADS]['value']) for i, m in enumerate(points) if THREADS in m],
                         [(0, 0), (7, 70)])

    def test_cache_tracks_evidence_changes_without_a_report_change(self):
        self.add_point(23)
        self.write_report()
        original = self.report.read_bytes()
        cache = ReportCache()

        def read():
            return json.loads(cache.read(self.report, self.report.stat(), chart_view='compact'))

        with (
            patch('perfcollect.history.history_chart_cache.MIN_REPORT', 1),
            patch('perfcollect.history.history_chart_cache.tempfile.gettempdir', return_value=str(self.report.parent)),
            patch.object(platform_export, 'history_chart_body', wraps=platform_export.history_chart_body) as build,
        ):
            self.assertNotIn(THREADS, self.metrics(read())[0])
            self.write_loose()
            first = read()
            self.assertEqual(self.metrics(first)[0][THREADS]['value'], 23)
            self.assertEqual(read(), first)
            self.assertEqual(build.call_count, 2)
            self.loose.write_bytes(b'{}\n')
            self.assertNotIn(THREADS, self.metrics(read())[0])
            self.write_zip()
            self.assertEqual(read(), first)
            self.assertEqual(read(), first)
            self.assertEqual(build.call_count, 4)
            self.bundle.write_bytes(b'broken zip')
            self.assertNotIn(THREADS, self.metrics(read())[0])
        self.assertEqual(self.report.read_bytes(), original)
