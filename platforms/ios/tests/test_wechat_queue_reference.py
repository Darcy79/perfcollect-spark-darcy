import struct
import unittest
from types import SimpleNamespace

from perfcollectios.host_enqueue_native import DLL, HostEnqueueDecoder
from perfcollectios.wechat_queue_reference import QueueSampleReference, roles_from_snapshot
from test_frame_emitter_audit import data, op, row, table
from test_native_activity_realtime import encode_native


ROLES = {'host': {'pid': 10, 'path': '/var/WeChat.app/WeChat', 'instance_sha256': 'a' * 64},
         'system': {'pid': 70, 'path': '/usr/libexec/backboardd', 'instance_sha256': 'b' * 64}}


def push_pairs(reference, start, count, *, identifier='a304', start_tick=0, step=250_000_000):
    entry = {'source_seq': 2, 'observed_host_perf_ns': 100}
    reference.begin_packet(b'data', entry)
    for index in range(count):
        native_tick = start_tick + index * step + 100
        pair = {'host': (native_tick - 1, [2, index * 2 + 1, 'c' * 64]),
                'system': (native_tick, [2, index * 2 + 2, 'c' * 64])}
        reference._pair(('01', identifier, 1), start + index, 99, pair, 1, 1, entry)
    return reference.finish_packet()


