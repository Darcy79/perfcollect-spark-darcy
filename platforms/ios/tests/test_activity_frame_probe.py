from private_replay_refs import private_reference
import asyncio
from dataclasses import dataclass, make_dataclass
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from perfcollectios import activity_frame_probe as probe


@dataclass
class FakeRow:
    process: int
    thread: int
    time: bytes
    name: str
    event_type: str
    subsystem: str
    category: str
    message_type: str
    format_string: str
    message: str
    sender_image_path: str
    device_time: object = None


class FakeParser:
    def __init__(self, rows=None):
        self.rows = rows or {}
        self.calls = 0

    def parse(self, payload):
        self.calls += 1
        if payload == b'parse-error':
            raise probe.ProbeError('parse_error', 'synthetic malformed opcode', stage='parse')
        values = self.rows.get(payload, [])
        result = []
        for value in values:
            row = value if isinstance(value, FakeRow) else row_for(**value)
            result.append((row, {'process': None if row.process is None else bytes([row.process]),
                                 'thread': bytes([row.thread])}))
        return result


class FakeSession:
    def __init__(self, provider, limits, messages=(), parser=None, close_error=False):
        self.limits = limits
        self.messages = list(messages)
        self.parser = parser or FakeParser()
        self.close_error = close_error
        self.started = 0
        self.closed = 0
        self.reads = 0

    async def start(self):
        self.started += 1

    async def read(self):
        self.reads += 1
        if not self.messages:
            await asyncio.sleep(60)
        item = self.messages.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self):
        self.closed += 1
        if self.close_error:
            raise RuntimeError('synthetic close failure')


def row_for(**changes):
    values = {'process': 123, 'thread': 9, 'time': b'\x01\x02', 'name': 'routine',
              'event_type': 'signpost', 'subsystem': 'test', 'category': 'test',
              'message_type': 'default', 'format_string': 'private format',
              'message': 'private message', 'sender_image_path': '/private/app'}
    values.update(changes)
    return FakeRow(**values)


def config(root, **changes):
    value = {'execute': True, 'allow_all_process': True, 'review': 'public-review-20261029',
             'app_id': private_reference('capture_case_1'), 'pid': 123, 'output': str(Path(root) / 'capture'),
             'transport': {'kind': 'usb', 'serial': 'synthetic-serial'}, 'synthetic': True,
             'limits': {'duration_s': .06}}
    value.update(changes)
    return value


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines()]


def _sleeping_worker(config, result_queue):
    time.sleep(30)


