import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from perfcollectios import app_state_probe as m


def config(output, **limits):
    return {'execute': True, 'allow_all_apps': True, 'review': 'synthetic-review-only',
            'app_id': 'com.example.target', 'device_id': 'TEST-DEVICE', 'output': str(output),
            'transport': {'kind': 'usb'}, 'limits': {'duration_s': .05, 'close_s': .05,
                                                  'setup_s': .2, 'drain_s': .2, 'cleanup_s': .2, **limits}}


def usb():
    return NS(udid='TEST-DEVICE', paired=True, service=NS(mux_device=NS(connection_type='USB')),
              all_values={'ProductVersion': '26.6.1', 'BuildVersion': '23G83', 'ProductType': 'TestPhone1,1'})


def provider():
    return NS(lockdown=usb(), dtx=NS(), connect=AsyncMock(), close=AsyncMock())


def rsd_provider(port):
    anchor = usb()
    peer = {'Properties': {'UniqueDeviceID': anchor.udid, 'OSVersion': '26.6.1', 'BuildVersion': '23G83',
                           'ProductType': 'TestPhone1,1'},
            'Services': {'com.apple.instruments.dtservicehub': {'Port': port}}}
    client = NS(udid=anchor.udid, peer_info=peer, connect=AsyncMock(), close=AsyncMock())
    return NS(lockdown=client, dtx=NS(), connect=AsyncMock(), close=AsyncMock()), anchor


def fake_session(script=None, *, start_error=None, disable_error=None, close_error=None):
    instances = []
    class Session:
        def __init__(self, shared, inbox, limits):
            self.provider, self.inbox = shared, inbox
            self.calls = []
            self.task = None
            instances.append(self)

        async def start(self):
            self.calls.append('app_on')
            if start_error:
                raise start_error
            if script:
                self.task = asyncio.create_task(script(self))

        async def disable(self):
            self.calls.append('app_off')
            if disable_error:
                raise disable_error

        async def close_channel(self):
            self.calls.append('channel_close')
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            if close_error:
                raise close_error
    return Session, instances


