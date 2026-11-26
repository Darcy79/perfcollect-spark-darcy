"""Formal-path tests for the bounded WeChat owner/CPU corroboration."""
from dataclasses import replace
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from test_app_recording import APP, COLLECTOR, row
from test_wechat_submitter import CHILD, WECHAT_PACKAGE, binding_fixture, prepare, surface
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_recording import _Recording
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.wechat_submitter import CPU_SCREEN_SOURCE


def stat(pid, total, ticks=50):
    values = ['S'] + ['0'] * 19
    values[11], values[12], values[19] = str(total // 2), str(total - total // 2), str(ticks)
    return f'{pid} (name with ) here) ' + ' '.join(values)


def cpu_receipt(deltas=(4, 10), *, child_ticks=50):
    return tuple(CommandResult(('synthetic',), 0, '\n'.join(rows), '')
                 for rows in ((stat(123, 20), stat(124, 30)),
                              (stat(123, 20 + deltas[0]), stat(124, 30 + deltas[1], child_ticks))))


def fixture(directory, *, owner=124, producer=None, receipt=None):
    recording, data = binding_fixture(directory, producer=producer)
    client = recording.adapter.client
    client.render_service_surfaces.return_value = surface(producer, node=(owner << 32) + 10)
    client.wechat_cpu_screen = Mock(return_value=receipt or cpu_receipt())
    client.wechat_process_stat = Mock(side_effect=lambda key, pid, stop_event: CommandResult(
        ('synthetic',), 0, stat(pid, 50), ''))
    return recording, data


class CpuScreenTests(unittest.TestCase):
    def _same_name_xweb_candidates(self, directory, *, producer=None):
        recording, data = fixture(directory, producer=producer)
        client = recording.adapter.client
        name = WECHAT_PACKAGE + ':Native_libxwebcore0'
        original_shell = client.shell.side_effect

        def shell(key, command, *, timeout_s):
            response = original_shell(key, command, timeout_s=timeout_s)
            if command == 'ps -ef':
                text = response.stdout.replace(CHILD, name) + f'u0 125 123 0 0 0 0 {name}\n'
                return replace(response, stdout=text)
            return response

        client.shell.side_effect = shell
        recording.apps = recording.adapter.recording_target_snapshot('SYNTHETIC')
        ticks = {123: 50, 124: 60, 125: 70}
        client.wechat_candidate_stats = Mock(side_effect=lambda key, pids, stop_event: CommandResult(
            ('synthetic',), 0, '\n'.join(stat(pid, 50, ticks[pid]) for pid in pids), ''))
        client.wechat_process_stat = Mock(side_effect=lambda key, pid, stop_event: CommandResult(
            ('synthetic',), 0, stat(pid, 50, ticks[pid]), ''))
        return recording, data, name, ticks

    def test_same_name_runtime_candidates_do_not_inherit_creator_cpu_rank(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _, name, ticks = self._same_name_xweb_candidates(directory)
            client = recording.adapter.client
            client.wechat_cpu_screen.return_value = tuple(CommandResult(
                ('synthetic',), 0, '\n'.join(stat(pid, total, ticks[pid]) for pid, total in totals), '')
                for totals in (((123, 20), (124, 30), (125, 30)), ((123, 21), (124, 80), (125, 45))))
            prepared = prepare(recording)
            self.assertEqual(123, prepared['target']['pid'])
            self.assertEqual('wechat_host_process_unattributed', prepared['process_scope'])
            self.assertIsNone(prepared['render_target'])
            self.assertEqual('runtime_candidate_render_association_unverified', prepared['process_screening']['reason'])
            candidates = prepared['wechat_runtime_candidates']
            self.assertEqual([(124, name, 60), (125, name, 70)], [
                (item['pid'], item['process_name'], item['process_instance']['start_ticks']) for item in candidates])
            self.assertEqual([True, False], [item['layer_creator_observed'] for item in candidates])
            self.assertTrue(all(item['manual_selectable'] and item['runtime_role'] is None
                                and item['game_association'] is None for item in candidates))
            client.wechat_candidate_stats.assert_not_called()

    def test_exact_producer_distinguishes_same_name_runtime_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _, name, _ = self._same_name_xweb_candidates(directory, producer=125)
            prepared = prepare(recording)
            self.assertEqual((125, name), (prepared['target']['pid'], prepared['target']['process_name']))
            self.assertIn('-PID 125 ', prepared['command'])
            self.assertEqual({'pid': 125, 'name': name, 'source': 'render_service_producer_pid', 'verified': True},
                             prepared['render_target'])
            recording.adapter.client.wechat_candidate_stats.assert_not_called()

    def test_explicit_host_producer_keeps_separate_candidates_and_ticks_gate_manual_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, data, name, ticks = self._same_name_xweb_candidates(directory, producer=123)
            client = recording.adapter.client
            prepared = prepare(recording)
            self.assertEqual(123, prepared['target']['pid'])
            client.wechat_candidate_stats.assert_called_once()
            candidate = prepared['wechat_runtime_candidates'][1]
            self.assertEqual(125, candidate['pid'])
            with self.assertRaisesRegex(ValueError, 'process instance'):
                prepare(recording, selected_pid=125, selected_start_ticks=69)
            recording.prepared = prepare(recording, selected_pid=125,
                                         selected_start_ticks=candidate['process_instance']['start_ticks'])
            self.assertIn('-PID 125 ', recording.prepared['command'])
            self.assertIsNone(recording.prepared['render_target'])
            surface_calls = client.render_service_surfaces.call_count
            data = data.replace(b'ProcId=123', b'ProcId=125').replace(WECHAT_PACKAGE.encode(), name.encode())
            result = recording.collect(data, points=2, wait_for_identity=False)
            self.assertEqual(2, result.sample_count)
            for event in recording.events:
                if event['event'] == 'sample_batch':
                    sample, = event['payload']['samples']
                    self.assertEqual(125, sample['target']['process_id'])
                    self.assertEqual('wechat_process_unattributed', sample['metrics']['mem_pss_kb']['scope'])
                    self.assertIsNone(sample['target']['render_target'])
            self.assertEqual(surface_calls, client.render_service_surfaces.call_count)

        with tempfile.TemporaryDirectory() as directory:
            recording, data, _, ticks = self._same_name_xweb_candidates(directory, producer=123)
            recording.prepared = prepare(recording, selected_pid=125, selected_start_ticks=ticks[125])
            ticks[125] += 1
            result = recording.collect(data, wait_for_identity=False)
            self.assertEqual(('failed', 'target_instance_changed', 0), (result.status, result.reason, result.sample_count))

    def test_locks_child_or_host_without_claiming_render_submitter(self):
        for pid, name, scope, deltas in (
                (124, CHILD, 'wechat_process_unattributed', (4, 10)),
                (123, WECHAT_PACKAGE, 'wechat_host_process_unattributed', (10, 4))):
            with self.subTest(pid=pid), tempfile.TemporaryDirectory() as directory:
                recording, data = fixture(directory, owner=pid, receipt=cpu_receipt(deltas))
                client = recording.adapter.client
                ps_calls = client.shell.call_count
                recording.prepared = prepare(recording)
                self.assertEqual(ps_calls, client.shell.call_count)
                self.assertEqual(1, client.render_service_surfaces.call_count)
                self.assertEqual(([123, 124],), client.wechat_cpu_screen.call_args.args[1:])
                self.assertEqual({'candidate_count': 2, 'reason': None},
                                 {key: value for key, value in recording.prepared['process_screening'].items()
                                  if key != 'elapsed_ms'})
                self.assertIs(type(recording.prepared['process_screening']['elapsed_ms']), int)
                self.assertEqual(pid, recording.prepared['target']['pid'])
                self.assertFalse(recording.prepared['render_submitter_verified'])
                self.assertIsNone(recording.prepared['render_target'])
                data = data.replace(b'ProcId=123', f'ProcId={pid}'.encode()).replace(
                    WECHAT_PACKAGE.encode(), name.encode())
                result = recording.collect(data, points=2, wait_for_identity=False)
                self.assertEqual(2, result.sample_count, result)
                client.wechat_cpu_screen.assert_called_once()
                session = next(e['payload'] for e in recording.events if e['event'] == 'session_info')
                self.assertEqual(recording.prepared['process_screening'], session['process_screening'])
                events = [e for e in recording.events if e['event'] == 'sample_batch']
                for event in events:
                    sample, = event['payload']['samples']
                    self.assertEqual(scope, sample['metrics']['mem_pss_kb']['scope'])
                    self.assertEqual('layer_owner_cpu_corroborated', sample['metrics']['mem_pss_kb']['scope_reason'])
                    self.assertEqual(pid, sample['target']['process_id'])
                    self.assertIsNone(sample['target']['render_target'])
                    self.assertEqual(64, len(sample['target']['recording_process_instance']))
                    self.assertEqual('partial', sample['target']['process_instance']['status'])
                client.process_identity.assert_not_called()

    def test_unreadable_tied_or_reused_candidates_fall_back_with_reason(self):
        original = cpu_receipt()
        for receipt, reason in (
                (cpu_receipt((4, 4)), 'cpu_leader_tied'),
                (cpu_receipt((10, 4)), 'layer_owner_not_cpu_leader'),
                (cpu_receipt((4, 0)), 'layer_owner_cpu_inactive'),
                (cpu_receipt(child_ticks=51), 'candidate_instance_changed'),
                ((original[0], replace(original[1], stdout=original[1].stdout.rsplit('\n', 1)[0])), 'candidate_stat_missing'),
                ((replace(original[0], returncode=1), original[1]), 'cpu_screen_query_failed'),
                ((replace(original[0], timed_out=True),), 'cpu_screen_timeout'),
                ((replace(original[0], returncode=1, stdout=original[0].stdout.rsplit('\n', 1)[0],
                          stderr='cat: /proc/124/stat: Permission denied'), original[1]), 'candidate_stat_unreadable')):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                recording, _ = fixture(directory, receipt=receipt)
                prepared = prepare(recording)
                self.assertEqual(123, prepared['target']['pid'])
                self.assertIsNone(prepared['render_target'])
                self.assertEqual('host_fallback_no_render_submitter', prepared['render_target_reason'])
                self.assertEqual(reason, prepared['process_screening']['reason'])
                recording.adapter.client.wechat_cpu_screen.assert_called_once()

    def test_records_observed_elapsed_and_rejects_over_budget_receipt(self):
        for elapsed, reason in ((350, None), (2001, 'cpu_screen_timeout')):
            with self.subTest(elapsed=elapsed), tempfile.TemporaryDirectory() as directory:
                recording, _ = fixture(directory)
                now = [time.monotonic_ns()]
                client = recording.adapter.client

                def screen(*args, **kwargs):
                    now[0] += elapsed * 1_000_000
                    return cpu_receipt()

                client.wechat_cpu_screen.side_effect = screen
                with patch('perfcollectharmony.wechat_submitter.time', wraps=time) as clock:
                    clock.monotonic_ns.side_effect = lambda: now[0]
                    prepared = prepare(recording)
                self.assertEqual({'candidate_count': 2, 'elapsed_ms': elapsed, 'reason': reason},
                                 prepared['process_screening'])

    def test_reuses_cancellation_from_the_original_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = fixture(directory)
            client = recording.adapter.client
            stop = threading.Event()
            recording.apps = recording.adapter.recording_target_snapshot('SYNTHETIC', stop)

            def screen(key, pids, *, stop_event):
                self.assertIs(stop_event, stop)
                stop.set()
                return cpu_receipt()

            client.wechat_cpu_screen.side_effect = screen
            result = prepare(recording)
            self.assertIsNone(result['render_target'])
            self.assertFalse(result['recording_process_locked'])
            self.assertEqual('cancelled', result['process_screening']['reason'])
            client.wechat_cpu_screen.assert_called_once()

    def test_direct_producer_skips_cpu_screen_and_changed_starttime_blocks_start(self):
        with tempfile.TemporaryDirectory() as directory:
            direct, _ = fixture(directory, producer=124)
            self.assertTrue(prepare(direct)['render_submitter_verified'])
            direct.adapter.client.wechat_cpu_screen.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            recording, data = fixture(directory, receipt=cpu_receipt(child_ticks=51))
            # Both observations agree on 51, while the launch identity still reports 50.
            before, after = cpu_receipt(child_ticks=51)
            recording.adapter.client.wechat_cpu_screen.return_value = (
                replace(before, stdout=before.stdout.replace(stat(124, 30), stat(124, 30, 51))), after)
            recording.prepared = prepare(recording)
            self.assertTrue(recording.prepared['recording_process_locked'])
            result = recording.collect(data, wait_for_identity=False)
            self.assertEqual(('failed', 'target_instance_changed', 0),
                             (result.status, result.reason, result.sample_count))
            self.assertFalse(recording.terminal['local_transport_started'])

    def test_weak_binding_rechecks_layer_and_reports_stat_denial_without_boot_id(self):
        for decline, reason in (('permission', 'target_instance_unverified'),
                                ('layer', 'render_submitter_binding_lost')):
            with self.subTest(decline=decline), tempfile.TemporaryDirectory() as directory:
                recording, data = fixture(directory)
                client = recording.adapter.client
                client.process_identity.side_effect = AssertionError('weak binding must not read boot ID')
                recording.prepared = prepare(recording)
                if decline == 'permission':
                    client.wechat_process_stat.side_effect = None
                    client.wechat_process_stat.return_value = CommandResult(('synthetic',), 1, '', 'Permission denied')
                else:
                    client.render_service_surfaces.return_value = surface(node=(124 << 32) + 11)
                result = recording.collect(data, wait_for_identity=False)
                self.assertEqual(('failed', reason, 0), (result.status, result.reason, result.sample_count))
                client.process_identity.assert_not_called()

    def test_runtime_layer_loss_keeps_process_metrics_and_recovers_until_stop_or_reuse(self):
        ns = 1_000_000_000
        for pid, name, scope, deltas, reuse in (
                (123, WECHAT_PACKAGE, 'wechat_host_process_unattributed', (10, 4), False),
                (124, CHILD, 'wechat_process_unattributed', (4, 10), True)):
            with self.subTest(pid=pid), tempfile.TemporaryDirectory() as directory:
                recording, _ = fixture(directory, owner=pid, receipt=cpu_receipt(deltas))
                client = recording.adapter.client
                recording.prepared = prepare(recording)
                original_shell = client.shell.side_effect

                def shell(key, command, *, timeout_s):
                    result = original_shell(key, command, timeout_s=timeout_s)
                    if command == 'ps -ef' and threading.current_thread().name == 'harmony-collector-identity':
                        return replace(result, stdout=result.stdout + f'u0 {COLLECTOR} 1 0 0 0 0 SP_daemon\n')
                    return result

                client.shell.side_effect = shell
                node = (pid << 32) + 10
                allowed = threading.Semaphore(0)
                ready = threading.Semaphore(0)
                monitor = []
                sample_count = 0
                now = time.monotonic_ns()
                start_monitor = _Recording.start_binding_monitor

                def start(core):
                    monitor.append(core)
                    closed = core.binding_closed
                    real_wait = closed.wait

                    def wait(period):
                        nonlocal now
                        self.assertEqual(4, period)
                        ready.release()
                        while not real_wait(.005):
                            if allowed.acquire(blocking=False):
                                now += period * ns
                                return False
                        return True

                    closed.wait = wait
                    start_monitor(core)
                    self.assertTrue(ready.acquire(timeout=2))

                transitions = [
                    'layer_changed', 'layer_changed', 'layer_changed', 'layer_changed',
                    'restored', 'identity_denied', 'restored', 'pid_reused' if reuse else 'stop',
                ]

                def on_sample():
                    nonlocal sample_count
                    transition = transitions[sample_count]
                    sample_count += 1
                    if transition == 'stop':
                        return
                    client.render_service_surfaces.return_value = surface(node=node + (transition == 'layer_changed'))
                    identity = CommandResult(('synthetic',), 0, stat(pid, 50, 51 if transition == 'pid_reused' else 50), '')
                    if transition == 'identity_denied':
                        identity = CommandResult(('synthetic',), 1, '', 'Permission denied')
                    client.wechat_process_stat.side_effect = None
                    client.wechat_process_stat.return_value = identity
                    allowed.release()
                    if transition == 'pid_reused':
                        monitor[0].binding_thread.join(timeout=2)
                        self.assertFalse(monitor[0].binding_thread.is_alive())
                    else:
                        self.assertTrue(ready.acquire(timeout=2))

                data = b''.join(row(i) for i in range(len(transitions) + 1))
                data = data.replace(b'ProcId=123', f'ProcId={pid}'.encode()).replace(APP.encode(), name.encode())
                with (patch('perfcollectharmony.app_recording.time', wraps=time) as clock,
                      patch.object(_Recording, 'start_binding_monitor', autospec=True, side_effect=start)):
                    clock.monotonic_ns.side_effect = lambda: now
                    result = recording.collect(data, points=None if reuse else len(transitions), on_sample=on_sample)

                self.assertEqual(('failed', 'target_instance_changed') if reuse else ('cancelled', 'user_stop'),
                                 (result.status, result.reason))
                self.assertEqual(len(transitions), result.sample_count)
                self.assertFalse(monitor[0].binding_thread.is_alive())
                self.assertEqual(8, client.render_service_surfaces.call_count)
                self.assertEqual(9 if reuse else 8, client.wechat_process_stat.call_count)
                client.wechat_cpu_screen.assert_called_once()
                client.process_identity.assert_not_called()

                samples = [event['payload']['samples'][0] for event in recording.events
                           if event['event'] == 'sample_batch']
                expected = [CPU_SCREEN_SOURCE, *(['render_submitter_binding_lost'] * 4), CPU_SCREEN_SOURCE,
                            'target_instance_unverified', CPU_SCREEN_SOURCE]
                self.assertEqual(1, len({sample['target']['recording_process_instance'] for sample in samples}))
                for sample, reason in zip(samples, expected, strict=True):
                    target = sample['target']
                    self.assertEqual(scope, target['process_scope'])
                    self.assertEqual(reason, target['process_scope_reason'])
                    self.assertIsNone(target['render_target'])
                    unknown = reason == 'target_instance_unverified'
                    self.assertEqual('unknown' if unknown else 'partial', target['process_instance']['status'])
                    for metric_name, value in (('cpu_process_pct', 12), ('mem_pss_kb', 500)):
                        metric = sample['metrics'][metric_name]
                        self.assertEqual((scope, reason, None if unknown else value),
                                         (metric['scope'], metric['scope_reason'], metric['value']))

    def test_pid_budget_ambiguity_and_shell_failure_propagation(self):
        with tempfile.TemporaryDirectory() as directory:
            recording, _ = fixture(directory, owner=999)
            prepared = prepare(recording)
            self.assertEqual('layer_owner_not_in_candidates', prepared['process_screening']['reason'])
            recording.adapter.client.wechat_cpu_screen.assert_not_called()
            process = recording.apps['evidence']['processes']
            process['stdout'] += f'u0 125 1 0 0 0 0 {WECHAT_PACKAGE}\n'
            recording.apps['apps'][0]['pids'] = [123, 125]
            with self.assertRaises(ValueError):
                prepare(recording)

        client = HarmonyAdapter.bounded('never-launch-hdc').client
        stop = threading.Event()
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=cpu_receipt()) as run:
            client.wechat_cpu_screen('SYNTHETIC', [123, 124], stop_event=stop)
        self.assertEqual(2, run.call_count)
        for call in run.call_args_list:
            args, kwargs = call
            self.assertEqual(32768, args[2])
            self.assertEqual({'stop_event': stop}, kwargs)
            self.assertEqual('cat /proc/123/stat /proc/124/stat', args[0][-1])
        self.assertEqual(2, run.call_args_list[0].args[1])
        self.assertGreater(run.call_args_list[0].args[1], run.call_args_list[1].args[1])
        for malformed in ([True], ['123;extra'], [1, 1], range(10)):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                client.wechat_cpu_screen('SYNTHETIC', malformed, stop_event=stop)