class ActivityFrameProbeTests(unittest.TestCase):
    def test_describe_has_no_sdk_device_or_network_side_effect(self):
        before = set(sys.modules)
        with mock.patch.object(probe, 'verify_sdk_contract', side_effect=AssertionError('SDK check called')), \
             mock.patch.object(probe, '_open_real_provider', side_effect=AssertionError('device called')):
            value = probe.describe()
        self.assertFalse(value['sdk_imported'])
        self.assertFalse(value['device_commands'])
        self.assertFalse(value['network_calls'])
        self.assertEqual(value['app_fps'], 'not_proven')
        self.assertFalse(any(name.startswith('pymobiledevice3') for name in set(sys.modules) - before))

    def test_cli_describe_is_default_and_does_not_load_sdk(self):
        tool = Path(__file__).resolve().parents[1] / 'tools' / 'probe_activity_frames.py'
        code = ("import json,runpy,sys;sys.argv=[sys.argv[1]];runpy.run_path(sys.argv[0],run_name='__main__');"
                "assert not any(x.startswith('pymobiledevice3') for x in sys.modules)")
        result = subprocess.run([sys.executable, '-B', '-c', code, str(tool)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_capture_authorization_is_mandatory(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root)
            del value['allow_all_process']
            with self.assertRaises(ValueError):
                probe.validate_capture(value)
            value = config(root, transport={'kind': 'usb'})
            with self.assertRaises(ValueError):
                probe.validate_capture(value)
            value = config(root, transport={'kind': 'rsd', 'host': 'localhost'})
            with self.assertRaises(ValueError):
                probe.validate_capture(value)

    def test_limits_only_allow_smaller_bounded_values(self):
        with self.assertRaises(ValueError):
            probe.Limits(duration_s=10.1)
        with self.assertRaises(ValueError):
            probe.Limits(total_bytes=17 * 1024**2)
        with self.assertRaises(ValueError):
            probe.Limits(receive_queue=3)
        self.assertEqual(probe.Limits(duration_s=.01).duration_s, .01)

    def test_one_session_first_event_visible_before_capture_finishes(self):
        async def scenario(root):
            made = []
            emitted = asyncio.Event()

            def factory(provider, limits):
                session = FakeSession(provider, limits, [('data', b'one')], FakeParser({b'one': [{}]}))
                made.append(session)
                return session

            task = asyncio.create_task(probe.run_capture(config(root), session_factory=factory,
                                                           emit=lambda event: emitted.set()))
            await asyncio.wait_for(emitted.wait(), 1)
            self.assertFalse(task.done())
            self.assertEqual(len(read_jsonl(Path(root) / 'capture' / 'events.jsonl')), 1)
            manifest = await task
            self.assertEqual(made[0].started, 1)
            self.assertEqual(made[0].closed, 1)
            self.assertEqual(manifest['counts']['rows'], 1)
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_raw_reference_matches_persisted_bytes_and_notice_is_decoded_only(self):
        payload = b'opaque\x00DTX'
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [('data', payload), ('plist', {'notice': 'ack', 'secret': 'secret-value-not-persisted'})]), emit=lambda e: None))
            output = Path(root) / 'capture'
            self.assertEqual((output / 'payloads.bin').read_bytes(), payload)
            index = read_jsonl(output / 'payloads.jsonl')
            self.assertEqual(index[0]['raw_ref']['sha256'], hashlib.sha256(payload).hexdigest())
            self.assertEqual(index[0]['raw_ref']['offset'], 0)
            self.assertIsNone(index[1]['raw_ref'])
            self.assertNotIn('secret-value-not-persisted', (output / 'payloads.jsonl').read_text(encoding='utf-8'))
            self.assertEqual(manifest['counts']['decoded_notifications'], 1)
            self.assertFalse(manifest['sdk_imported'])
            self.assertFalse(manifest['device_commands'])
            self.assertFalse(manifest['network_calls'])
            self.assertEqual(manifest['real_device_validation'], 'synthetic_only')

    def test_time_mapping_preserves_native_values_without_conversion(self):
        notice = {'notice': 'Time Mapping', 'info': {
            'DTActivityTraceTapDeviceMachContinuousTimeKey': 999,
            'DTActivityTraceTapDeviceTimeIntervalSince1970Key': 1234.5,
            'DTActivityTraceTapDeviceMachTimebaseNumeratorKey': 125,
            'DTActivityTraceTapDeviceMachTimebaseDenominatorKey': 3}}
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [('plist', notice), ('data', b'row')], FakeParser({b'row': [{}]})), emit=lambda e: None))
            event = read_jsonl(Path(root) / 'capture' / 'events.jsonl')[0]
            self.assertEqual(manifest['time_mappings'][0]['values']['mach_continuous'], 999)
            self.assertEqual(event['time_mapping_ref']['message_seq'], 1)
            self.assertEqual(event['raw_time']['hex'], '0102')
            self.assertEqual(event['clock_conversion'], 'not_performed_raw_native_time_only')

    def test_pid_match_and_lexical_candidate_do_not_prove_app_frames(self):
        parser = FakeParser({b'row': [{'name': 'CAAnimation frame present', 'process': 123}]})
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'row')], parser), emit=lambda e: None))
            event = read_jsonl(Path(root) / 'capture' / 'events.jsonl')[0]
            self.assertTrue(event['target_pid_match'])
            self.assertEqual(event['target_pid_match_reason'], 'pid_field_match_only_not_process_instance')
            self.assertTrue(event['lexical_frame_candidate'])
            self.assertEqual(event['process_instance'], 'unknown')
            self.assertEqual(event['target_exit_observed'], 'unknown')
            self.assertEqual(event['pid_reuse_observed'], 'unknown')
            self.assertEqual(event['render_owner'], 'unknown')
            self.assertFalse(manifest['attribution_usable'])
            self.assertEqual(manifest['app_fps'], 'not_proven')

    def test_private_message_format_and_path_contents_are_not_recorded(self):
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'row')], FakeParser({b'row': [{}]})), emit=lambda e: None))
            text = (Path(root) / 'capture' / 'events.jsonl').read_text(encoding='utf-8')
            self.assertNotIn('private format', text)
            self.assertNotIn('private message', text)
            self.assertNotIn('/private/app', text)

    def test_single_message_budget_preserves_previous_confirmed_prefix(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root, limits={'duration_s': .06, 'message_bytes': 4})
            manifest = asyncio.run(probe.run_capture(value, session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'ok'), ('data', b'too-large')]), emit=lambda e: None))
            self.assertEqual(manifest['status'], 'failed')
            self.assertEqual(manifest['error']['code'], 'budget_exceeded')
            self.assertEqual((Path(root) / 'capture' / 'payloads.bin').read_bytes(), b'ok')
            self.assertTrue(manifest['confirmed_prefix_preserved'])

    def test_total_raw_budget(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root, limits={'duration_s': .06, 'total_bytes': 5})
            manifest = asyncio.run(probe.run_capture(value, session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'123'), ('data', b'456')]), emit=lambda e: None))
            self.assertEqual(manifest['error']['code'], 'budget_exceeded')
            self.assertEqual(manifest['raw_bytes'], 3)

    def test_row_budget(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root, limits={'duration_s': .06, 'rows': 1})
            parser = FakeParser({b'rows': [{}, {}]})
            manifest = asyncio.run(probe.run_capture(value, session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'rows')], parser), emit=lambda e: None))
            self.assertEqual(manifest['error']['code'], 'budget_exceeded')
            self.assertEqual(manifest['counts']['rows'], 1)
            self.assertEqual(len(read_jsonl(Path(root) / 'capture' / 'events.jsonl')), 1)

    def test_string_budget(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root, limits={'duration_s': .06, 'string_bytes': 3})
            parser = FakeParser({b'row': [{'name': 'longer-than-budget'}]})
            manifest = asyncio.run(probe.run_capture(value, session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'row')], parser), emit=lambda e: None))
            self.assertEqual(manifest['error']['code'], 'budget_exceeded')
            self.assertEqual(manifest['error']['stage'], 'summarize')

    def test_parser_receives_stack_table_and_queue_budget_contract(self):
        seen = []

        def factory(provider, limits):
            seen.append(limits)
            return FakeSession(provider, limits)
        with tempfile.TemporaryDirectory() as root:
            value = config(root, limits={'duration_s': .02, 'parser_stack': 7, 'parser_tables': 3})
            asyncio.run(probe.run_capture(value, session_factory=factory, emit=lambda e: None))
        self.assertEqual(seen[0].parser_stack, 7)
        self.assertEqual(seen[0].parser_tables, 3)
        self.assertEqual(seen[0].receive_queue, 2)
        self.assertEqual(seen[0].service_queue, 2)

    def test_actual_sdk_table_reset_preserves_all_bounded_containers(self):
        limits = probe.Limits(parser_stack=2, parser_tables=2, string_bytes=3, parser_string_bytes=3)
        tap = probe._make_sdk_session(None, limits).tap
        table = SimpleNamespace(columns=['process', 'thread', 'time'])
        tap.tables.append(table)
        tap._handle_sentinel(0)
        tap._handle_sentinel(0)
        with self.assertRaises(probe.ProbeError):
            tap._handle_sentinel(0)
        generation = tap.generation
        tap._handle_table_reset(0x64)
        self.assertEqual(tap.generation, generation + 1)
        self.assertEqual(len(tap.stack), 0)
        self.assertEqual(tap.stack.maximum, 2)
        self.assertIs(tap.tables[0], table)
        self.assertEqual(tap.tables.maximum, 2)
        tap._handle_sentinel(0)
        tap._handle_sentinel(0)
        with self.assertRaises(probe.ProbeError):
            tap._handle_sentinel(0)
        tap._handle_table_reset(0x64)
        tap.stack.append(b'123')
        with self.assertRaises(probe.ProbeError):
            tap.stack.append(b'1234')

    def test_actual_sdk_opcode_reset_cannot_bypass_stack_budget(self):
        session = probe._make_sdk_session(None, probe.Limits(parser_stack=1))
        payload = b'\x00\x64\x00\x68\x00\x64\x00\x68'
        self.assertEqual(session.parser.parse(payload), [])
        self.assertEqual(len(session.tap.stack), 1)
        self.assertEqual(session.tap.stack.maximum, 1)
        with self.assertRaises(probe.ProbeError):
            session.parser.parse(b'\x00\x68')

    def test_actual_sdk_native_fields_are_snapshotted_per_row(self):
        session = probe._make_sdk_session(None, probe.Limits())
        row_type = make_dataclass('NativeFixtureRow', [('process', object), ('thread', object), ('time', object)])
        session.tap.tables.append(SimpleNamespace(columns=['process', 'thread', 'time'], row_class=row_type))
        session.tap.stack.extend([(b'{',), (b'\x09',), b'\x01', (b'|',), (b'\x0a',), b'\x02'])

        def rows():
            yield session.tap._handle_end_row(0)
            yield session.tap._handle_end_row(0)
        session.tap._parse = rows
        parsed = session.parser.parse(b'fixture')
        self.assertEqual([row.process for row, native in parsed], [124, 123])
        self.assertEqual(parsed[0][1]['process'], (b'|',))
        self.assertEqual(parsed[1][1]['process'], (b'{',))
        first = probe._summarize_row(parsed[0][0], parsed[0][1], 1, {'seq': 1}, None, 123, probe.Limits())
        second = probe._summarize_row(parsed[1][0], parsed[1][1], 2, {'seq': 2}, None, 123, probe.Limits())
        self.assertEqual(first['native_process_before_sdk_coercion'][0]['hex'], '7c')
        self.assertEqual(second['native_process_before_sdk_coercion'][0]['hex'], '7b')
        self.assertEqual(first['raw_ref'], {'seq': 1})
        self.assertEqual(second['raw_ref'], {'seq': 2})

    def test_actual_sdk_native_none_and_missing_field_remain_distinct(self):
        session = probe._make_sdk_session(None, probe.Limits())
        row_type = make_dataclass('NativeNoneRow', [('process', object), ('thread', object), ('time', object)])
        session.tap.tables.append(SimpleNamespace(columns=['process', 'thread', 'time'], row_class=row_type))
        session.tap.stack.extend([None, (b'\x09',), b'\x01'])
        session.tap._parse = lambda: iter([session.tap._handle_end_row(0)])
        row, native = session.parser.parse(b'fixture')[0]
        summary = probe._summarize_row(row, native, 1, None, None, 123, probe.Limits())
        self.assertEqual(row.process, 0)
        self.assertIsNone(summary['native_process_before_sdk_coercion'])
        self.assertEqual(summary['native_field_presence']['process'], 'observed')
        missing = probe._summarize_row(row, {}, 2, None, None, 123, probe.Limits())
        self.assertEqual(missing['native_field_presence']['process'], 'missing')

    def test_stop_preserves_saved_point_and_does_not_reconnect(self):
        class Stop:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls > 1
        with tempfile.TemporaryDirectory() as root:
            sessions = []

            def factory(provider, limits):
                session = FakeSession(provider, limits, [('data', b'row')], FakeParser({b'row': [{}]}))
                sessions.append(session)
                return session
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=factory,
                                                       stop_event=Stop(), emit=lambda e: None))
            self.assertEqual(manifest['status'], 'completed')
            self.assertEqual(manifest['counts']['rows'], 1)
            self.assertEqual((len(sessions), sessions[0].started, sessions[0].closed), (1, 1, 1))

    def test_parse_failure_is_diagnostic_and_raw_is_retained(self):
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [('data', b'parse-error')]), emit=lambda e: None))
            self.assertEqual(manifest['status'], 'failed')
            self.assertEqual(manifest['counts']['parse_errors'], 1)
            self.assertEqual((Path(root) / 'capture' / 'payloads.bin').read_bytes(), b'parse-error')

    def test_close_failure_is_not_hidden(self):
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, close_error=True), emit=lambda e: None))
            self.assertEqual(manifest['status'], 'failed')
            self.assertEqual(manifest['close']['status'], 'failed')
            self.assertIn('synthetic close failure', manifest['close']['errors'][0]['reason'])

    def test_source_eof_is_not_silently_called_complete(self):
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [EOFError('synthetic eof')]), emit=lambda e: None))
            self.assertEqual(manifest['status'], 'source_closed')
            self.assertEqual(manifest['error']['code'], 'source_eof')
            self.assertEqual(manifest['loss_or_drop'], 'unknown')

    def test_sdk_queue_shutdown_is_source_closed_not_parser_success(self):
        queue_shutdown = type('QueueShutDown', (Exception,), {})
        with tempfile.TemporaryDirectory() as root:
            manifest = asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(
                p, l, [queue_shutdown('synthetic shutdown')]), emit=lambda e: None))
            self.assertEqual(manifest['status'], 'source_closed')
            self.assertEqual(manifest['error']['code'], 'source_eof')
            self.assertEqual(manifest['app_fps'], 'not_proven')

    def test_channel_hook_bounds_queue_and_uses_serial_dispatch(self):
        class FakeChannel:
            def __init__(self):
                self._queue = asyncio.Queue()
                self._closed = False
                self.handled = []

            async def _reader_loop(self):
                raise AssertionError('replaced')

            async def _handle_message(self, message):
                self.handled.append(message)
                await asyncio.sleep(0)

            def _shutdown(self, reason):
                self._closed = True

        async def scenario():
            with probe._serial_channel_dispatch(FakeChannel, 2):
                channel = FakeChannel()
                self.assertEqual(channel._queue.maxsize, 2)
                await channel._queue.put(1)
                await channel._queue.put(2)
                self.assertTrue(channel._queue.full())
                with self.assertRaises(asyncio.QueueFull):
                    channel._queue.put_nowait(3)
                self.assertEqual(channel._queue.qsize(), 2)
                reader = asyncio.create_task(channel._reader_loop())
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertEqual(channel.handled, [1, 2])
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass
            self.assertNotEqual(FakeChannel._reader_loop, channel._reader_loop)
        asyncio.run(scenario())

    def test_parent_deadline_terminates_only_worker_and_reports_timeout(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root)
            started = time.monotonic()
            with mock.patch.object(probe, 'PARENT_DEADLINE_S', .25), \
                 mock.patch.object(probe, '_worker_entry', _sleeping_worker):
                result = probe.run_with_parent_deadline(value)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(result['error']['code'], 'parent_deadline')
            self.assertTrue((Path(root) / 'capture' / 'manifest.parent-timeout.json').exists())

    def test_parent_existing_directory_and_reports_keep_exact_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root)
            value.pop('synthetic')
            output = Path(value['output'])
            output.mkdir()
            report = output / 'manifest.parent-timeout.json'
            temporary = output / 'manifest.parent-timeout.json.tmp'
            marker = output / 'user-evidence'
            report.write_bytes(b'old-report')
            temporary.write_bytes(b'old-temp')
            marker.write_bytes(b'old-evidence')
            before = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in (report, temporary, marker)}
            with mock.patch.object(probe.multiprocessing, 'get_context') as get_context:
                result = probe.run_with_parent_deadline(value)
            get_context.assert_not_called()
            self.assertEqual(result['error']['code'], 'output_create_failed')
            self.assertFalse(result['sdk_imported'])
            self.assertFalse(result['device_commands'])
            self.assertEqual(result['output_report']['status'], 'not_written')
            self.assertEqual(before, {path: hashlib.sha256(path.read_bytes()).hexdigest()
                                      for path in (report, temporary, marker)})

    def test_parent_timeout_facts_usb_rsd_synthetic_and_real(self):
        cases = ('usb-real', 'rsd-real', 'usb-synthetic')
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                value = config(root)
                if case == 'rsd-real':
                    value['transport'] = {'kind': 'rsd', 'host': '192.0.2.1', 'port': 12345}
                if case.endswith('real'):
                    value.pop('synthetic')
                process = mock.Mock()
                process.is_alive.return_value = True
                result_queue = mock.Mock()
                context = mock.Mock()
                context.Process.return_value = process
                context.Queue.return_value = result_queue
                with mock.patch.object(probe.multiprocessing, 'get_context', return_value=context), \
                     mock.patch.object(probe, 'PARENT_DEADLINE_S', 0):
                    result = probe.run_with_parent_deadline(value)
                expected = False if case.endswith('synthetic') else 'unknown'
                self.assertEqual(result['sdk_imported'], expected)
                self.assertEqual(result['device_commands'], expected)
                self.assertEqual(result['network_calls'], expected)
                self.assertEqual(result['output_report']['status'], 'written_exclusive')
                report = json.loads((Path(value['output']) / 'manifest.parent-timeout.json').read_text(encoding='utf-8'))
                self.assertEqual(report['sdk_imported'], expected)

    def test_parent_timeout_never_overwrites_same_name_tmp_or_report(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root)
            value.pop('synthetic')
            output = Path(value['output'])
            report = output / 'manifest.parent-timeout.json'
            temporary = output / 'manifest.parent-timeout.json.tmp'

            def inject_foreign_files():
                report.write_bytes(b'foreign-report')
                temporary.write_bytes(b'foreign-temp')
            process = mock.Mock()
            process.is_alive.return_value = True
            process.start.side_effect = inject_foreign_files
            context = mock.Mock()
            context.Process.return_value = process
            context.Queue.return_value = mock.Mock()
            with mock.patch.object(probe.multiprocessing, 'get_context', return_value=context), \
                 mock.patch.object(probe, 'PARENT_DEADLINE_S', 0):
                result = probe.run_with_parent_deadline(value)
            self.assertEqual(result['output_report']['status'], 'not_written')
            self.assertEqual(report.read_bytes(), b'foreign-report')
            self.assertEqual(temporary.read_bytes(), b'foreign-temp')

    def test_parent_setup_and_start_failure_have_distinct_side_effect_facts(self):
        with tempfile.TemporaryDirectory() as root:
            value = config(root)
            value.pop('synthetic')
            context = mock.Mock()
            context.Process.side_effect = RuntimeError('synthetic setup failure')
            with mock.patch.object(probe.multiprocessing, 'get_context', return_value=context):
                result = probe.run_with_parent_deadline(value)
            self.assertEqual(result['error']['code'], 'worker_setup_failed')
            self.assertFalse(result['sdk_imported'])
            self.assertFalse(result['device_commands'])
            self.assertFalse(result['network_calls'])
        with tempfile.TemporaryDirectory() as root:
            value = config(root)
            value.pop('synthetic')
            process = mock.Mock()
            process.start.side_effect = RuntimeError('synthetic start failure')
            context = mock.Mock()
            context.Process.return_value = process
            context.Queue.return_value = mock.Mock()
            with mock.patch.object(probe.multiprocessing, 'get_context', return_value=context):
                result = probe.run_with_parent_deadline(value)
            self.assertEqual(result['error']['code'], 'worker_start_failed')
            self.assertEqual(result['sdk_imported'], 'unknown')
            self.assertEqual(result['device_commands'], 'unknown')
            self.assertEqual(result['network_calls'], 'unknown')
            self.assertEqual(list(Path(value['output']).iterdir()), [])

    def test_existing_output_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / 'capture'
            output.mkdir()
            marker = output / 'user-data'
            marker.write_text('keep', encoding='utf-8')
            with self.assertRaises(FileExistsError):
                asyncio.run(probe.run_capture(config(root), session_factory=lambda p, l: FakeSession(p, l), emit=lambda e: None))
            self.assertEqual(marker.read_text(encoding='utf-8'), 'keep')