class LocalBurstDTX:
    """Real SDK channel/handlers with synthetic cached messages; no wire/device connection."""
    logger = logging.getLogger('synthetic-burst')
    def __init__(self, startup=64, changes=12, interval_s=.04):
        from pymobiledevice3.dtx.channel import DTXChannel
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
        self.Channel, self.Context, self.Message, self.Type = DTXChannel, DTXContext, DTXMessage, DTXMessageType
        self.startup, self.changes, self.interval_s = startup, changes, interval_s
        self.calls = []
        self.channel = self.followup = None
        self.first_emit = asyncio.Event()
        self.open_until_close = asyncio.Event()
        self.sent = 0
        self.changes_sent = 0

    def send_state(self, index, state):
        body = {'mach_absolute_time': 100000+index, 'execName': '/Applications/SyntheticApp.app',
                'appName': 'SyntheticApp', 'pid': 10000+index%64, 'state_description': state}
        message = self.Message(self.Type.DISPATCH, channel_code=1, identifier=index+1)
        message._payload_cache, message._payload_decoded = 'applicationStateNotification:', True
        message.payload_data = memoryview(b'synthetic-cached-selector')
        message._aux_cache = [body]
        message.aux_data = memoryview(b'synthetic-cached-aux'*24)
        self.channel._enqueue_message(message)
        self.sent += 1

    async def open_channel(self, cls):
        self.channel = self.Channel(1, cls.IDENTIFIER, self)
        service = cls(self.Context(channel=self.channel, connection=self))
        self.channel._start()
        return service

    async def send_dispatch(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs['method']=='setApplicationStateNotificationsEnabled:' and kwargs['args']==(True,):
            for index in range(self.startup):
                self.send_state(index, 'Suspended')
            async def later():
                await self.first_emit.wait()
                for index in range(self.changes):
                    await asyncio.sleep(self.interval_s)
                    self.send_state(self.startup+index, 'synthetic-change-'+str(index))
                    self.changes_sent += 1
                await self.open_until_close.wait()
            self.followup = asyncio.create_task(later())
        return 1

    async def cancel_channel(self, channel):
        reader = channel._reader_task
        channel._shutdown('synthetic stop')
        self.open_until_close.set()
        if self.followup:
            self.followup.cancel()
            await asyncio.gather(self.followup, return_exceptions=True)
        if reader:
            await asyncio.gather(reader, return_exceptions=True)


async def run_burst_fixture(output, *, startup=64, changes=12, delay_s=.002, stop_after=None, duration_s=3, drain_s=2):
    """Finite diagnostic scenario, including per-point confirmation audits in emit wall time."""
    dtx = LocalBurstDTX(startup, changes)
    shared = provider()
    shared.dtx = dtx
    stop = threading.Event()
    emitted, trajectory = [], []
    instances = []
    writers = []
    class SlowJournal(m.Journal):
        def __init__(self, path):
            super().__init__(path)
            self.active = threading.Event()
            writers.append(self)

        def append(self, record, raw):
            self.active.set()
            try: return super().append(record, raw)
            finally: self.active.clear()

        def write_sync(self, stream, raw, stage):
            if stage == 'event_write_fsync_wall':
                started = time.perf_counter_ns()
                time.sleep(delay_s)
                m.wall_since(self.wall, 'synthetic_disk_delay_wall', started)
            return super().write_sync(stream, raw, stage)
    def factory(p, inbox, limits):
        session = m.SDKSession(p, inbox, limits)
        instances.append(session)
        return session
    target = stop_after or startup+changes
    def emit(item):
        if item['kind']!='notification':
            return
        seq = item['record']['seq']
        watermark = json.loads((output/'committed.json').read_bytes())
        assert watermark['records']==seq
        ref = item['confirmed_ref']
        with (output/'notifications.jsonl').open('rb') as stream:
            stream.seek(ref['offset'])
            assert hashlib.sha256(stream.read(ref['length'])).hexdigest()==ref['sha256']
        emitted.append(seq)
        inbox = instances[0].inbox
        if seq==1 or seq%8==0 or seq==target:
            trajectory.append({'emitted':seq, 'pending':len(inbox.pending), 'pending_bytes':inbox.bytes,
                               'source_open':not dtx.open_until_close.is_set(),
                               'changes_sent':dtx.changes_sent, 'changes_total':dtx.changes})
        if seq==1:
            assert dtx.followup is not None and not dtx.followup.done()
            dtx.first_emit.set()
        if seq==target:
            stop.set()
    result = await m.run_capture(config(output, duration_s=duration_s, drain_s=drain_s), provider=shared,
        session_factory=factory, journal_factory=SlowJournal, emit=emit, stop_event=stop,
        contract_checker=lambda: {'synthetic':True})
    shared.connect.assert_not_called()
    shared.close.assert_not_called()
    # Test teardown only: do not extend capture/drain or rewrite its partial manifest.
    for writer in writers:
        for _ in range(100):
            if not writer.active.is_set(): break
            await asyncio.sleep(.005)
        assert not writer.active.is_set()
        writer.close()
    return result, {'emitted_sequences':emitted, 'trajectory':trajectory, 'source_messages_sent':dtx.sent,
                    'selectors':[call['method'] for call in dtx.calls], 'synthetic_delay_s':delay_s,
                    'includes_emit_confirmation_audit':True}


class PureTests(unittest.TestCase):
    def test_default_describe_no_sdk_and_cli_no_execute(self):
        code = "import sys; from perfcollectios.app_state_probe import describe; assert not any(n.startswith('pymobiledevice3') for n in sys.modules); assert not describe()['memory_notifications']"
        result = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([sys.executable, '-B', 'tools/probe_app_state.py'], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['mode'], 'describe')

    def test_typed_roundtrip_preserves_types_and_nonfinite_bits(self):
        value = {b'key': [None, False, -2**100, b'\x00\xff', 1.5, float('inf'), (1, 'x')],
                 'date': datetime(2026, 11, 2, tzinfo=timezone.utc)}
        result = m.typed(value)
        items = result['items'][0][1]['items']
        self.assertEqual(items[1], {'type': 'bool', 'value': False})
        self.assertEqual(items[2]['value'], -2**100)
        self.assertEqual(items[3]['hex'], '00ff')
        self.assertEqual(items[4]['little_endian_hex'], struct.pack('<d', 1.5).hex())
        self.assertIsNone(items[5]['finite_value'])
        self.assertEqual(items[5]['little_endian_hex'], struct.pack('<d', float('inf')).hex())
        self.assertEqual(items[6]['type'], 'tuple')
        json.loads(m.encode(result))

    def test_unknown_type_is_not_stringified(self):
        class Unknown:
            def __str__(self):
                raise AssertionError('Do not stringify payload')
        with self.assertRaises(m.ProbeError) as ctx:
            m.typed(Unknown())
        self.assertEqual(ctx.exception.code, 'unsupported_type')

    def test_depth_items_nodes_strings_integer_boundaries(self):
        m.typed(b'a'*8192)
        m.typed(2**128-1)
        value = 1
        for _ in range(10):
            value = [value]
        for invalid in (value, [1]*65, [list(range(64)) for _ in range(9)], b'a'*8193, '界'*3000, 2**128):
            with self.subTest(kind=type(invalid)), self.assertRaises(m.ProbeError):
                m.typed(invalid)

    def test_authorization_identity_and_limit_validation(self):
        good = config('unused')
        for key, bad in (('execute', False), ('allow_all_apps', False), ('device_id', ''), ('review', 'short'),
                         ('app_id', 'bad app'), ('pid', True), ('transport', {'kind': 'rsd', 'host': 'localhost', 'port': True})):
            with self.subTest(key=key), self.assertRaises(ValueError):
                m.validate({**good, key: bad})
        for kwargs in ({'duration_s': 21}, {'duration_s': float('nan')}, {'event_bytes': 1024**2}, {'messages': 257}, {'pending_messages': True}):
            with self.assertRaises(ValueError):
                m.Limits(**kwargs)

    def test_inbox_count_bytes_pending_and_selector_rejections(self):
        cases = [(m.Limits(messages=1), 'capture_budget'),
                 (m.Limits(event_bytes=600), 'capture_budget'),
                 (m.Limits(pending_messages=1), 'slow_consumer')]
        for limits, code in cases:
            with self.subTest(code=code):
                inbox = m.Inbox(limits)
                inbox.offer('dispatch', 'event:', 1)
                inbox.offer('dispatch', 'event:', 2)
                self.assertEqual(inbox.error['code'], code)
                self.assertEqual(inbox.accepted, 1)
                self.assertEqual(inbox.omitted, 1)
        inbox = m.Inbox(m.Limits(message_bytes=10))
        inbox.offer('notification', None, 1)
        self.assertEqual(inbox.error['code'], 'message_budget')
        inbox = m.Inbox(m.Limits())
        inbox.offer('dispatch', 'x'*1025, 1)
        self.assertEqual(inbox.error['code'], 'selector_budget')

    def test_journal_confirmation_recovery_rejects_tail_and_sha(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = m.Journal(root)
            for seq in (1, 2):
                item = {'seq': seq, 'payload': 'saved'}
                journal.append(item, m.encode(item))
            journal.close()
            self.assertEqual(m.recover_prefix(root)['records'], 2)
            with (root/'confirmed.jsonl').open('ab') as stream:
                stream.write(b'{"partial":')
            self.assertEqual(m.recover_prefix(root)['records'], 2)
            raw = (root/'notifications.jsonl').read_bytes()
            (root/'notifications.jsonl').write_bytes(b'X'+raw[1:])
            self.assertEqual(m.recover_prefix(root)['records'], 0)

    def test_usb_and_rsd_identity_trust_version_gates(self):
        p = provider()
        c = config('unused')
        m.validate_provider(p, c)
        p.lockdown.paired = False
        with self.assertRaises(m.ProbeError):
            m.validate_provider(p, c)
        anchor = usb()
        props = {'UniqueDeviceID': anchor.udid, 'OSVersion': '26.6.1', 'BuildVersion': '23G83', 'ProductType': 'TestPhone1,1'}
        p.lockdown = NS(udid=anchor.udid, peer_info={'Properties': props, 'Services': {'com.apple.instruments.dtservicehub': {'Port': 1234}}})
        c['transport'] = {'kind': 'rsd', 'host': '::1', 'port': 1234}
        m.validate_provider(p, c, anchor)
        with self.assertRaises(m.ProbeError):
            m.validate_provider(p, c)
        props['BuildVersion'] = 'different'
        with self.assertRaises(m.ProbeError):
            m.validate_provider(p, c, anchor)

    def test_sdk_contract_reads_pinned_local_files_only(self):
        result = m.verify_sdk()
        self.assertEqual(result['version'], '11.32.0')
        self.assertEqual(len(result['files']), 11)
        with patch.dict(m.SDK_FILES, {'dtx/channel.py': '0'*64}), self.assertRaises(m.ProbeError):
            m.verify_sdk()

    def test_service_port_accepts_exact_int_or_finite_ascii_decimal(self):
        for raw, expected in ((1, 1), (65535, 65535), (58474, 58474), ('1', 1), ('65535', 65535),
                              ('58474', 58474), ('00058474', 58474), ('0'*63+'1', 1)):
            with self.subTest(raw=raw):
                normalized = m.normalize_service_port(raw)
                self.assertIs(type(normalized), int)
                self.assertEqual(normalized, expected)

    def test_service_port_rejects_invalid_types_lexemes_and_range(self):
        class Trap:
            def __int__(self): raise AssertionError('Must not coerce object')
            def __str__(self): raise AssertionError('Must not stringify object')
            def __repr__(self): raise AssertionError('Must not repr object')
        class IntSubclass(int): pass
        class StrSubclass(str): pass
        values = [False, True, 1.0, 58474.0, float('inf'), float('nan'), None, b'58474', {}, [], Trap(),
                  IntSubclass(58474), StrSubclass('58474'), 0, -1, 65536, 2**1000,
                  '', '0', '000', '65536', ' 1', '1 ', '\t1', '1\n', '+1', '-1', '1.0', '1e1',
                  '0x80', '1_000', '１', '١', '१', '\x001', '0'*64+'1']
        for number, raw in enumerate(values):
            with self.subTest(number=number), self.assertRaises(m.ProbeError) as ctx:
                m.normalize_service_port(raw)
            self.assertEqual(ctx.exception.code, 'service_port_invalid')
        diagnostic = m.service_port_diagnostic(True, values[10])
        self.assertTrue(diagnostic['raw_value']['omitted'])
        self.assertEqual(diagnostic['raw_value']['reason'], 'unsupported_type')
        self.assertTrue(m.service_port_diagnostic(True, '1'*8193)['raw_value']['omitted'])

    def test_service_missing_is_distinct_from_invalid_service_and_port(self):
        c = config('unused')
        c['transport'] = {'kind': 'rsd', 'host': '::1', 'port': 1234}
        for services, expected in (({}, 'service_missing'),
                ({'com.apple.instruments.dtservicehub': None}, 'service_invalid'),
                ({'com.apple.instruments.dtservicehub': {}}, 'service_port_invalid'),
                ({'com.apple.instruments.dtservicehub': {'Port': True}}, 'service_port_invalid')):
            shared, anchor = rsd_provider('58474')
            shared.lockdown.peer_info['Services'] = services
            diagnostic = {}
            with self.assertRaises(m.ProbeError) as ctx:
                m.validate_provider(shared, c, anchor, diagnostics=diagnostic)
            self.assertEqual(ctx.exception.code, expected)
            self.assertEqual(diagnostic['status'], expected)
            self.assertIsNone(diagnostic['normalized'])

    def test_string_port_does_not_relax_identity_or_existing_trust(self):
        c = config('unused')
        c['transport'] = {'kind': 'rsd', 'host': '::1', 'port': 1234}
        for change in ('unpaired', 'usb_id', 'rsd_id', 'build'):
            shared, anchor = rsd_provider('58474')
            if change == 'unpaired': anchor.paired = False
            if change == 'usb_id': anchor.udid = 'DIFFERENT'
            if change == 'rsd_id': shared.lockdown.udid = 'DIFFERENT'
            if change == 'build': shared.lockdown.peer_info['Properties']['BuildVersion'] = 'DIFFERENT'
            diagnostic = {}
            with self.assertRaises(m.ProbeError):
                m.validate_provider(shared, c, anchor, diagnostics=diagnostic)
            self.assertNotEqual(diagnostic.get('status'), 'validated')


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, root, factory, **kwargs):
        return await m.run_capture(config(root/'out'), provider=kwargs.pop('provider', provider()),
                                   session_factory=factory, contract_checker=lambda: {'synthetic': True}, **kwargs)

    async def test_first_event_durable_and_emitted_before_stream_end(self):
        delivered = asyncio.Event()
        async def script(session):
            session.inbox.offer('dispatch', 'applicationState:', ({'bundle': 'com.example.target', 'state': 7, 'time': 2.5},))
            session.inbox.offer('notification', None, b'second')
            await delivered.wait()
        factory, instances = fake_session(script)
        p = provider()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def emit(value):
                if value['kind'] != 'notification':
                    return
                record = value['record']
                if record['seq'] == 1:
                    self.assertFalse(instances[0].task.done())
                    self.assertEqual(m.recover_prefix(root/'out')['records'], 1)
                    delivered.set()
            result = await self.capture(root, factory, emit=emit, provider=p)
            self.assertEqual(result['confirmed']['records'], 2)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(instances[0].calls, ['app_on', 'app_off', 'channel_close'])
            self.assertIs(instances[0].provider, p)
            p.close.assert_not_called()
            p.connect.assert_not_called()
            record = json.loads((root/'out/notifications.jsonl').read_text().splitlines()[0])
            self.assertEqual(set(record['host_callback']), {'monotonic_ns','perf_counter_ns','time_ns'})
            self.assertEqual(record['selector'], 'applicationState:')
            self.assertFalse(record['actual_presentation_verified'])

    async def test_zero_notifications_is_unknown_not_unsupported(self):
        factory, _ = fake_session()
        with tempfile.TemporaryDirectory() as temp:
            result = await self.capture(Path(temp), factory)
            self.assertEqual(result['support'], 'supported_unknown/no_notifications')
            self.assertEqual(result['status'], 'completed')
            self.assertIsNone(result['error'])

    async def test_stop_preserves_first_notification(self):
        stop = threading.Event()
        async def script(session):
            session.inbox.offer('notification', None, {'pid': 1})
        factory, _ = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            result = await self.capture(Path(temp), factory, stop_event=stop,
                                        emit=lambda event: stop.set() if event['kind']=='notification' else None)
            self.assertEqual(result['status'], 'stopped')
            self.assertEqual(result['confirmed']['records'], 1)

    async def test_invalid_notification_keeps_accepted_prefix(self):
        async def script(session):
            session.inbox.offer('notification', None, {'good': b'raw'})
            session.inbox.offer('notification', None, object())
        factory, _ = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = await self.capture(root, factory)
            self.assertEqual(result['error']['code'], 'unsupported_type')
            self.assertEqual(result['confirmed']['records'], 1)
            self.assertEqual(result['counts']['omitted'], 1)
            self.assertEqual(m.recover_prefix(root/'out')['records'], 1)

    async def test_disconnect_keeps_buffered_prefix(self):
        async def script(session):
            session.inbox.offer('notification', None, [1])
            session.inbox.closed = True
            session.inbox.ready.set()
        factory, _ = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            result = await self.capture(Path(temp), factory)
            self.assertEqual(result['error']['code'], 'source_closed')
            self.assertEqual(result['confirmed']['records'], 1)

    async def test_primary_error_and_cleanup_error_separate(self):
        factory, _ = fake_session(start_error=RuntimeError('service rejected'), disable_error=RuntimeError('disable failed'))
        with tempfile.TemporaryDirectory() as temp:
            result = await self.capture(Path(temp), factory)
            self.assertEqual(result['error']['message'], 'service rejected')
            self.assertEqual(result['cleanup_errors'][0]['message'], 'disable failed')
            self.assertEqual(result['remote_subscription_disabled'], 'unknown')

    async def test_cancellation_preserves_prefix_and_cleans_owned_channel(self):
        first = asyncio.Event()
        async def script(session):
            session.inbox.offer('notification', None, 1)
        factory, instances = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            task = asyncio.create_task(self.capture(Path(temp), factory, emit=lambda item: first.set() if item['kind']=='notification' else None))
            await asyncio.wait_for(first.wait(), 1)
            task.cancel()
            result = await task
            self.assertEqual(result['status'], 'cancelled')
            self.assertEqual(result['confirmed']['records'], 1)
            self.assertEqual(instances[0].calls[-1], 'channel_close')

    async def test_existing_output_rejected_before_provider_use(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            out = root/'out'
            out.mkdir()
            (out/'keep').write_bytes(b'original')
            opener = AsyncMock()
            with self.assertRaises(FileExistsError):
                await m.run_capture(config(out), provider_opener=opener)
            opener.assert_not_called()
            self.assertEqual((out/'keep').read_bytes(), b'original')

    async def test_owned_resources_cleanup_reverse_order_on_open_failure(self):
        calls = []
        class Resource:
            def __init__(self, name): self.name = name
            async def close(self): calls.append(self.name)
        async def opener(config, resources):
            resources.extend([('usb', Resource('usb')), ('dvt', Resource('dvt'))])
            raise RuntimeError('open failed')
        with tempfile.TemporaryDirectory() as temp:
            result = await m.run_capture(config(Path(temp)/'out'), provider_opener=opener, contract_checker=lambda: {'synthetic': True})
            self.assertEqual(calls, ['dvt','usb'])
            self.assertEqual(result['error']['message'], 'open failed')

    async def test_slow_consumer_is_bounded_and_prefix_confirmed(self):
        writing = threading.Event()
        class SlowJournal(m.Journal):
            def append(self, record, raw):
                writing.set()
                time.sleep(.025)
                return super().append(record, raw)
        async def script(session):
            session.inbox.offer('notification', None, 1)
            while not writing.is_set():
                await asyncio.sleep(.001)
            session.inbox.offer('notification', None, 2)
            session.inbox.offer('notification', None, 3)
        factory, _ = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = await m.run_capture(config(root/'out', pending_messages=1), provider=provider(),
                                         session_factory=factory, journal_factory=SlowJournal, contract_checker=lambda: {'synthetic': True})
            self.assertEqual(result['error']['code'], 'slow_consumer')
            self.assertLessEqual(result['counts']['peak_pending_messages'], 1)
            self.assertEqual(result['confirmed']['records'], 2)

    async def test_cleanup_timeout_does_not_replace_capture_result(self):
        factory, _ = fake_session()
        class SlowClose(factory):
            async def disable(self):
                await asyncio.sleep(1)
        with tempfile.TemporaryDirectory() as temp:
            result = await self.capture(Path(temp), SlowClose)
            self.assertEqual(result['status'], 'failed')
            self.assertIsNone(result['error'])
            self.assertEqual(result['cleanup_errors'][0]['code'], 'timeout')

    async def test_bounded_parent_cancellation_cancels_underlying_operation(self):
        closed = asyncio.Event()
        async def work():
            try:
                await asyncio.sleep(10)
            finally:
                closed.set()
        task = asyncio.create_task(m.bounded(work(), 1, 'test'))
        await asyncio.sleep(.001)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())

    async def test_real_sdk_callbacks_app_only_no_context_manager_or_provider_reconnect(self):
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.channel import DTXChannel
        class DTX:
            logger = logging.getLogger('app-state-test')
            def __init__(self): self.calls=[]; self.opened=[]
            async def open_channel(self, cls):
                channel = DTXChannel(1, cls.IDENTIFIER, self)
                service = cls(DTXContext(channel=channel, connection=self))
                self.opened.append(service)
                return service
            async def send_dispatch(self, **kwargs):
                self.calls.append(kwargs)
                return 1
            async def cancel_channel(self, channel):
                channel._shutdown('test close')
        dtx = DTX()
        p = NS(dtx=dtx)
        inbox = m.Inbox(m.Limits())
        session = m.SDKSession(p, inbox, m.Limits())
        await session.start()
        service = dtx.opened[0]
        await service._channel.on_invoke('appState:', ['com.example.target', 4])
        await service._channel.on_notification({'time': b'raw'})
        await session.disable()
        await session.close_channel()
        self.assertEqual([call['method'] for call in dtx.calls], ['setApplicationStateNotificationsEnabled:']*2)
        self.assertEqual([call['args'] for call in dtx.calls], [(True,), (False,)])
        self.assertTrue(all(call['expects_reply'] is False for call in dtx.calls))
        self.assertEqual(inbox.accepted, 2)
        self.assertTrue(inbox.closed)
        self.assertEqual(service._channel._queue.maxsize, 256)
        self.assertEqual(service._channel._pending_tasks, set())

    async def test_sdk_queue_and_wire_gate_fail_explicitly(self):
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.channel import DTXChannel
        for oversized in (False, True):
            inbox = m.Inbox(m.Limits(sdk_queue=1))
            channel = DTXChannel(1, m.CHANNEL, NS(logger=logging.getLogger('test')))
            cls = m.service_class(inbox, m.Limits(sdk_queue=1))
            cls(DTXContext(channel=channel))
            msg = NS(aux_data=b'', payload_data=b'x'*(65537 if oversized else 1))
            channel._queue.put_nowait(msg)
            if not oversized:
                channel._queue.put_nowait(msg)
            self.assertEqual(inbox.error['code'], 'sdk_admission_budget')
            self.assertLessEqual(channel._queue.qsize(), 1)

    async def test_string_port_capture_manifest_preserves_raw_and_normalized(self):
        async def script(session):
            session.inbox.offer('notification', None, {'synthetic_fixture': True})
        factory, instances = fake_session(script)
        shared, anchor = rsd_provider('58474')
        with tempfile.TemporaryDirectory() as temp:
            c = config(Path(temp)/'out')
            c['transport'] = {'kind': 'rsd', 'host': '::1', 'port': 1234}
            result = await m.run_capture(c, provider=shared, identity_anchor=anchor, session_factory=factory,
                                         contract_checker=lambda: {'synthetic': True})
            diagnostic = result['rsd_service_port']
            self.assertEqual(diagnostic['status'], 'validated')
            self.assertEqual(diagnostic['raw_type'], 'builtins.str')
            self.assertEqual(diagnostic['raw_value'], {'type': 'str', 'value': '58474'})
            self.assertEqual(diagnostic['normalized'], 58474)
            self.assertEqual(result['confirmed']['records'], 1)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(json.loads((Path(temp)/'out/manifest.json').read_bytes())['rsd_service_port'], diagnostic)
            self.assertIs(type(shared.lockdown.peer_info['Services']['com.apple.instruments.dtservicehub']['Port']), str)
            self.assertEqual(instances[0].calls, ['app_on','app_off','channel_close'])
            shared.connect.assert_not_called()
            shared.close.assert_not_called()

    async def test_invalid_port_capture_manifest_preserves_type_before_subscription(self):
        shared, anchor = rsd_provider(False)
        factory, instances = fake_session()
        with tempfile.TemporaryDirectory() as temp:
            c = config(Path(temp)/'out')
            c['transport'] = {'kind': 'rsd', 'host': '::1', 'port': 1234}
            result = await m.run_capture(c, provider=shared, identity_anchor=anchor, session_factory=factory,
                                         contract_checker=lambda: {'synthetic': True})
            self.assertEqual(result['error']['code'], 'service_port_invalid')
            self.assertEqual(result['rsd_service_port']['raw_type'], 'builtins.bool')
            self.assertEqual(result['rsd_service_port']['raw_value'], {'type':'bool', 'value':False})
            self.assertIsNone(result['rsd_service_port']['normalized'])
            self.assertEqual(result['confirmed']['records'], 0)
            self.assertEqual(instances, [])

    async def test_owned_open_provider_port_diagnostics_without_device_connections(self):
        from pymobiledevice3 import lockdown
        from pymobiledevice3.remote import remote_service_discovery as rsd_sdk
        from pymobiledevice3.services.dvt.instruments import dvt_provider as dvt_sdk
        for raw, code in (('58474', None), (58474.0, 'service_port_invalid')):
            shared, anchor = rsd_provider(raw)
            resources, diagnostic = [], {}
            c = config('unused')
            c['transport'] = {'kind':'rsd', 'host':'::1', 'port':1234}
            with patch.object(lockdown, 'create_using_usbmux', AsyncMock(return_value=anchor)) as make_usb, \
                 patch.object(rsd_sdk, 'RemoteServiceDiscoveryService', Mock(return_value=shared.lockdown)), \
                 patch.object(dvt_sdk, 'DvtProvider', Mock(return_value=shared)) as make_dvt:
                if code:
                    with self.assertRaises(m.ProbeError) as ctx:
                        await m.open_provider(c, resources, diagnostics=diagnostic)
                    self.assertEqual(ctx.exception.code, code)
                    make_dvt.assert_not_called()
                    self.assertEqual(diagnostic['raw_type'], 'builtins.float')
                else:
                    self.assertIs(await m.open_provider(c, resources, diagnostics=diagnostic), shared)
                    self.assertEqual(diagnostic['normalized'], 58474)
                    self.assertEqual([name for name,_ in resources], ['usb','rsd','dvt'])
                make_usb.assert_awaited_once_with(serial='TEST-DEVICE', connection_type='USB', autopair=False, pair_timeout=0)

    async def test_sdk_serial_reader_retains_notification_aux_and_error_types(self):
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.channel import DTXChannel
        from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
        from pymobiledevice3.dtx.ns_types import NSError, NSDate
        inbox = m.Inbox(m.Limits())
        channel = DTXChannel(1, m.CHANNEL, NS(logger=logging.getLogger('test')))
        cls = m.service_class(inbox, m.Limits())
        cls(DTXContext(channel=channel))
        msg = DTXMessage(DTXMessageType.ERROR, channel_code=1)
        msg._payload_cache = NSError(42, 'remote-test', {'at': NSDate(3.5)})
        msg._payload_decoded = True
        msg.payload_data = memoryview(b'synthetic-cache-backed-payload')
        msg._aux_cache = [b'aux-bytes', 7]
        channel._queue.put_nowait(msg)
        task = asyncio.create_task(channel._reader_loop())
        for _ in range(100):
            if inbox.error:
                break
            await asyncio.sleep(.001)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(inbox.error['code'], 'remote_error_notification')
        record, _ = inbox.pop()
        self.assertEqual(record['payload']['type'], 'NSError')
        self.assertEqual(record['payload']['code']['value'], 42)
        self.assertEqual(record['payload']['user_info']['items'][0][1]['type'], 'NSDate')
        self.assertEqual(record['dtx_context']['decoded_aux']['items'][0]['hex'], b'aux-bytes'.hex())

    async def test_sdk_payload_decode_error_is_not_saved_as_null(self):
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.channel import DTXChannel
        from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
        inbox = m.Inbox(m.Limits())
        channel = DTXChannel(1, m.CHANNEL, NS(logger=logging.getLogger('test')))
        m.service_class(inbox, m.Limits())(DTXContext(channel=channel))
        msg = DTXMessage(DTXMessageType.OBJECT, channel_code=1)
        msg._payload_decoded = True
        msg._payload_decoded_exception = ValueError('synthetic bad archive')
        channel._queue.put_nowait(msg)
        await asyncio.wait_for(channel._reader_loop(), 1)
        self.assertEqual(inbox.error['code'], 'payload_decode')
        self.assertEqual(inbox.accepted, 0)

    async def test_partial_open_retains_owned_channel_for_cleanup(self):
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.channel import DTXChannel
        dtx = NS(logger=logging.getLogger('test'), cancel_channel=AsyncMock())
        async def open_channel(cls):
            cls(DTXContext(channel=DTXChannel(1, cls.IDENTIFIER, dtx)))
            raise RuntimeError('open rejected after construct')
        dtx.open_channel = open_channel
        session = m.SDKSession(NS(dtx=dtx), m.Inbox(m.Limits()), m.Limits())
        with self.assertRaises(RuntimeError):
            await session.start()
        await session.close_channel()
        dtx.cancel_channel.assert_awaited_once_with(session.service._channel)

    async def test_persist_failure_does_not_confirm_or_append_after_failed_write(self):
        class BrokenJournal(m.Journal):
            def commit(self, rows, event_bytes, index_bytes):
                if rows:
                    raise OSError('synthetic watermark failure')
                return super().commit(rows, event_bytes, index_bytes)
        async def script(session):
            session.inbox.offer('notification', None, 1)
            session.inbox.offer('notification', None, 2)
        factory, _ = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = await self.capture(root, factory, journal_factory=BrokenJournal)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['error']['message'], 'synthetic watermark failure')
            self.assertEqual(result['confirmed']['records'], 0)
            self.assertEqual(m.recover_prefix(root/'out')['records'], 0)
            self.assertEqual(result['counts']['accepted_not_confirmed'], 2)


