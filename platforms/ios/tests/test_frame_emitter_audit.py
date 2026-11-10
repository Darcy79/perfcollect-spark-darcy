import asyncio
import hashlib
import importlib.util
from pathlib import Path
import unittest

from test_native_activity_decoder import op, push

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('probe_frame_emitters', ROOT / 'tools/probe_frame_emitters.py')
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def data(value):
    return push(value)[0]


def table(name, columns):
    return (data(b'x') + data(b'y') + data(name + b'\0') +
            b''.join(data(column + b'\0') for column in columns) + op(0x69, len(columns)) + op(1))


def row(table_id, pid, event, tuple_pid=True):
    return (data(pid.to_bytes(4, 'little')) + (op(0x69, 1) if tuple_pid else b'') +
            data(event + b'\0') + op(2, table_id))


class FrameEmitterAuditTests(unittest.TestCase):
    def test_optional_enqueue_callback_failure_keeps_reviewed_primary_rows(self):
        from perfcollectios.host_enqueue_native import HostEnqueueDecoder

        primary, failed = [], []
        def fail_enqueue(row):
            raise OSError('fixture optional storage error')
        with HostEnqueueDecoder(7485, input_quota=1024*1024, selected_quota=10,
                                on_row=primary.append, on_enqueue=fail_enqueue, enqueue_failed=failed.append) as decoder:
            stream = (table(b'os-signpost', (b'process', b'name')) +
                      row(0, 7485, b'ImageQueueInsert') +
                      row(0, 7485, b'PresentedFrameStats') +
                      row(0, 7485, b'ImageQueueInsert'))
            decoder.feed(stream)
            decoder.finish()
            self.assertEqual(decoder.metrics()['selected_rows'], 1)
            self.assertEqual(decoder.enqueue_omitted(), 1)
        self.assertEqual(len(primary), 1)
        self.assertEqual([type(error) for error in failed], [OSError])

    def test_unknown_sample_template_keeps_two_bounded_scalar_examples(self):
        evidence = audit.QueueEvidence()
        evidence.payload(2, b'fixture')
        row = {'columns': ['name', 'subsystem', 'category', 'format-string', 'message'],
               'values': [b'ImageQueueSample\0', b'com.apple.coreanimation\0', b'CAImageQueue\0',
                          b'system format not in the reviewed profile\0',
                          [[b'uint64\0', b'\x01' * 128], [b'narrative-text\0', b'private text']]],
               'native_row_in_payload': 1}
        row['columns'] += ['identifier', 'scope', 'time']
        row['values'] += [b'\xa8\x04', b'Process\0', (55).to_bytes(8, 'little')]
        for _ in range(3):
            evidence.accept(row)
        sample = evidence.summary()['unknown_format_examples'][0]
        self.assertEqual(sample['examples'][0]['identifier_hex'], 'a804')
        self.assertEqual(sample['examples'][0]['scope_hex'], '50726f6365737300')
        self.assertEqual(sample['examples'][0]['native_tick'], '55')
        self.assertEqual((sample['event'], sample['rows'], len(sample['examples'])), ('ImageQueueSample', 3, 2))
        scalar = sample['examples'][0]['selected_scalar_args'][0]
        self.assertEqual((scalar['value_bytes'], len(bytes.fromhex(scalar['value_hex_prefix']))), (128, 96))
        self.assertEqual(len(sample['examples'][0]['selected_scalar_args']), 1)

    def test_exact_wechat_sample_variant_preserves_native_hash_and_ten_fields(self):
        from perfcollectios.display_frame_evidence import SAMPLE_FORMAT
        from perfcollectios.frame_queue_evidence import SAMPLE_NO_ELLIPSIS_SHA256

        evidence = audit.QueueEvidence()
        evidence.payload(4, b'fixture')
        evidence.mapping(2, {'mach_continuous': 0, 'numerator': 125, 'denominator': 3})
        self.assertTrue(SAMPLE_FORMAT.endswith(', ...]'))
        template = SAMPLE_FORMAT.removesuffix(', ...]') + ']'
        self.assertEqual(hashlib.sha256(template.encode()).hexdigest(), SAMPLE_NO_ELLIPSIS_SHA256)

        def sample_row(row_number, template, scalars):
            tags = [b'uint64-hex-lowercase', b'fixed-decimal', b'uint64-hex-lowercase', b'uint64'] + [
                b'uint64-hex-lowercase', b'uint64'] * 3
            return {'columns': ['name', 'subsystem', 'category', 'format-string', 'message',
                                'time', 'identifier', 'scope', 'process', 'event-type'],
                    'values': [b'ImageQueueSample\0', b'com.apple.coreanimation\0', b'CAImageQueue\0',
                               template.encode() + b'\0',
                               [[tag + b'\0', bytes.fromhex(value)] for tag, value in zip(tags, scalars, strict=True)],
                               b'\x01' + bytes(7), b'\xa3\x04', b'Process\0', [b'\x46'], b'Event\0'],
                    'native_row_in_payload': row_number}

        first = 'c600 191bcd7a3b0a164100 db2bbc00 f3510000 c600 7500 c500 6400 c400 6400'.split()
        second = 'c500 4feade8b3b0a164100 dd2bbc00 f4510000 c600 6400 c500 7500 c400 6400'.split()
        evidence.accept(sample_row(11, template, first))
        evidence.accept(sample_row(106, template, second))
        evidence.accept(sample_row(107, template + ' ', second))
        self.assertEqual(evidence.counts['ImageQueueSample.exact_profile_fields'], 2)
        self.assertEqual(evidence.counts['ImageQueueSample.unregistered_format'], 1)
        keys = ('surfaceID', 'updateSeed', 'queueGeneration', 'sample0State', 'sample1State', 'sample2State')
        self.assertEqual([tuple(row['fields'][key] for key in keys) for row in evidence.rows],
                         [(198, 12331995, 20979, 117, 100, 100), (197, 12331997, 20980, 100, 117, 100)])
        for row in evidence.rows:
            self.assertEqual(row['format_sha256'], SAMPLE_NO_ELLIPSIS_SHA256)
            self.assertEqual((row['identifier_hex'], row['scope_hex'], row['time_mapping_seq']),
                             ('a304', '50726f6365737300', 2))
        self.assertFalse(evidence.summary()['presentation_verified'])

    def test_enqueue_projection_uses_only_complete_windows_of_each_generation(self):
        evidence = audit.QueueEvidence()
        evidence.mapping(1, {'mach_continuous': 0, 'numerator': 1_000_000, 'denominator': 1})
        for gen, start in ((3, 0), (8, 2000)):
            for tick in (start, start + 500, start + 900, start + 1000, start + 1500):
                evidence.rows.append({'event': 'ImageQueueInsert', 'pid': 7493, 'scope_hex': '00',
                                      'identifier_hex': 'aa', 'time_mapping_seq': 1,
                                      'native_tick': str(tick), 'event_type': 'Event',
                                      'fields': {'sampleGeneration': gen}, 'source_seq': 2,
                                      'native_row': len(evidence.rows) + 1, 'source_payload_sha256': 'hash'})
        result = evidence.insert_windows({'pid': 7493, 'instance': {'uniqueID': 42}}, 10)
        self.assertEqual(result['stage'], 'enqueue')
        self.assertEqual([w['first_sample_generation'] for w in result['windows']], [3, 8])
        self.assertEqual([w['event_count'] for w in result['windows']], [3, 3])
        self.assertEqual([w['interval_count'] for w in result['windows']], [2, 2])
        self.assertEqual(evidence.insert_windows({'pid': 7493, 'instance': {'uniqueID': 42}}, 11)['windows'], [])

    def test_snapshot_rejects_stale_target_but_retains_bounded_current_candidates(self):
        from pymobiledevice3.dtx.ns_types import NSDate

        rows = [{'pid': 7485, 'name': 'WebContent', 'realAppName': '/known/path', 'startDate': NSDate(2.5)},
                {'pid': 7490, 'name': 'GPU', 'startAbsTime': 100}, {'pid': 500, 'name': 'Other'}]
        expected = {'name': 'WebContent', 'path': '/known/path', 'instance': {'startDate_cocoa_seconds': 2.5}}
        snapshot = audit.refresh_candidates(rows, 7485, [7485, 7477], {'GPU'}, expected)
        self.assertEqual([row['pid'] for row in snapshot['candidates']], [7485, 7490])
        self.assertEqual(snapshot['missing_requested_candidate_pids'], [7477])
        stale = {**expected, 'instance': {'startDate_cocoa_seconds': 2.25}}
        with self.assertRaises(audit.ProcessSnapshotError) as exc:
            audit.refresh_candidates(rows, 7485, [7485], {'GPU'}, stale)
        self.assertEqual(exc.exception.code, 'target_identity_mismatch')
        self.assertEqual(exc.exception.snapshot['target']['instance']['startDate_cocoa_seconds'], 2.5)

    def test_queue_roles_require_the_same_named_instance_in_both_snapshots(self):
        target = {'pid': 7485, 'name': 'WebContent', 'instance': {'startAbsTime': 1}}
        host = {'pid': 7493, 'name': 'WeChat', 'instance': {'startAbsTime': 2}}
        board = {'pid': 70, 'name': 'backboardd', 'instance': {'startAbsTime': 3}}
        before = {'candidates': [target, host, board]}
        after = {'candidates': [target, {**host, 'instance': {'startAbsTime': 4}}]}
        self.assertEqual(audit.queue_instance_matches(before, before, [7485, 7493, 70]),
                         {7485: True, 7493: True, 70: True})
        self.assertEqual(audit.queue_instance_matches(before, after, [7485, 7493, 70]),
                         {7485: True, 7493: False, 70: False})

    @unittest.skipUnless(audit.DLL.is_file(), 'build the isolated diagnostic DLL first')
    def test_distinguishes_other_emitter_and_production_filter_miss(self):
        with audit.AuditDecoder(7485, [7485, 7472, 7477]) as decoder:
            stream = (table(b'os-signpost', (b'process', b'name')) +
                      table(b'os-signpost-arg', (b'process', b'event-name')) +
                      row(0, 7485, b'PresentedFrameStats') +
                      row(0, 7472, b'PresentedFrameStats') +
                      row(0, 7477, b'ImageQueueSample') +
                      row(0, 7485, b'PresentedFrameStats', tuple_pid=False) +
                      row(1, 7485, b'PresentedFrameStats') +
                      row(0, 23, b'FrameUpdate') +
                      row(0, 7485, b'PrivateOtherEvent'))
            decoder.feed(stream[:61], 1)
            decoder.feed(stream[61:], 2)
            decoder.finish()
            result = decoder.summary()
        self.assertEqual(result['production_target_rows'], 1)
        self.assertEqual(result['vm']['rows'], 7)
        self.assertEqual([(row['pid'], row['pid_shape'], row['alternative_name_column']) for row in
                          result['candidate_hits']],
                         [(7485, 'tuple_first_u64', False), (7472, 'tuple_first_u64', False),
                          (7477, 'tuple_first_u64', False), (7485, 'scalar_pid', False),
                          (7485, 'tuple_first_u64', True)])
        self.assertEqual(result['other_hits'][0]['pid'], 23)
        self.assertNotIn('PrivateOtherEvent', str(result))


class DiagnosticStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_queue_end_requires_successful_owned_close(self):
        class QueueShutDown(Exception):
            pass

        class Adapter:
            async def read(self):
                raise QueueShutDown()

        async def close(error=None):
            await asyncio.sleep(0)
            if error is not None:
                raise error

        self.assertEqual(await audit.drain_activity(Adapter(), asyncio.create_task(close())), (0, True))
        with self.assertRaisesRegex(ConnectionError, 'wire ended'):
            await audit.drain_activity(Adapter(), asyncio.create_task(close(ConnectionError('wire ended'))))
