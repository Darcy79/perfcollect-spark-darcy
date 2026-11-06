"""No provider/network: real C decoding and real SDK two-channel dispatch."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from perfcollectios import app_sync_diagnostic as sync, activity_frame_probe as probe
from perfcollectios import native_activity_decoder as native, frame_presented_stats as stats
from test_activity_stop_tail import guarded_sdk
from test_native_activity_realtime import encode_native, notice
from test_native_activity_decoder import op, push

HERE = Path('docs-local/ios-wechat-laya-sync-20261103')
PUBLIC = Path(__file__).resolve().parents[3].joinpath('docs-local')
ATTRS = ['pid', 'physFootprint', 'uniqueID', 'startAbsTime']


def candidates():
    return [{'pid': p, 'name': name, 'native_instance': {},
             'discovery_ref': {'file': 'synthetic-discovery.json', 'sha256': 'a' * 64},
             'miniapp_ownership': 'unknown'} for p, name in [(3040, 'synthetic-wechat'), (4255, 'synthetic-candidate')]]


def config(output, duration=.12):
    return {'execute': True, 'allow_all_process': True, 'review': 'offline-app-sync-synthetic-20261103',
            'app_id': 'com.synthetic.xin', 'pid': 3040, 'output': str(output),
            'transport': {'kind': 'usb', 'serial': 'forbidden-offline-provider'},
            'derivation_backend': 'native-frames-v1', 'synthetic': True, 'limits': {'duration_s': duration}}


def synthetic_two_pid_stream():
    from test_frame_presented_stats import FORMAT, arguments
    columns = ['time','process','thread','event-type','format-string','backtrace',
               'subsystem','category','sender-image-path','process-image-path',
               'message','scope','identifier','name']
    schema = op(0x68)*2 + push(b'os-signpost\0')[0]
    schema += b''.join(push(col.encode()+b'\0')[0] for col in columns) + op(0x69,len(columns)) + op(1)
    def padded(value):
        return push(value)[1]
    events = bytearray(schema)
    for pid, frame_count in ((3040,60),(4255,120)):
        _, scalars = arguments(n=frame_count)
        message = [[padded(kind),padded(value)] for kind,value in scalars]
        process=[pid.to_bytes(4,'little'),padded(b'fixture\0')]
        for tick,event in [(1000000000000,b'Begin'),(1000024000000,b'End')]:
            values=[tick.to_bytes(8,'little'),process,[(pid+1).to_bytes(4,'little'),process],
                    padded(event+b'\0'),padded(FORMAT.encode()+b'\0'),None,
                    padded(b'com.apple.FramePacing\0'),padded(b'FrameStats\0'),
                    padded(b'/synthetic/sender\0'),padded(b'/synthetic/process\0'),
                    message,padded(b'Process\0'),padded(b'object\0'),padded(b'PresentedFrameStats\0')]
            events.extend(b''.join(encode_native(value) for value in values)+op(2))
    return bytes(events)


class OfflineDvt:
    """One real DTXConnection, no socket; two real TapService/channel queues."""
    def __init__(self, blob, *, close_fail=False):
        from pymobiledevice3.dtx.connection import DTXConnection
        writer = Mock();writer.wait_closed = AsyncMock();writer.get_extra_info.return_value = None
        self.dtx = DTXConnection(asyncio.StreamReader(), writer)
        self.dtx._handshake_done.set_result(None)
        self.dtx.send_dispatch = self.dispatch
        self.dtx.open_channel = self.open_channel
        self.blob, self.close_fail = blob, close_fail
        self.counter, self.jobs, self.channels, self.requests = 0, [], {}, []
        self.started = 0

    async def connect(self):pass

    async def open_channel(self, identifier, service_cls):
        from pymobiledevice3.dtx.channel import DTXChannel
        code = 4 if identifier.endswith('sysmontap') else 2
        channel = DTXChannel(code, identifier, self.dtx)
        service = service_cls(self.dtx.ctx.child(channel=channel))
        self.dtx._channels[code] = self.channels[code] = channel
        self.dtx._services[code] = service
        channel._start()
        return service

    def wire(self, code, payload=None, *, reply=None, data=False):
        from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
        from pymobiledevice3.dtx.fragment import DTXFragment
        self.counter += 1
        m = DTXMessage(type=DTXMessageType.OK if reply else (DTXMessageType.DATA if data else DTXMessageType.OBJECT),
            channel_code=0 if reply else -code, identifier=reply or 10000 + self.counter, conversation_index=1 if reply else 0)
        if not reply:
            if data:m.payload_data = memoryview(payload)
            else:m.payload = payload
        raw = b''.join(m.chunks())
        f = DTXFragment(index=0, count=1, data_size=len(raw), identifier=m.identifier,
                       channel_code=m.channel_code, conversation_index=m.conversation_index, payload=memoryview(raw))
        self.dtx._reader.feed_data(b''.join(f.chunks()))

    async def dispatch(self, channel_code, method, args, expects_reply=True):
        self.counter += 1;identifier = self.counter
        self.requests.append((channel_code, method))
        if expects_reply:self.dtx._pending_replies[identifier] = asyncio.get_running_loop().create_future()
        if method == 'start':
            if channel_code == 2:self.jobs.append(asyncio.create_task(self.emit_frames()))
            if channel_code == 4:self.jobs.append(asyncio.create_task(self.emit_memory()))
        if method == '_channelCanceled:':
            if self.close_fail and int(args[0]) == 4:
                self.dtx._pending_replies.pop(identifier, None)
                raise RuntimeError('synthetic Sysmon cancel send failed')
            self.jobs.append(asyncio.create_task(self.reply(identifier, int(args[0]))))
        return identifier

    async def emit_frames(self):
        await asyncio.sleep(.005)
        self.wire(2, notice({'mach_continuous': 1, 'since1970': 1793676135.0, 'numerator': 125, 'denominator': 3}))
        self.wire(2, self.blob, data=True)

    async def emit_memory(self):
        await asyncio.sleep(.01)
        self.wire(4, [{'Processes': {3040: [3040, 100000, 1, 11], 4255: [4255, 900000, 2, 22]},
                       'StartMachAbsTime': 100, 'EndMachAbsTime': 200, 'Type': 5}])
        await asyncio.sleep(.025)
        self.wire(4, [{'Processes': {4255: [4255, 910000, 2, 22]},
                       'StartMachAbsTime': 200, 'EndMachAbsTime': 300, 'Type': 5}])

    async def reply(self, identifier, code):
        # Real encoded wire reply, plus one queued stop-tail notification.
        self.wire(code, {'k': 1024})
        await asyncio.sleep(.003)
        self.wire(0, reply=identifier)

    def sessions(self):
        from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
        a = probe._make_sdk_session(self, probe.Limits(), python_parser=False)
        m = probe._make_sdk_session(self, probe.Limits(), python_parser=False)
        m.tap = Sysmontap(self, ATTRS, [], interval_ms=1000)
        m.tap._config['ur'] = 1000
        self.dtx._reader_task = asyncio.create_task(self.dtx._process_incoming_fragments())
        return {'activity': a, 'memory': m, 'attributes': ATTRS}

    async def close(self):
        for job in self.jobs:
            if not job.done():job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        await self.dtx.aclose()


class SyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.blob = synthetic_two_pid_stream()

    def test_real_SDK_same_connection_two_sources_and_C_pid_replays(self):
        async def scenario():
            with guarded_sdk() as (_, budget), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob);points = []
                try:
                    with patch.object(probe, '_open_real_provider', side_effect=AssertionError('Provider forbidden')):
                        result = await sync.run_owned(dvt, config(Path(temp) / 'run'), candidates=candidates(),
                                  emit=lambda p: points.append(p) or True, _fixtures=dvt.sessions())
                    self.assertEqual(result['status'], 'local_sources_completed', result)
                    self.assertEqual(result['frames']['ACKed_points'], 1)
                    memory = [p for p in points if p['source'] == 'sysmon']
                    self.assertEqual([p['value'] for p in memory], [100000, 900000, None, 910000])
                    self.assertEqual(memory[2]['status'], 'missing_process_row')
                    self.assertTrue(all(p['pid'] == 3040 for p in points if p['source'] == 'frames'))
                    replays = sync.replay_candidates(Path(temp) / 'run/activity', candidates())
                    rates = [r['windows'][0]['conditional_Frames_per_second_candidate']['approximation'] for r in replays]
                    self.assertNotEqual(rates[0], rates[1]);self.assertAlmostEqual(rates[1], 120, delta=1)
                    self.assertFalse(any(e['kind'] == 'reader_exception' for e in budget.snapshot()['events']))
                    self.assertEqual(set(dvt.dtx._channels), {0})  # Caller-owned control remains live.
                    self.assertNotIn('_process_message', dvt.dtx.__dict__)
                    self.assertTrue(all(c._queue.maxsize == 2 for c in dvt.channels.values()))
                    receipt = {'synthetic_two_pid_source': True, 'device_operations': False,
                        'source_blob_sha256': hashlib.sha256(self.blob).hexdigest(), 'native_pid_rates': rates,
                        'points': points, 'result': result, 'wire_budget': budget.snapshot(),
                        'replay_summary': [{k: r[k] for k in ('pid', 'decode_status', 'coverage', 'metrics')} for r in replays]}
                    HERE.mkdir(exist_ok=True)
                    (HERE / 'offline-two-source.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding='utf-8')
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_one_source_close_failure_preserves_other_ACKs(self):
        async def scenario():
            with guarded_sdk(), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob, close_fail=True);points = []
                try:
                    result = await sync.run_owned(dvt, config(Path(temp) / 'run'), candidates=candidates(),
                              emit=lambda p: points.append(p) or True, _fixtures=dvt.sessions())
                    self.assertEqual(result['memory']['status'], 'failed')
                    self.assertEqual(result['activity']['status'], 'completed')
                    self.assertEqual(result['frames']['ACKed_points'], 1)
                    self.assertGreater(result['memory']['ACKed_points'], 0)
                    self.assertEqual(result['status'], 'failed')
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_instance_change_dead_and_missing_never_zero_or_rebound(self):
        with tempfile.TemporaryDirectory() as temp:
            points = [];sink = sync.Projector(Path(temp), 'sysmon', lambda p: points.append(p) or True)
            try:
                p = sync.MemoryProjection(sink, candidates(), ATTRS)
                for row in [{'Processes': {3040: [3040, 100, 1, 11]}},
                            {'Processes': {3040: [3040, 101, 3, 33]}},
                            {'Processes': {}, 'DeadProcesses': [4255], 'Type': 5}]:p.accept(row, {'seq': 1}, 100)
                self.assertEqual(points[0]['value'], 100)
                self.assertIsNone(points[2]['value']);self.assertEqual(points[2]['status'], 'process_instance_changed_or_dead')
                self.assertTrue(all(x['baseline_subtracted'] is False for x in points))
                self.assertEqual(p.invalid, {3040, 4255})
            finally:sink.ledger.close()

    def test_discovery_no_heuristic_relationship_or_new_pid(self):
        rows = [{'pid': 3040, 'name': 'WeChat'}, {'pid': 4255, 'name': 'not-proven-child', 'path': '/other/bin'}]
        chosen = sync.select_candidates(rows, 3040, selected_pids=[4255])
        self.assertEqual(chosen[1]['relationship_to_bundle'], 'unknown')
        self.assertEqual(len(sync.select_candidates(rows, 3040)), 1)
        with self.assertRaises(ValueError):sync.select_candidates(rows, 3040, selected_pids=[999])
        with self.assertRaises(ValueError):sync.select_candidates(rows, 0)

    def test_raw_and_point_budgets_and_receiver_ACK(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp);l = sync.Ledger(root, 'tiny', 10, 10)
            try:
                l.append({'a': 1})
                with self.assertRaises(probe.ProbeError):l.append({'b': 2})
                self.assertEqual(l.count, 1)
            finally:l.close()
            sink = sync.Projector(root, 'bad-receiver', lambda p: None)
            try:
                with self.assertRaises(probe.ProbeError):sink.publish({'pid': 3040})
                self.assertEqual(sink.state()['confirmed_points'], 1)
                self.assertEqual(sink.acked, 0)
            finally:sink.ledger.close()

    def test_no_frame_data_outputs_missing_by_absence(self):
        with tempfile.TemporaryDirectory() as temp:
            points = [];sink = sync.Projector(Path(temp), 'frames', lambda p: points.append(p) or True)
            try:
                projector = sync.FrameProjection(sink, 3040)
                projector.accept({'role': 'metadata'})
                self.assertEqual(points, []);self.assertEqual(sink.state()['ACKed_points'], 0)
            finally:sink.ledger.close()

    def test_user_stop_retains_confirmed_points_and_cancels_both(self):
        async def scenario():
            with guarded_sdk(), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob);points = [];stop = asyncio.Event()
                def emit(p):
                    points.append(p)
                    if len(points) >= 3:stop.set()
                    return True
                try:
                    result = await sync.run_owned(dvt, config(Path(temp) / 'run', .3), candidates=candidates(),
                              emit=emit, stop_event=stop, _fixtures=dvt.sessions())
                    self.assertTrue(stop.is_set());self.assertGreaterEqual(len(points), 3)
                    self.assertEqual(result['activity']['capture_stop_reason'], 'user_stop')
                    self.assertEqual(set(dvt.dtx._channels), {0})
                    self.assertEqual(result['frames']['confirmed_points'], result['frames']['ACKed_points'])
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_owned_provider_never_opened_or_closed_by_probe(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                dvt = SimpleNamespace(close=AsyncMock());session = SimpleNamespace(
                    start=AsyncMock(), read=AsyncMock(side_effect=EOFError('fixture')), close=AsyncMock())
                ac = config(Path(temp) / 'a');ac.pop('synthetic')
                with patch.object(probe, '_make_sdk_session', return_value=session), patch.object(probe, '_open_real_provider', side_effect=AssertionError('open forbidden')):
                    await probe.run_capture(ac, emit=lambda e: None, owned_provider=dvt)
                dvt.close.assert_not_called()
                session.start.assert_awaited_once()
        asyncio.run(scenario())

    def test_production_injected_DVT_path_uses_paced_Sysmon_without_provider(self):
        async def scenario():
            with guarded_sdk(), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob);points = []
                dvt.dtx._reader_task = asyncio.create_task(dvt.dtx._process_incoming_fragments())
                dvt.connect = AsyncMock(side_effect=AssertionError('Owned provider connect forbidden'))
                info = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), sysmon_process_attributes=AsyncMock(return_value=ATTRS))
                ac = config(Path(temp) / 'run');ac.pop('synthetic')
                try:
                    with patch('pymobiledevice3.services.dvt.instruments.device_info.DeviceInfo', return_value=info), \
                         patch.object(probe, '_open_real_provider', side_effect=AssertionError('forbidden opener')):
                        result = await sync.run_owned(dvt, ac, candidates=candidates(), emit=lambda p: points.append(p) or True)
                    self.assertEqual(result['status'], 'local_sources_completed', result)
                    self.assertEqual(result['memory']['process_attributes'], ATTRS)
                    self.assertEqual(result['memory']['profile'], 'existing_minimal_paced_1000ms_ur1000')
                    self.assertEqual(result['frames']['ACKed_points'], 1)
                    self.assertNotIn('_process_message', dvt.dtx.__dict__)
                    self.assertEqual(set(dvt.dtx._channels), {0})
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_Activity_start_failure_does_not_erase_or_stop_Sysmon(self):
        async def scenario():
            with guarded_sdk(), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob);points = [];fixtures = dvt.sessions()
                fixtures['activity'].start = AsyncMock(side_effect=RuntimeError('synthetic Activity start failed'))
                try:
                    result = await sync.run_owned(dvt, config(Path(temp) / 'run'), candidates=candidates(),
                              emit=lambda p: points.append(p) or True, _fixtures=fixtures)
                    self.assertEqual(result['activity']['status'], 'failed')
                    self.assertEqual(result['memory']['status'], 'completed')
                    self.assertEqual(result['memory']['ACKed_points'], 4)
                    self.assertEqual(result['frames']['ACKed_points'], 0)
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_Sysmon_start_failure_keeps_Activity_source(self):
        async def scenario():
            with guarded_sdk(), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob);fixtures = dvt.sessions()
                fixtures['memory'].start = AsyncMock(side_effect=RuntimeError('synthetic Sysmon start failed'))
                try:
                    result = await sync.run_owned(dvt, config(Path(temp) / 'run'), candidates=candidates(), emit=lambda p: True, _fixtures=fixtures)
                    self.assertEqual(result['memory']['status'], 'failed')
                    self.assertEqual(result['activity']['status'], 'completed')
                    self.assertEqual(result['frames']['ACKed_points'], 1)
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_memory_packet_decode_error_and_budget_failure_preserve_raw_prefix(self):
        async def scenario():
            with guarded_sdk(), tempfile.TemporaryDirectory() as temp:
                dvt = OfflineDvt(self.blob);fixtures = dvt.sessions()
                original = fixtures['memory'].read;seen = 0
                async def bad_read():
                    nonlocal seen
                    seen += 1
                    if seen == 1:return 'data', b'invalid-bplist'
                    return await original()
                fixtures['memory'].read = bad_read
                try:
                    result = await sync.run_owned(dvt, config(Path(temp) / 'run'), candidates=candidates(), emit=lambda p: True, _fixtures=fixtures)
                    self.assertEqual(result['memory']['status'], 'failed')
                    self.assertGreaterEqual(result['memory']['confirmed_raw_packets'], 1)
                    self.assertEqual(result['activity']['status'], 'completed')
                    self.assertEqual(result['frames']['ACKed_points'], 1)
                finally:await dvt.close()
        asyncio.run(scenario())

    def test_discover_owned_saves_raw_snapshot_and_exact_bounded_selection(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as temp:
                rows = [{'pid': 3040, 'name': 'WeChat', 'path': '/WeChat', 'uniqueID': 999},
                        {'pid': 4255, 'name': 'another', 'path': '/other', 'startAbsTime': 123}]
                info = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), service=SimpleNamespace(running_processes=AsyncMock(return_value=rows)))
                control = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), process_identifier_for_bundle_identifier=AsyncMock(return_value=3040))
                ready = asyncio.get_running_loop().create_future();ready.set_result(None)
                owner = SimpleNamespace(dtx=SimpleNamespace(_closed=False, _handshake_done=ready))
                with patch('pymobiledevice3.services.dvt.instruments.device_info.DeviceInfo', return_value=info), \
                     patch('pymobiledevice3.services.dvt.instruments.process_control.ProcessControl', return_value=control):
                    found = await sync.discover_owned(owner, Path(temp) / 'discovery', selected_pids=[4255])
                self.assertEqual(sync.validate_candidates(found['candidates']), [3040, 4255])
                self.assertFalse(found['complete_child_process_discovery'])
                ref = found['discovery_ref'];raw = (Path(temp) / 'discovery' / ref['file']).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), ref['sha256'])
                self.assertEqual(found['candidates'][1]['relationship_to_bundle'], 'unknown')
                control.process_identifier_for_bundle_identifier.assert_awaited_once_with('com.tencent.xin')
        asyncio.run(scenario())

    def test_closed_borrowed_provider_is_rejected_without_connect(self):
        async def scenario():
            ready = asyncio.get_running_loop().create_future();ready.set_result(None)
            owner = SimpleNamespace(dtx=SimpleNamespace(_closed=True, _handshake_done=ready), connect=AsyncMock())
            with self.assertRaises(ValueError):sync.BorrowedDvt(owner)
            owner.connect.assert_not_called()
        asyncio.run(scenario())

    def test_identity_names_from_discovery_are_not_assumed_same_namespace(self):
        with tempfile.TemporaryDirectory() as temp:
            points = [];sink = sync.Projector(Path(temp), 'sysmon', lambda p: points.append(p) or True)
            try:
                cs = candidates();cs[0]['native_instance'] = {'uniqueID': 999}
                projector = sync.MemoryProjection(sink, cs, ATTRS)
                projector.accept({'Processes': {3040: [3040, 100, 1, 11]}}, {'seq': 1}, 100)
                self.assertEqual(points[0]['status'], 'available')
                self.assertEqual(points[0]['cross_source_instance_equivalence'], 'unknown')
            finally:sink.ledger.close()

    def test_missing_or_changed_frame_binding_keeps_no_numeric_value(self):
        with tempfile.TemporaryDirectory() as temp:
            points = [];sink = sync.Projector(Path(temp), 'frames', lambda p: points.append(p) or True)
            try:
                projected = sync.FrameProjection(sink, 3040, invalid_pids={3040})
                collector = native.FrameAccumulator(projected.accept)
                collector.ref = {'file': 'synthetic-data', 'seq': 1}
                collector.mapping_notice({'mach_continuous': 1, 'since1970': 0., 'numerator': 125, 'denominator': 3}, 1)
                with native.Decoder(3040, on_row=collector.selected) as decoder:decoder.feed(self.blob);decoder.finish()
                self.assertEqual(len(points), 1);self.assertIsNone(points[0]['value'])
                self.assertEqual(points[0]['status'], 'process_instance_changed_or_dead')
            finally:sink.ledger.close()


if __name__ == '__main__':unittest.main()
