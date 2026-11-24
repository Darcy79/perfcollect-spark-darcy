"""Offline proof correlation, launch admission and process scopes."""
from dataclasses import replace
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_wechat_game_fps import WECHAT_PACKAGE, wechat_recording
from perfcollectharmony.app_recording import _BindingState, _Recording
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.recording_lifecycle import RecordingLimits
from perfcollectharmony.wechat_submitter import _trace_submitter, check_binding

LAYER = 'wagame-synthetic-xyzSurface'
QUEUE = '80001'
CHILD = WECHAT_PACKAGE + ':synthetic'
BOOT = '11111111-1111-4111-8111-111111111111'
NS = 1_000_000_000


def surface(producer=None, *, node=10, queue=QUEUE):
    output = (f'surface [{LAYER}] NodeId[{node}] LayerId[20]:\n'
              f'zOrder = 0, visibleNum = 1\nBufferQueue:\n  default-size = [1, 1], FIFO = 5, name = synthetic, uniqueId = {queue}, listenerClientPid = 123\n')
    if producer is not None:
        output += f'producerPid = {producer}\n'
    return CommandResult(('synthetic',), 0, output, '')


def binding_fixture(directory, producer=None):
    recording, data = wechat_recording(directory, include_fps=False)
    adapter = recording.adapter
    argv = (adapter.client.executable, '-t', 'SYNTHETIC', 'shell', 'ps -ef')
    processes = f'u0 123 1 0 0 0 0 {WECHAT_PACKAGE}\nu0 124 123 0 0 0 0 {CHILD}\nroot 300 1 0 0 0 0 render_service\n'

    def shell(key, command, *, timeout_s):
        if command == 'ps -ef':
            return CommandResult(argv, 0, processes, '', received_host_monotonic_ns=time.monotonic_ns())
        return recording.shell(key, command, timeout_s=timeout_s)

    def identity(key, pid, *, stop_event=None):
        return {'boot_id': CommandResult(('synthetic',), 0, BOOT, ''),
                'proc_stat': CommandResult(('synthetic',), 0, f'{pid} (synthetic) S ' + '0 ' * 18 + '50', '')}

    adapter.client.shell.side_effect = shell
    adapter.client.process_identity = Mock(side_effect=identity)
    adapter.client.render_service_surfaces.reset_mock()
    adapter.client.render_service_surfaces.return_value = surface(producer)
    recording.apps = adapter.recording_target_snapshot('SYNTHETIC')
    return recording, data


def prepare(recording, **kwargs):
    return recording.adapter.prepare_app_recording(
        recording.apps, 'bound', 'SYNTHETIC', WECHAT_PACKAGE,
        help_response=recording.help, connection_generation='offline', wechat_game=True, **kwargs)


def trace(pids=('123', '123'), *, queue=QUEUE, reply=True):
    def line(tid, pid, index, event, detail):
        return f'worker-{tid} ({pid}) [001] ... 10.{index:06}: {event}: {detail}\n'
    output = '# tracer: nop\n'
    for index, pid in enumerate(pids, 1):
        tick = index * 10
        output += line('940', pid, tick, 'binder_transaction',
                       f'transaction={index} dest_node=9 dest_proc=300 dest_thread=0 reply=0')
        output += line('920', '300', tick + 1, 'binder_transaction_received', f'transaction={index}')
        output += line('920', '300', tick + 2, 'tracing_mark_write',
                       f'B|300|H:FlushBuffer name: {LAYER} queueId: {queue} sequence: 1|M1')
        if reply:
            output += line('920', '300', tick + 3, 'binder_transaction',
                           f'transaction={index+100} dest_node=0 dest_proc={pid} dest_thread=940 reply=1')
    return output