class WechatQueueReferenceTests(unittest.TestCase):
    @unittest.skipUnless(DLL.is_file(), 'build the optional Activity DLL')
    def test_real_native_payload_reaches_normal_app_frames_projection(self):
        from perfcollectios.continuous_projection import Binding, Projector
        from perfcollectios.display_frame_evidence import SAMPLE_FORMAT

        insert_format = ('ID is queue ID. surfaceID=%{public, name=surfaceID}#x time=%{public, name=time}f '
                         'sampleGeneration=%{public, name=sampleGeneration}u flags=%{public, name=flags}#x')
        sample_format = SAMPLE_FORMAT.removesuffix(', ...]') + ']'
        columns = (b'process', b'name', b'scope', b'identifier', b'time', b'subsystem',
                   b'category', b'format-string', b'message')
        payload = table(b'os-signpost', columns)

        def event(pid, name, tick, fmt, values):
            args = []
            for value in values:
                tag = b'fixed-decimal' if type(value) is float else b'uint64'
                encoded = struct.pack('<d', value) if type(value) is float else value.to_bytes(4, 'little')
                args.append(data(tag + b'\0') + data(encoded) + op(0x69, 2))
            return (data(pid.to_bytes(4, 'little')) + op(0x69, 1) + data(name + b'\0') +
                    data(b'Process\0') + data(b'\xa3\x04') + encode_native(tick.to_bytes(8, 'little')) +
                    data(b'com.apple.coreanimation\0') + data(b'CAImageQueue\0') +
                    data(fmt.encode() + b'\0') + b''.join(args) + op(0x69, len(args)) + op(2, 0))

        for i in range(5):
            now = 100 + i * 250_000_000
            payload += event(10, b'ImageQueueInsert', now - 1, insert_format, [99, 0.0, i, 0])
            payload += event(70, b'ImageQueueSample', now, sample_format, [99, 0.0, i + 70, i, 99, 117, 0, 100, 0, 100])
        records = []
        def append(name, body, seq):
            records.append((name, body))
            return {'file': name, 'source_seq': seq}
        cfg = {'run_id': 'fixture', 'schema_version': 2, 'storage': {'max_data_bytes': 1 << 20},
               'limits': {'max_selected_rows': 10, 'max_windows': 10}}
        source = SimpleNamespace(source='app_frames', observations=0, append_derived=append,
            archive=SimpleNamespace(config=cfg, budget=SimpleNamespace(count=lambda *args: None)))
        target = {'process_id': 23, 'app_id': 'com.tencent.xin'}
        projector = Projector(source, Binding(target))
        try:
            frame = projector.frame
            frame.enable_wechat_queue_reference(ROLES)
            frame.mapping_notice({'numerator': 1, 'denominator': 1}, 1)
            frame.mapping_notice(None, 2)
            frame.feed(payload, {'source_seq': 3, 'observed_host_perf_ns': 3,
                                 'native_ref': {'file': 'observations.jsonl'}})
        finally:
            projector.close()
        self.assertTrue(records, (projector.frame.wechat_queue_reference.error,
                                  projector.frame.wechat_queue_reference.counts))
        derived, point = records
        self.assertEqual(point[1]['sample']['target']['process_id'], 23)
        self.assertEqual(point[1]['sample']['metrics']['fps.wechat_host_queue_sample'], derived[1]['metric'])
        self.assertEqual(derived[1]['metric']['value'], 4)
        self.assertEqual(len(derived[1]['window']['pairs']), 4)

    def test_bind_exact_bundle_and_both_instances(self):
        rows = [{'name': 'WeChat', 'bundleIdentifier': 'com.tencent.xin', 'realAppName': ROLES['host']['path'],
                 'pid': 10, 'identity': 'a' * 64},
                {'name': 'backboardd', 'realAppName': ROLES['system']['path'], 'pid': 70, 'identity': 'b' * 64}]
        self.assertEqual(roles_from_snapshot(rows, lambda item: item.get('identity')), ROLES)
        self.assertIsNone(roles_from_snapshot([*rows, rows[0]], lambda item: item.get('identity')))
        self.assertIsNone(roles_from_snapshot(rows, lambda item: None))
        without_bundle = [{**rows[0], 'bundleIdentifier': None}, rows[1]]
        self.assertEqual(roles_from_snapshot(without_bundle, lambda item: item.get('identity'), host_pid=10), ROLES)

    def test_closed_window_quality_reference_and_stable_view(self):
        reference = QueueSampleReference(ROLES)
        metric, evidence = push_pairs(reference, 1, 5)[0]
        self.assertEqual(metric['value'], 4)
        self.assertEqual(metric['semantic_status'], 'reference_not_presented_fps')
        self.assertEqual(metric['host']['pid'], 10)
        self.assertEqual(metric['system']['pid'], 70)
        self.assertEqual(metric['view']['summary'], ['mean', 'min', 'max'])
        self.assertEqual(len(evidence['pairs']), 4)
        self.assertEqual(evidence['boundary'][0], 5)
        self.assertEqual(evidence['timebase_ns_per_tick'], [1, 1])

    def test_idle_emits_missing_then_new_queue_can_resume(self):
        reference = QueueSampleReference(ROLES)
        self.assertEqual(push_pairs(reference, 1, 5)[0][0]['value'], 4)
        reference.begin_packet(b'idle', {'observed_host_perf_ns': 4_000_000_100})
        self.assertEqual(reference.finish_packet()[0][0]['reason'], 'queue_idle')
        metric, _ = push_pairs(reference, 1, 5, identifier='a804', start_tick=8_000_000_000)[-1]
        self.assertEqual(metric['value'], 4)
        self.assertEqual(metric['queue']['id_hex'], 'a804')

    def test_competing_queue_and_pid_reuse_do_not_produce_rate(self):
        reference = QueueSampleReference(ROLES)
        self.assertEqual(push_pairs(reference, 1, 5)[0][0]['value'], 4)
        points = push_pairs(reference, 1, 1, identifier='a804', start_tick=1_200_000_000)
        self.assertEqual(points[0][0]['reason'], 'ambiguous_active_queues')
        reference.refresh_roles({**ROLES, 'host': {**ROLES['host'], 'instance_sha256': 'f' * 64}})
        reference.begin_packet(b'data', {'observed_host_perf_ns': 100})
        self.assertEqual(reference.finish_packet()[0][0]['reason'], 'process_instance_changed_or_unavailable')

    def test_mapping_notice_discards_open_window_and_emits_break(self):
        reference = QueueSampleReference(ROLES)
        self.assertEqual(push_pairs(reference, 1, 5)[0][0]['value'], 4)
        reference.mapping_notice({'numerator': 1, 'denominator': 1}, 2)
        reference.begin_packet(b'data', {'observed_host_perf_ns': 200})
        metric, evidence = reference.finish_packet()[0]
        self.assertIsNone(evidence)
        self.assertEqual(metric['reason'], 'time_mapping_changed')
        self.assertEqual(reference.events, [])

    def test_projection_keeps_cpu_target_and_exact_source_metric(self):
        from perfcollectios.continuous_projection import Binding, Projector
        records = []

        def append(name, body, seq):
            records.append((name, body, seq))
            return {'file': name, 'source_seq': seq}

        cfg = {'run_id': 'fixture', 'schema_version': 2, 'storage': {'max_data_bytes': 1 << 20},
               'limits': {'max_selected_rows': 10, 'max_windows': 10}}
        source = SimpleNamespace(source='app_frames', observations=0, append_derived=append,
            archive=SimpleNamespace(config=cfg, budget=SimpleNamespace(count=lambda *args: None)))
        target = {'process_id': 23, 'app_id': 'com.tencent.xin'}
        projector = Projector(source, Binding(target))
        try:
            points = push_pairs(QueueSampleReference(ROLES), 1, 5)
            projector.frame.publish_queue_reference(points, {'source_seq': 2, 'observed_host_perf_ns': 3,
                                                             'native_ref': {'file': 'observations.jsonl'}})
        finally:
            projector.close()
        window_record = records[0][1]
        sample = records[1][1]['sample']
        self.assertEqual(sample['target'], target)
        self.assertEqual(sample['metrics']['fps.wechat_host_queue_sample'], window_record['metric'])
        self.assertEqual(sample['native_window'], window_record['window'])
        self.assertEqual(sample['metrics']['fps.wechat_host_queue_sample']['host']['pid'], 10)
        self.assertEqual(source.observations, 1)

    @unittest.skipUnless(DLL.is_file(), 'build the optional Activity DLL')
    def test_same_native_vm_routes_reference_while_primary_uses_selected_webcontent(self):
        primary, reference, failed = [], [], []
        with HostEnqueueDecoder(23, input_quota=1024 * 1024, selected_quota=10, on_row=primary.append,
                                on_enqueue=lambda row: None, enqueue_failed=failed.append) as decoder:
            decoder.disable_enqueue()
            decoder.enable_queue_reference(10, 70, reference.append, failed.append)
            payload = (table(b'os-signpost', (b'process', b'name')) +
                       row(0, 23, b'PresentedFrameStats') +
                       row(0, 10, b'ImageQueueInsert') +
                       row(0, 70, b'ImageQueueSample') +
                       row(0, 23, b'ImageQueueInsert') +
                       row(0, 73, b'ImageQueueSample'))
            decoder.feed(payload, 1)
            decoder.finish()
            self.assertEqual(decoder.metrics()['selected_rows'], 1)
        self.assertEqual(len(primary), 1)
        self.assertEqual([item['values'][1].rstrip(b'\0') for item in reference],
                         [b'ImageQueueInsert', b'ImageQueueSample'])
        self.assertEqual(failed, [])

    @unittest.skipUnless(DLL.is_file(), 'build the optional Activity DLL')
    def test_reference_callback_budget_does_not_truncate_primary(self):
        primary, reference, failed = [], [], []
        with HostEnqueueDecoder(23, input_quota=1024 * 1024, selected_quota=10, on_row=primary.append,
                                on_enqueue=lambda row: None, enqueue_failed=failed.append) as decoder:
            decoder.disable_enqueue()
            decoder.enable_queue_reference(10, 70, reference.append, failed.append)
            payload = (table(b'os-signpost', (b'process', b'name')) +
                       row(0, 10, b'ImageQueueInsert') * 513 +
                       row(0, 23, b'PresentedFrameStats'))
            decoder.feed(payload, 1)
            self.assertEqual(decoder.queue_reference_overflow(decoder.vm), 1)
            self.assertEqual(decoder.metrics()['selected_rows'], 1)
        self.assertEqual(len(reference), 512)
        self.assertEqual(len(primary), 1)
        self.assertEqual(failed, [])