def offline_dtx_connection(**overrides):
    from pymobiledevice3.dtx.connection import DTXConnection

    writer = mock.Mock()
    writer.wait_closed = mock.AsyncMock()
    writer.get_extra_info.return_value = None
    connection = DTXConnection(asyncio.StreamReader(), writer)
    for name, value in overrides.items():
        setattr(connection, name, value)
    return connection


class ActivityOverflowTests(unittest.TestCase):
    def test_pending_count_and_bytes_include_inflight_until_confirmation(self):
        async def scenario():
            limits=probe.Limits(pending_messages=2,pending_bytes=4,queue_wait_s=.01)
            fifo=probe._Pending(limits)
            await fifo.put('a',2);await fifo.put('b',2)
            fifo.queue.get_nowait()
            with self.assertRaises(probe.ProbeError):await fifo.put('c',1)
            fifo.release(2);await fifo.put('c',1)
            self.assertEqual(fifo.summary()['peak_messages_including_inflight'],2)
            self.assertEqual(fifo.summary()['peak_bytes_including_inflight'],4)
        asyncio.run(scenario())

    def test_slow_disk_fails_bounded_and_preserves_confirmed_raw_prefix(self):
        original=probe._Output.write_raw
        def slow(output,*args):
            time.sleep(.06);return original(output,*args)
        with tempfile.TemporaryDirectory() as root:
            value=config(root,limits={'duration_s':.2,'pending_messages':2,'queue_wait_s':.01})
            with mock.patch.object(probe._Output,'write_raw',slow):
                result=asyncio.run(probe.run_capture(value,emit=lambda e:None,
                    session_factory=lambda p,l:FakeSession(p,l,[('data',b'one')]*30)))
            self.assertEqual(result['status'],'failed')
            self.assertEqual(result['error']['code'],'pending_budget_exceeded')
            self.assertLessEqual(result['pipeline']['raw_persistence']['peak_messages_including_inflight'],2)
            path=Path(value['output']);raw=(path/'payloads.bin').read_bytes()
            refs=read_jsonl(path/'payloads.jsonl')
            self.assertGreater(len(refs),0)
            for ref in refs:
                r=ref['raw_ref'];self.assertEqual(hashlib.sha256(raw[r['offset']:r['offset']+r['length']]).hexdigest(),r['sha256'])
            self.assertEqual(len(refs),result['counts']['data_payloads'])
            self.assertTrue(result['io_settled'])

    def test_source_overflow_retains_eof_near_cause_and_close_failure(self):
        with tempfile.TemporaryDirectory() as root:
            def factory(p,l):
                session=FakeSession(p,l,[('data',b'one'),EOFError('closed after QueueFull')],close_error=True)
                session.source_error={'code':'source_overflow','type':'QueueFull','stage':'dtx_read_pump','reason':''}
                return session
            result=asyncio.run(probe.run_capture(config(root),session_factory=factory,emit=lambda e:None))
            self.assertEqual(result['error']['type'],'QueueFull')
            self.assertEqual(result['receive_error']['code'],'source_eof')
            self.assertEqual(result['close']['status'],'failed')
            self.assertEqual(result['counts']['data_payloads'],1)
            self.assertEqual(result['loss_or_drop'],'unknown')

    def test_source_stops_before_slow_derivation_finishes(self):
        stops=[];emits=[];original=probe._Output.write_events
        def slow(output,events):
            time.sleep(.1);return original(output,events)
        def factory(p,l):
            session=FakeSession(p,l,[('data',b'one')],FakeParser({b'one':[{}]}))
            async def stop():stops.append(time.monotonic())
            session.stop_receiving=stop
            return session
        with tempfile.TemporaryDirectory() as root,mock.patch.object(probe._Output,'write_events',slow):
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':.03}),session_factory=factory,
                                                 emit=lambda e:emits.append(time.monotonic())))
            self.assertEqual(result['status'],'completed')
            self.assertEqual(len(stops),1);self.assertLess(stops[0],emits[0])
            self.assertEqual(result['counts']['rows'],1)

    def test_decoded_notices_are_message_bounded_without_fake_raw_refs(self):
        with tempfile.TemporaryDirectory() as root:
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':.1,'messages':2}),emit=lambda e:None,
                session_factory=lambda p,l:FakeSession(p,l,[('plist',{'notice':'heartbeat'})]*3)))
            self.assertEqual(result['error']['code'],'budget_exceeded')
            self.assertEqual(result['counts']['messages'],2)
            self.assertEqual(result['counts']['decoded_notifications'],2)
            for item in read_jsonl(Path(root)/'capture/payloads.jsonl'):self.assertIsNone(item['raw_ref'])

    def test_actual_sdk_read_gate_timeout_preserves_guard_and_restores_instance(self):
        async def scenario():
            session=probe._make_sdk_session(None,probe.Limits(queue_wait_s=.01))
            process=mock.AsyncMock();normalize=mock.Mock(side_effect=lambda e:e)
            connection=offline_dtx_connection(_process_message=process,_normalize_reader_exception=normalize)
            channel=SimpleNamespace(code=2,_closed=False,_queue=asyncio.Queue(maxsize=2),_connection=connection)
            channel._queue.put_nowait(1);channel._queue.put_nowait(2)
            session.service=SimpleNamespace(_channel=channel)
            session.install_read_gate()
            try:
                with self.assertRaises(probe.ProbeError) as caught:
                    await connection._process_message(b'x',SimpleNamespace(channel_code=-2,conversation_index=0))
                self.assertEqual(caught.exception.code,'source_backpressure_timeout')
                self.assertEqual(session.source_error['code'],'source_backpressure_timeout')
                process.assert_not_called()
                connection._normalize_reader_exception(caught.exception)
                normalize.assert_called_once()
            finally:session.restore_read_gate()
            self.assertIs(connection._process_message,process)
            self.assertIs(connection._normalize_reader_exception,normalize)
        asyncio.run(scenario())

    def test_actual_sdk_read_gate_freed_slot_delegates_existing_guard(self):
        async def scenario():
            session=probe._make_sdk_session(None,probe.Limits())
            process=mock.AsyncMock();normalize=lambda e:e
            connection=offline_dtx_connection(_process_message=process,_normalize_reader_exception=normalize)
            channel=SimpleNamespace(code=2,_closed=False,_queue=asyncio.Queue(maxsize=2),_connection=connection)
            channel._queue.put_nowait(1);channel._queue.put_nowait(2)
            session.service=SimpleNamespace(_channel=channel);session.install_read_gate()
            async def release():await asyncio.sleep(.005);channel._queue.get_nowait()
            try:
                await asyncio.gather(release(),connection._process_message(b'x',SimpleNamespace(channel_code=-2,conversation_index=0)))
                process.assert_awaited_once();self.assertEqual(session.source_waits,1)
            finally:session.restore_read_gate()
        asyncio.run(scenario())

    def test_actual_sdk_stop_failure_still_closes_channel_once(self):
        async def scenario():
            session=probe._make_sdk_session(None,probe.Limits())
            session.service=SimpleNamespace(stop=mock.AsyncMock(side_effect=RuntimeError('stop failed')))
            close=mock.AsyncMock();session.tap._channel=SimpleNamespace(close=close)
            with self.assertRaises(RuntimeError):await session.stop_receiving()
            await session.close()
            session.service.stop.assert_awaited_once();close.assert_awaited_once()
        asyncio.run(scenario())

    def test_sdk_guard_queuefull_is_retained_before_normalized_eof(self):
        async def scenario():
            session=probe._make_sdk_session(None,probe.Limits())
            connection=offline_dtx_connection(_process_message=mock.AsyncMock(side_effect=asyncio.QueueFull()),
                                       _normalize_reader_exception=lambda e:EOFError('normalized closure'))
            channel=SimpleNamespace(code=2,_closed=False,_queue=asyncio.Queue(maxsize=2),_connection=connection)
            session.service=SimpleNamespace(_channel=channel);session.install_read_gate()
            try:
                with self.assertRaises(asyncio.QueueFull) as caught:
                    await connection._process_message(b'x',SimpleNamespace(channel_code=-2,conversation_index=0))
                self.assertIsInstance(connection._normalize_reader_exception(caught.exception),EOFError)
                self.assertEqual(session.source_error['code'],'source_overflow')
                self.assertEqual(session.source_error['type'],'QueueFull')
            finally:session.restore_read_gate()
        asyncio.run(scenario())

    def test_recorded_sdk_guard_burst_replays_all_confirmed_rows(self):
        root=Path(__file__).resolve().parents[1]
        script=root/'docs-local/ios-activity-overflow-20261030/replay.py'
        with tempfile.TemporaryDirectory(prefix='ios-activity-overflow-') as directory:
            output=Path(directory)/'replay'
            result=subprocess.run([sys.executable,'-B',str(script),'wire-test-recorded','--output-dir',str(output)],
                                  capture_output=True,text=True,timeout=40,cwd=root)
            self.assertEqual(result.returncode,0,result.stderr)
            receipt=json.loads((output/'result.json').read_text(encoding='utf-8'))
        report=receipt['manifest']
        self.assertTrue(receipt['full_fragment_read_pump'])
        self.assertGreater(receipt['wire_budget']['fragments'],0)
        self.assertIsNone(receipt['feeder_error']);self.assertEqual(receipt['sent'],14)
        self.assertEqual(report['status'],'completed')
        self.assertEqual(report['counts']['rows'],1406);self.assertEqual(report['counts']['target_pid_field_rows'],453)
        self.assertEqual(report['counts']['data_payloads'],6);self.assertEqual(report['raw_bytes'],567658)
        self.assertLess(receipt['first_event_s'],report['source_stop']['elapsed_s'])
        self.assertLess(report['source_stop']['elapsed_s'],report['elapsed_s'])
        self.assertGreater(report['source_read_gate_waits'],0)
        self.assertEqual(report['pipeline']['raw_persistence']['remaining_messages'],0)
        self.assertEqual(report['pipeline']['event_derivation']['remaining_messages'],0)