class BurstTests(unittest.IsolatedAsyncioTestCase):
    async def test_paced_changes_converge_while_further_input_remains(self):
        with tempfile.TemporaryDirectory() as temp:
            result, observed=await run_burst_fixture(Path(temp)/'out',startup=1,changes=20)
            self.assertEqual(result['status'],'stopped')
            self.assertEqual(result['confirmed']['records'],21)
            self.assertEqual(result['counts']['omitted'],0)
            ongoing=[point for point in observed['trajectory'] if 8<=point['emitted'] and point['changes_sent']<point['changes_total']]
            self.assertTrue(ongoing)
            self.assertTrue(all(point['pending']<=4 for point in ongoing))
            self.assertEqual(result['counts']['accepted_not_confirmed'],0)

    async def test_sdk_64_sync_burst_followup_changes_slow_disk_and_convergence(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)/'out'
            result, observation = await run_burst_fixture(output)
            self.assertEqual(result['status'], 'stopped')
            self.assertIsNone(result['error'])
            self.assertEqual(observation['emitted_sequences'], list(range(1,77)))
            self.assertEqual(result['confirmed']['records'], 76)
            self.assertEqual(result['counts']['accepted_not_confirmed'], 0)
            self.assertEqual(result['counts']['omitted'], 0)
            self.assertEqual(result['sdk_queue_counts']['rejected'], 0)
            self.assertEqual(result['sdk_queue_counts']['discarded_before_dispatch'], 0)
            self.assertEqual(result['sdk_queue_counts']['peak_messages'], 64)
            self.assertGreaterEqual(observation['trajectory'][0]['pending'], 60)
            self.assertEqual(observation['trajectory'][-1]['pending'], 0)
            self.assertTrue(all(point['source_open'] for point in observation['trajectory']))
            self.assertEqual(result['counts']['unwritten_pending'], 0)
            self.assertEqual(observation['selectors'], ['setApplicationStateNotificationsEnabled:']*2)
            journal = result['phase_wall']['journal']
            self.assertEqual(journal['journal_append_wall']['count'], 76)
            self.assertEqual(journal['event_write_fsync_wall']['count'], 76)
            self.assertEqual(journal['index_write_fsync_wall']['count'], 76)
            self.assertEqual(journal['watermark_commit_wall']['count'], 77)
            self.assertEqual(result['phase_wall']['callback_and_queue']['sdk_decode_wall']['count'], 76)
            self.assertLessEqual(sum(p.stat().st_size for p in output.iterdir()), 1024**2)
            self.assertTrue(m.recover_prefix(output)['watermark_fully_verified'])

    async def test_encoded_pending_can_use_total_remaining_count_and_bytes_only(self):
        inbox = m.Inbox(m.Limits())
        for _ in range(256):
            inbox.offer('dispatch', 'applicationStateNotification:', ({'state_description':'Suspended'},))
        self.assertEqual(inbox.accepted, 256)
        self.assertTrue(all(type(raw) is bytes for raw in inbox.pending))
        inbox.offer('notification', None, 1)
        self.assertEqual(inbox.error['code'], 'capture_budget')
        self.assertEqual(inbox.omitted, 1)
        self.assertLessEqual(inbox.bytes, m.Limits().event_bytes)
        byte_limited = m.Inbox(m.Limits(event_bytes=2000))
        for _ in range(10):
            byte_limited.offer('notification', None, b'x'*200)
        self.assertEqual(byte_limited.error['code'], 'capture_budget')
        self.assertLessEqual(byte_limited.bytes, 2000)
        expired=m.Inbox(m.Limits())
        expired.deadline=time.monotonic()-1
        expired.offer('notification',None,1)
        self.assertEqual(expired.accepted,0)
        self.assertEqual(expired.after_stop_callbacks,1)

    async def test_sdk_queue_independent_byte_budget_and_shutdown_accounting(self):
        from pymobiledevice3.dtx.context import DTXContext
        from pymobiledevice3.dtx.channel import DTXChannel
        limits = m.Limits(sdk_queue_bytes=1000)
        inbox = m.Inbox(limits)
        channel = DTXChannel(1,m.CHANNEL,NS(logger=logging.getLogger('test')))
        m.service_class(inbox,limits)(DTXContext(channel=channel))
        message = NS(aux_data=b'a'*600,payload_data=b'')
        channel._queue.put_nowait(message)
        channel._queue.put_nowait(message)
        self.assertEqual(inbox.sdk_stats['rejected'],1)
        self.assertEqual(inbox.sdk_stats['peak_bytes'],600)
        self.assertEqual(inbox.error['code'],'sdk_admission_budget')
        channel._shutdown('test stop')
        self.assertEqual(inbox.sdk_stats['queued_bytes'],0)
        self.assertEqual(inbox.sdk_stats['dequeued']-inbox.sdk_stats['dispatched'],1)

    async def test_total_overflow_preserves_independent_confirmed_prefix(self):
        async def script(session):
            for _ in range(17):
                session.inbox.offer('dispatch','applicationStateNotification:',({'state_description':'Suspended'},))
        factory, _ = fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'out'
            result=await m.run_capture(config(output,messages=16,drain_s=2), provider=provider(),session_factory=factory,
                contract_checker=lambda:{'synthetic':True})
            self.assertEqual(result['status'],'failed')
            self.assertEqual(result['error']['code'],'capture_budget')
            self.assertEqual(result['confirmed']['records'],16)
            self.assertEqual(result['counts']['omitted'],1)
            self.assertEqual(m.recover_prefix(output)['records'],16)

    async def test_user_stop_during_burst_drains_prefix_without_extending_capture(self):
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'out'
            result, observed=await run_burst_fixture(output,changes=0,stop_after=1,drain_s=.02)
            self.assertEqual(result['status'],'partial')
            self.assertEqual(result['capture_stop_reason'],'user_stop')
            self.assertGreaterEqual(result['confirmed']['records'],1)
            self.assertLess(result['confirmed']['records'],64)
            self.assertEqual(result['counts']['accepted_not_confirmed'],64-result['confirmed']['records'])
            self.assertEqual(observed['emitted_sequences'],list(range(1,len(observed['emitted_sequences'])+1)))
            self.assertGreaterEqual(m.recover_prefix(output)['records'],result['confirmed']['records'])

    async def test_deadline_during_slow_write_returns_explicit_incomplete_prefix(self):
        writers=[]
        entered, release, finished=threading.Event(),threading.Event(),threading.Event()
        class HeldJournal(m.Journal):
            def __init__(self, output): super().__init__(output);writers.append(self)
            def append(self, record, raw):
                entered.set()
                release.wait(.5)
                try: return super().append(record,raw)
                finally: finished.set()
        async def script(session):
            for _ in range(4): session.inbox.offer('notification',None,{'state_description':'Suspended'})
        factory, _=fake_session(script)
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'out'
            try:
                result=await m.run_capture(config(output,duration_s=.1,drain_s=.02),provider=provider(),
                    session_factory=factory,journal_factory=HeldJournal,contract_checker=lambda:{'synthetic':True})
                self.assertEqual(result['status'],'partial')
                self.assertEqual(result['capture_stop_reason'],'duration_limit')
                self.assertGreater(result['counts']['accepted_not_confirmed'],0)
                self.assertTrue(any(e['code']=='prefix_incomplete' for e in result['cleanup_errors']))
                self.assertLess(result['capture_elapsed_s'],.2)
                self.assertEqual(result['phase_wall']['journal'],{'status':'unsettled_not_snapshotted'})
            finally:
                release.set()
                for _ in range(200):
                    if finished.is_set(): break
                    await asyncio.sleep(.005)
                self.assertTrue(finished.is_set())
                writers[0].close()