class SubmitterTests(unittest.TestCase):
    def test_formal_prepare_binds_current_producer_and_records_child(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, data = binding_fixture(directory, producer=124)
            recording.prepared = prepare(recording)
            self.assertEqual(124, recording.prepared['target']['pid'])
            self.assertEqual(CHILD, recording.prepared['target']['process_name'])
            self.assertIn('-PID 124 ', recording.prepared['command'])
            result = recording.collect(data.replace(b'ProcId=123', b'ProcId=124').replace(
                WECHAT_PACKAGE.encode(), CHILD.encode()), points=2, wait_for_identity=False)
            self.assertEqual(2, result.sample_count)
            samples = [e['payload']['samples'][0] for e in recording.events if e['event'] == 'sample_batch']
            for sample in samples:
                target = sample['target']
                self.assertEqual(124, target['process_id'])
                self.assertEqual('wechat_render_subprocess', sample['metrics']['mem_pss_kb']['scope'])
                self.assertEqual({'pid': 124, 'name': CHILD, 'verified': True,
                                  'source': 'render_service_producer_pid'}, target['render_target'])
                self.assertTrue(target['process_instance']['value'])
                self.assertNotIn(LAYER, repr(sample))
            self.assertEqual(2, recording.adapter.client.render_service_surfaces.call_count)
            with self.assertRaisesRegex(ValueError, 'expired or already consumed'):
                recording.collect(data, wait_for_identity=False)

    def test_missing_producer_falls_back_without_ps_identity_or_listener_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = binding_fixture(directory)
            adapter = recording.adapter
            count = adapter.client.shell.call_count
            prepared = prepare(recording)
            self.assertEqual(count, adapter.client.shell.call_count)
            adapter.client.process_identity.assert_not_called()
            self.assertEqual(1, adapter.client.render_service_surfaces.call_count)
            self.assertIsNone(prepared['render_target'])
            self.assertEqual('host_fallback_no_render_submitter', prepared['render_target_reason'])
            self.assertEqual('wechat_host_process_unattributed', prepared['process_scope'])

    def test_owned_trace_is_consumed_once_without_repeating_preparation_query(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = binding_fixture(directory)
            adapter = recording.adapter

            def capture(key, *, timeout_s, max_bytes, stop_event):
                self.assertEqual(('SYNTHETIC', 4.0, 12 * 1024 * 1024),
                                 (key, timeout_s, max_bytes))
                start = time.monotonic_ns()
                output = trace()
                time.sleep(0.02)
                return CommandResult(('synthetic-owned-trace',), 0, output, '',
                                     started_host_monotonic_ns=start,
                                     received_host_monotonic_ns=time.monotonic_ns())

            recorder = Mock(side_effect=capture)
            result = adapter.bind_wechat_render_submitter('SYNTHETIC', trace_capture=recorder)
            self.assertEqual('verified', result['status'], result)
            recorder.assert_called_once()
            count = adapter.client.render_service_surfaces.call_count
            prepared = prepare(recording)
            self.assertEqual(count, adapter.client.render_service_surfaces.call_count)
            self.assertEqual('wechat_host_process', prepared['process_scope'])
            self.assertEqual('live_binder_flush_correlation', prepared['render_target']['source'])
            self.assertIsNone(prepare(recording)['render_target'])

    def test_trace_rejects_wrong_queue_mixed_senders_and_missing_reply(self):
        self.assertEqual(123, _trace_submitter(trace(), LAYER, QUEUE, '300'))
        self.assertIsNone(_trace_submitter(trace(queue='80002'), LAYER, QUEUE, '300'))
        self.assertIsNone(_trace_submitter(trace(pids=('123', '124')), LAYER, QUEUE, '300'))
        self.assertIsNone(_trace_submitter(trace(reply=False), LAYER, QUEUE, '300'))
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = binding_fixture(directory)
            old = CommandResult(('synthetic',), 0, trace(), '',
                                started_host_monotonic_ns=1, received_host_monotonic_ns=2)
            result = recording.adapter.bind_wechat_render_submitter(
                'SYNTHETIC', trace_capture=lambda *args, **kwargs: old)
            self.assertEqual('live_trace_unavailable', result['reason'])

    def test_startup_rejects_changed_queue_before_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, data = binding_fixture(directory, producer=123)
            recording.prepared = prepare(recording)
            recording.adapter.client.render_service_surfaces.return_value = surface(123, queue='80002')
            result = recording.collect(data, wait_for_identity=False)
            self.assertEqual(('failed', 'render_submitter_binding_lost', 0), (
                result.status, result.reason, result.sample_count))
            self.assertFalse(recording.terminal['local_transport_started'])

    def test_runtime_renewal_works_after_sixty_seconds_and_trace_downgrades(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = binding_fixture(directory, producer=123)
            prepared = prepare(recording)
            binding = recording.adapter._consume_wechat_preparation(prepared)
            core = _Recording(recording.adapter.client, prepared, RecordingLimits(**prepared['limits']), None, None,
                              recording.path, None, False, None, binding)
            now = binding.received_ns + 61 * NS
            with patch('perfcollectharmony.wechat_submitter.time.monotonic_ns', return_value=now):
                self.assertFalse(binding.fresh())
                self.assertIsNone(check_binding(core.client, binding, core.close))
                core.binding_state = _BindingState(identity_checked_ns=now, render_checked_ns=now)
                core.poll()
                self.assertFalse(core.close.is_set())
                self.assertEqual('wechat_host_process', core.game_attribution()[0])
                core.binding_state = replace(core.binding_state, render_checked_ns=now - 11 * NS)
                self.assertEqual(('wechat_host_process_unattributed', 'render_submitter_recheck_stale', None, None),
                                 core.game_attribution())
                core.binding_state = replace(core.binding_state, render_checked_ns=now)
                trace_binding = replace(binding, source='live_binder_flush_correlation')
                core.binding = trace_binding
                core.poll()
                self.assertFalse(core.close.is_set())
                self.assertEqual(('wechat_host_process_unattributed', 'render_submitter_evidence_expired', None, None),
                                 core.game_attribution())
                core.binding_state = _BindingState(now, 'target_instance_changed')
                core.poll()
                self.assertTrue(core.close.is_set())
                self.assertEqual('target_instance_changed', core.failure)


    def test_formal_samples_keep_fixed_instance_across_attribution_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, data = binding_fixture(directory, producer=123)
            recording.prepared = prepare(recording)
            active = []

            def remove_attribution():
                active[0].binding_state = _BindingState(time.monotonic_ns(), 'target_instance_unverified')

            with patch.object(_Recording, 'start_binding_monitor', side_effect=active.append, autospec=True):
                result = recording.collect(data, points=2, wait_for_identity=False, on_sample=remove_attribution)
            self.assertEqual(2, result.sample_count)
            samples = [e['payload']['samples'][0] for e in recording.events if e['event'] == 'sample_batch']
            first, second = samples
            first_target, second_target = first['target'], second['target']
            fixed = first_target['recording_process_instance']
            self.assertEqual(64, len(fixed))
            self.assertEqual(fixed, second_target['recording_process_instance'])
            self.assertIsNotNone(first_target['render_target'])
            self.assertIsNone(second_target['render_target'])
            self.assertEqual('target_instance_unverified', second_target['render_target_reason'])
            self.assertEqual('wechat_host_process_unattributed', second['metrics']['mem_pss_kb']['scope'])
            self.assertIsNotNone(first['metrics']['mem_pss_kb']['value'])
            self.assertIsNone(second['metrics']['mem_pss_kb']['value'])

    def test_other_blocks_and_manual_selection_do_not_supply_producer_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = binding_fixture(directory)
            adapter = recording.adapter
            adapter.client.render_service_surfaces.return_value = replace(
                surface(), stdout=surface().stdout + 'OtherBlock:\nproducerPid = 124\n')
            self.assertIsNone(prepare(recording)['render_target'])
            count = adapter.client.render_service_surfaces.call_count
            manual = prepare(recording, selected_pid=123)
            self.assertIsNone(manual['render_target'])
            self.assertEqual(123, manual['target']['pid'])
            self.assertEqual(count, adapter.client.render_service_surfaces.call_count)