class ActivityThroughputTests(unittest.TestCase):
    def test_parser_and_output_budgets_are_distinct_and_never_truncate_dictionary(self):
        limits=probe.Limits(string_bytes=3,parser_string_bytes=8192)
        tap=probe._make_sdk_session(None,limits).tap
        value=b'x'*4619;tap.stack.append(value)
        self.assertIs(tap.stack[0],value)
        tap._handle_table_reset(0x64);tap.stack.append(value)
        self.assertEqual(len(tap.stack[0]),4619)
        with self.assertRaises(probe.ProbeError) as caught:tap.stack.append(b'x'*8193)
        self.assertEqual(caught.exception.evidence['value_bytes'],8193)
        with self.assertRaises(ValueError):probe.Limits(parser_string_bytes=8193)
        with self.assertRaises(probe.ProbeError):probe._native_value('long',limits)

    def test_long_private_format_is_hashed_and_long_symbol_still_fails(self):
        limits=probe.Limits();row=row_for(format_string='x'*4619)
        summary=probe._summarize_row(row,{},1,None,None,123,limits)
        self.assertEqual(summary['field_shapes']['format_string']['length'],4619)
        self.assertNotIn('x'*100,json.dumps(summary))
        with self.assertRaises(probe.ProbeError):
            probe._summarize_row(row_for(name='x'*1025),{},1,None,None,123,limits)

    def test_actual_sdk_push_opcode_enforces_parser_byte_limit(self):
        session=probe._make_sdk_session(None,probe.Limits(parser_string_bytes=8))
        # Four 14-bit words plus SDK padding decode to eight bytes; five to nine.
        self.assertEqual(session.parser.parse(b'\x00\x80'*3+b'\x00\xc0'),[])
        self.assertEqual(len(session.tap.stack[-1]),8)
        with self.assertRaises(probe.ProbeError) as caught:
            session.parser.parse(b'\x00\x80'*4+b'\x00\xc0')
        self.assertEqual(caught.exception.evidence['value_bytes'],9)

    def test_batch_fsync_precedes_every_callback_and_commits_are_bounded(self):
        sizes=[];callbacks=[];original=probe._Output.write_events
        def observed(output,events):
            sizes.append(len(events));return original(output,events)
        with tempfile.TemporaryDirectory() as root:
            value=config(root,limits={'duration_s':.1,'event_batch_rows':8})
            path=Path(value['output'])/'events.jsonl'
            def emit(event):
                rows=read_jsonl(path)
                self.assertIn(event,rows);callbacks.append(event)
            parser=FakeParser({b'rows':[{'name':'row-'+str(i)} for i in range(37)]})
            with mock.patch.object(probe._Output,'write_events',observed):
                result=asyncio.run(probe.run_capture(value,emit=emit,
                    session_factory=lambda p,l:FakeSession(p,l,[('data',b'rows')],parser)))
            self.assertEqual(result['counts']['rows'],37);self.assertEqual(len(callbacks),37)
            self.assertEqual(sizes[0],1);self.assertTrue(all(n<=8 for n in sizes))
            self.assertLess(len(sizes),37)
            self.assertEqual(result['durability']['event_commit_batches'],len(sizes))
            self.assertEqual(result['durability']['confirmed_event_bytes'],path.stat().st_size)

    def test_parser_failure_does_not_interrupt_raw_confirmation(self):
        parser=mock.Mock();parser.parse.side_effect=RuntimeError('synthetic parser failure')
        class Paced(FakeSession):
            async def read(self):await asyncio.sleep(.01);return await super().read()
        with tempfile.TemporaryDirectory() as root:
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':.15}),emit=lambda e:None,
                session_factory=lambda p,l:Paced(p,l,[('data',b'good')]*6,parser)))
            self.assertEqual(result['capture_status'],'completed')
            self.assertEqual(result['derivation_status'],'failed')
            self.assertEqual(result['counts']['data_payloads'],6)
            self.assertEqual(result['pipeline']['unconfirmed_received_messages'],0)
            self.assertEqual(result['pipeline']['event_derivation']['storage'],'confirmed_disk_ledger')
            self.assertEqual(result['pipeline']['event_derivation']['remaining_messages'],6)
            parser.parse.assert_called_once()

    def test_failed_batch_is_not_emitted_or_counted_as_confirmed(self):
        original=probe._Output.write_events;calls=[]
        def fail_after_first(output,events):
            calls.append(len(events))
            if len(calls)>1:raise OSError('synthetic event disk failure')
            return original(output,events)
        with tempfile.TemporaryDirectory() as root:
            seen=[];parser=FakeParser({b'rows':[{}]*10})
            with mock.patch.object(probe._Output,'write_events',fail_after_first):
                result=asyncio.run(probe.run_capture(config(root),emit=seen.append,
                    session_factory=lambda p,l:FakeSession(p,l,[('data',b'rows')]*3,parser)))
            self.assertEqual(result['counts']['data_payloads'],3)
            self.assertEqual(result['counts']['rows'],1);self.assertEqual(len(seen),1)
            self.assertEqual(len(calls),2)
            self.assertEqual(result['capture_status'],'completed')
            self.assertEqual(result['derivation_status'],'failed')

    def test_emit_failure_keeps_fsynced_row_and_distinguishes_unemitted(self):
        with tempfile.TemporaryDirectory() as root:
            def emit(event):raise RuntimeError('synthetic callback failed')
            result=asyncio.run(probe.run_capture(config(root),emit=emit,
                session_factory=lambda p,l:FakeSession(p,l,[('data',b'rows')]*3,FakeParser({b'rows':[{}]}))))
            self.assertEqual(result['counts']['data_payloads'],3)
            self.assertEqual(result['counts']['rows'],1);self.assertEqual(result['counts']['emitted_rows'],0)
            self.assertEqual(len(read_jsonl(Path(root)/'capture/events.jsonl')),1)

    def test_durable_reader_rejects_changed_data_and_unconfirmed_index_tail(self):
        with tempfile.TemporaryDirectory() as root:
            output=probe._Output(Path(root)/'capture')
            try:
                output.write_raw(1,b'abc');boundary=output.index_offset
                cursor,item,payload=output.read_record(0,boundary)
                self.assertEqual(payload,b'abc');self.assertEqual(cursor,boundary)
                output.write_decoded_notice(2,{'notice':'extra'},None)
                with self.assertRaises(probe.ProbeError):output.read_record(boundary,boundary)
                with self.assertRaises(probe.ProbeError):output.read_record(boundary+1,boundary)
                with self.assertRaises(probe.ProbeError):output.read_record(0,output.index_offset+1)
                with (output.output/'payloads.bin').open('r+b') as stream:stream.write(b'abd')
                with self.assertRaises(probe.ProbeError):output.read_record(0,boundary)
            finally:output.close()

    def test_sustained_small_rows_complete_with_fixed_ingress_capacity(self):
        class Paced(FakeSession):
            async def read(self):await asyncio.sleep(.01);return await super().read()
        with tempfile.TemporaryDirectory() as root:
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':1.5}),emit=lambda e:None,
                session_factory=lambda p,l:Paced(p,l,[('data',b'rows')]*80,FakeParser({b'rows':[{}]*4}))))
            self.assertEqual(result['counts']['data_payloads'],80);self.assertEqual(result['counts']['rows'],320)
            self.assertEqual(result['status'],'completed')
            self.assertLessEqual(result['pipeline']['raw_persistence']['peak_messages_including_inflight'],16)

    def test_derived_row_limit_preserves_continuing_sustained_raw_capture(self):
        class Paced(FakeSession):
            async def read(self):await asyncio.sleep(.005);return await super().read()
        with tempfile.TemporaryDirectory() as root:
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':.5,'rows':8}),emit=lambda e:None,
                session_factory=lambda p,l:Paced(p,l,[('data',b'rows')]*30,FakeParser({b'rows':[{}]*4}))))
            self.assertEqual(result['counts']['data_payloads'],30);self.assertEqual(result['counts']['rows'],8)
            self.assertEqual(result['capture_status'],'completed');self.assertEqual(result['derivation_status'],'failed')
            self.assertEqual(result['pipeline']['unconfirmed_received_messages'],0)
            self.assertGreater(result['pipeline']['event_derivation']['remaining_messages'],0)

    def test_sustained_raw_input_above_slow_disk_capacity_fails_finitely(self):
        original=probe._Output.write_raw
        def slow(output,*args):time.sleep(.05);return original(output,*args)
        class Paced(FakeSession):
            async def read(self):await asyncio.sleep(.003);return await super().read()
        with tempfile.TemporaryDirectory() as root,mock.patch.object(probe._Output,'write_raw',slow):
            started=time.monotonic()
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':.4,'pending_messages':2,'queue_wait_s':.01}),
                emit=lambda e:None,session_factory=lambda p,l:Paced(p,l,[('data',b'raw')]*100)))
            self.assertLess(time.monotonic()-started,2)
            self.assertEqual(result['error']['code'],'pending_budget_exceeded')
            self.assertEqual(result['capture_status'],'failed')
            # A read blocked before FIFO admission is recorded by the read
            # owner, separately from admitted messages awaiting persistence.
            retained=result['read_handoff']['retained_result']
            self.assertEqual(retained['state'],'completed_not_delivered')
            self.assertEqual(retained['sha256'],hashlib.sha256(b'raw').hexdigest())
            self.assertTrue(result['read_handoff']['delivery_failure'])
            self.assertEqual(result['pipeline']['unconfirmed_received_messages'],
                             result['pipeline']['received_messages']-result['counts']['data_payloads'])
            self.assertLessEqual(result['pipeline']['raw_persistence']['peak_messages_including_inflight'],2)
            refs=read_jsonl(Path(root)/'capture/payloads.jsonl')
            self.assertEqual(len(refs),result['counts']['data_payloads'])

    def test_later_source_error_does_not_replace_earlier_derive_error(self):
        async def scenario(root,coarse=False):
            parsed=asyncio.Event();loop=asyncio.get_running_loop()
            class LateSource(FakeSession):
                source_error=None
                async def read(self):
                    if self.reads:
                        await parsed.wait();await asyncio.sleep(.01)
                        self.source_error={'code':'source_overflow','type':'QueueFull','stage':'dtx_read_pump',
                                           'reason':'later synthetic source failure','host_monotonic_ns':time.monotonic_ns(),
                                           'observed_perf_counter_ns':time.perf_counter_ns()}
                        if coarse:self.source_error.pop('observed_perf_counter_ns')
                        raise EOFError('later EOF')
                    return await super().read()
            def failed(payload):
                failure=RuntimeError('first parser error')
                failure._probe_observed_ns=time.monotonic_ns()
                failure._probe_observed_perf_ns=time.perf_counter_ns()
                loop.call_soon_threadsafe(parsed.set)
                raise failure
            parser=mock.Mock();parser.parse.side_effect=failed
            return await probe.run_capture(config(root,limits={'duration_s':.2}),emit=lambda e:None,
                session_factory=lambda p,l:LateSource(p,l,[('data',b'raw')],parser))
        for coarse in (False,True):
            with self.subTest(coarse=coarse),tempfile.TemporaryDirectory() as root:
                if coarse:
                    with mock.patch.object(probe.time,'monotonic_ns',return_value=1):
                        result=asyncio.run(scenario(root,True))
                else:result=asyncio.run(scenario(root))
                self.assertEqual(result['error']['reason'],'first parser error')
                self.assertEqual(result['source_error']['type'],'QueueFull')
                self.assertEqual(result['pipeline_errors'][0]['stage'],'derive')

    def test_partial_event_write_fsync_failure_is_not_retried_or_emitted(self):
        original_write=probe._Output.write_events;original_fsync=probe.os.fsync
        event_fd=[];calls=[]
        def tracked(output,events):
            event_fd[:]=[output.events.fileno()];calls.append(len(events))
            return original_write(output,events)
        def fsync(fd):
            if event_fd and fd==event_fd[0]:raise OSError('synthetic event fsync failure after write')
            return original_fsync(fd)
        with tempfile.TemporaryDirectory() as root:
            seen=[]
            with mock.patch.object(probe._Output,'write_events',tracked),mock.patch.object(probe.os,'fsync',fsync):
                result=asyncio.run(probe.run_capture(config(root),emit=seen.append,
                    session_factory=lambda p,l:FakeSession(p,l,[('data',b'raw')]*3,FakeParser({b'raw':[{}]}))))
            self.assertEqual(calls,[1]);self.assertEqual(seen,[])
            self.assertGreater((Path(root)/'capture/events.jsonl').stat().st_size,0)
            self.assertEqual(result['durability']['confirmed_event_bytes'],0)
            self.assertEqual(result['counts']['rows'],0);self.assertEqual(result['counts']['data_payloads'],3)

    def test_total_event_byte_quota_stops_derivation_without_dropping_raw(self):
        with tempfile.TemporaryDirectory() as root:
            seen=[]
            result=asyncio.run(probe.run_capture(config(root,limits={'event_bytes':10}),emit=seen.append,
                session_factory=lambda p,l:FakeSession(p,l,[('data',b'raw')]*3,FakeParser({b'raw':[{}]}))))
            self.assertEqual(result['counts']['data_payloads'],3)
            self.assertEqual(result['counts']['rows'],0);self.assertEqual(seen,[])
            self.assertEqual(result['durability']['confirmed_event_bytes'],0)
            self.assertEqual(result['capture_status'],'completed')

    def test_overall_derivation_deadline_retains_primary_ledger_and_stops(self):
        class SlowParser(FakeParser):
            def parse(self,payload):time.sleep(.08);return super().parse(payload)
        with tempfile.TemporaryDirectory() as root:
            started=time.monotonic()
            result=asyncio.run(probe.run_capture(config(root,limits={'duration_s':.12,'overall_s':.22}),emit=lambda e:None,
                session_factory=lambda p,l:FakeSession(p,l,[('data',b'rows')]*8,SlowParser({b'rows':[{}]}))))
            self.assertLess(time.monotonic()-started,2)
            self.assertEqual(result['counts']['data_payloads'],8)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(result['derivation_status'],'incomplete_deadline_or_cancelled')

    def test_recorded_attempt2_continuous_and_strict_parser_failure(self):
        root=Path(__file__).resolve().parents[1]
        script=root/'docs-local/ios-activity-throughput-20261030/replay.py'
        for kind in ('paced','burst','strict'):
            phase='test-'+kind+'-'+str(time.monotonic_ns())
            run=subprocess.run([sys.executable,'-B',str(script),phase],cwd=root,capture_output=True,text=True,timeout=40)
            self.assertEqual(run.returncode,0,run.stderr)
            receipt=json.loads((script.parent/phase/'result.json').read_text(encoding='utf-8'))
            report=receipt['manifest']
            self.assertEqual(report['counts']['data_payloads'],17);self.assertEqual(report['raw_bytes'],1560300)
            self.assertEqual(report['counts']['decoded_notifications'],19)
            self.assertEqual(report['pipeline']['unconfirmed_received_messages'],0)
            self.assertEqual(report['capture_status'],'completed')
            if kind=='strict':
                self.assertEqual(report['counts']['rows'],1582)
                evidence=report['error']['evidence']
                self.assertEqual(evidence['message_seq'],18);self.assertEqual(evidence['value_bytes'],4619)
                self.assertEqual(evidence['parser_cursor'],10546)
            else:
                self.assertEqual(report['status'],'completed');self.assertEqual(report['counts']['rows'],3812)
                self.assertEqual(report['counts']['target_pid_field_rows'],1188)
                self.assertLess(receipt['first_emit_s'],report['source_stop']['elapsed_s'])


if __name__ == '__main__':
    unittest.main()