class ParentTests(unittest.TestCase):
    def test_parent_hard_stop_preserves_unknown_remote_cleanup(self):
        class Process:
            exitcode = None
            alive = True
            def start(self): pass
            def join(self, timeout): pass
            def is_alive(self): return self.alive
            def terminate(self): self.alive=False; self.exitcode=-1
            def kill(self): raise AssertionError('Already stopped')
        process = Process()
        results = Mock()
        results.get.side_effect = __import__('queue').Empty
        ctx = NS(Queue=Mock(return_value=results), Process=Mock(return_value=process))
        with tempfile.TemporaryDirectory() as temp, patch.object(m.multiprocessing, 'get_context', return_value=ctx), \
             patch.object(m, 'PARENT_DEADLINE_S', 1):
            result = m.run_with_parent_deadline(config(Path(temp)/'out'))
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['remote_resources_released'], 'unknown')
            self.assertEqual(result['error']['code'], 'parent_deadline_or_worker_exit')
            self.assertFalse(process.alive)
            results.close.assert_called_once()

    def test_parent_setup_failure_writes_separate_receipt_without_device(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(m.multiprocessing, 'get_context', side_effect=RuntimeError('IPC unavailable')):
            root = Path(temp)
            result = m.run_with_parent_deadline(config(root/'out'))
            self.assertEqual(result['status'], 'failed')
            self.assertFalse(result['device_commands'])
            self.assertTrue((root/'out/parent-result.json').exists())

    def test_complete_index_tail_without_watermark_is_unconfirmed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = m.Journal(root)
            item = {'seq': 1}
            raw = m.encode(item)
            journal.events.write(raw)
            journal.events.flush()
            journal.index.write(m.encode({'seq':1,'offset':0,'length':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}))
            journal.index.flush()
            journal.close()
            self.assertEqual(m.recover_prefix(root)['records'], 0)


if __name__ == '__main__':
    unittest.main()
