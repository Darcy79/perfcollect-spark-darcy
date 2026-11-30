import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_temperature_source import FakeDiagnostics, FakeLockdown
from perfcollectios import temperature_sidecar as sidecar
from perfcollectios import temperature_source


def paired_usb():
    lockdown = FakeLockdown()
    lockdown.paired = True
    lockdown.udid = 'fixture'
    lockdown.service = SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB'))
    return lockdown


REMOTE_ENDPOINT = {'host': '192.0.2.9', 'port': 50182}


class RemoteTemperatureTests(unittest.IsolatedAsyncioTestCase):
    def open_fixture(self, *, service=True, udid='fixture'):
        provider = SimpleNamespace(
            udid=udid, is_in_process_tunnel=True,
            peer_info={'Properties': {'UniqueDeviceID': udid},
                       'Services': {sidecar.RSD_DIAGNOSTICS_SERVICE: {'Port': 1234}} if service else {}},
            close=AsyncMock())
        owner = SimpleNamespace(aopen=AsyncMock(return_value=provider), aclose=AsyncMock())
        sdk = SimpleNamespace(budget=SimpleNamespace(guard=lambda coro: coro),
                              remote_pairing_owner=Mock(return_value=owner))
        setup = self.enterContext(patch('perfcollectios.remote_pairing.RemotePairingPreparationSDK', return_value=sdk))
        usb = self.enterContext(patch('pymobiledevice3.lockdown.create_using_usbmux', new=AsyncMock()))
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / sidecar.DIRECTORY
        return provider, sdk, owner, setup, usb, output

    async def test_reuses_verified_rsd_for_battery_points_and_seals_before_return(self):
        provider, sdk, owner, setup, usb, output = self.open_fixture()
        stop = asyncio.Event()

        class Diagnostics(FakeDiagnostics):
            async def get_battery(self):
                result = await super().get_battery()
                if self.get_calls == 2:
                    stop.set()
                return result

        diagnostic = Diagnostics([{'Temperature': 4009}, {'Temperature': 4010}])
        factory = Mock(return_value=diagnostic)

        async def close_after_diagnostics():
            self.assertEqual(diagnostic.exit_calls, 1)
            # Simulate a normal WLAN tunnel teardown past the USB/Diagnostics cutoff.
            await asyncio.sleep(sidecar.CLOSE_TIMEOUT_S + .15)

        owner.aclose.side_effect = close_after_diagnostics
        with patch.object(sidecar, 'INTERVAL_S', .05):
            code = await sidecar.capture(output, 'fixture', stop, transport_kind='remote_pairing',
                                         endpoint=REMOTE_ENDPOINT, factory=factory)
        self.assertEqual(code, 0)
        setup.assert_called_once_with(identity_only=False)
        sdk.remote_pairing_owner.assert_called_once_with('fixture', REMOTE_ENDPOINT)
        owner.aopen.assert_awaited_once()
        owner.aclose.assert_awaited_once()
        factory.assert_called_once_with(provider)
        provider.close.assert_not_called()
        usb.assert_not_called()
        report, end = sidecar.verify_seal(output)
        self.assertEqual((report['status'], report['route'], report['service'], report['rsd_cleanup']),
                         ('stopped', 'windows_remote_pairing_rsd', sidecar.RSD_DIAGNOSTICS_SERVICE, 'local_call_returned'))
        cursor, observations = sidecar.read_committed_points(output)
        self.assertEqual(cursor, end)
        self.assertEqual(len(observations), 2)
        self.assertAlmostEqual(observations[0]['metrics']['temperature.battery_c']['value'], 40.09)

    async def test_recovery_rebuilds_only_owned_rsd_after_replacement_channel_times_out(self):
        provider, sdk, owner, _, usb, output = self.open_fixture()
        first = FakeDiagnostics([{'Temperature': 4009}], hang_read=True)
        second = FakeDiagnostics([], enter_error=TimeoutError())
        third = FakeDiagnostics([{'Temperature': 4010}])

        def diagnostics(parent):
            self.assertIs(parent, provider)
            if not first.enter_calls:
                return first
            if not second.enter_calls:
                self.assertEqual((first.exit_calls, owner.aopen.await_count, owner.aclose.await_count), (1, 1, 0))
                return second
            self.assertEqual((second.exit_calls, owner.aopen.await_count, owner.aclose.await_count), (1, 2, 1))
            return third

        with patch.object(sidecar, 'INTERVAL_S', .01), patch.object(sidecar, 'STAGE_TIMEOUT_S', .08), \
                patch.object(sidecar, 'MAX_POINTS', 2), patch.object(temperature_source, 'RECOVERY_BACKOFF_S', (.01, .02, .04)):
            code = await sidecar.capture(output, 'fixture', asyncio.Event(), transport_kind='remote_pairing',
                                         endpoint=REMOTE_ENDPOINT, factory=diagnostics)
            report, end = sidecar.verify_seal(output)
        self.assertEqual((code, report['status'], end.next_seq), (0, 'complete', 2))
        self.assertEqual(report['sampling']['recovery'], {
            'transient_failures': 2, 'channel_reopens': 1, 'provider_reopens': 1, 'recovered_reads': 1})
        sdk.remote_pairing_owner.assert_called_once_with('fixture', REMOTE_ENDPOINT)
        self.assertEqual((owner.aopen.await_count, owner.aclose.await_count), (2, 2))
        self.assertEqual((first.get_calls, second.get_calls, third.get_calls), (2, 0, 1))
        usb.assert_not_called()

    async def test_timed_out_rsd_close_seals_failed_with_committed_point(self):
        _, _, owner, _, usb, output = self.open_fixture()
        stop = asyncio.Event()

        class Diagnostics(FakeDiagnostics):
            async def get_battery(self):
                result = await super().get_battery()
                stop.set()
                return result

        diagnostic = Diagnostics([{'Temperature': 4009}])

        async def blocked_close():
            await asyncio.Future()

        owner.aclose.side_effect = blocked_close
        with patch.object(sidecar, 'RSD_CLOSE_TIMEOUT_S', .05):
            status = await sidecar.capture(output, 'fixture', stop, transport_kind='remote_pairing',
                                           endpoint=REMOTE_ENDPOINT, factory=lambda _: diagnostic)
        report, end = sidecar.verify_seal(output)
        self.assertEqual((status, report['status'], report['code'], report['rsd_cleanup'], end.next_seq),
                         (1, 'failed', 'cleanup_failed', 'TimeoutError', 1))
        owner.aclose.assert_awaited_once()
        self.assertEqual(diagnostic.exit_calls, 1)
        usb.assert_not_called()

    async def test_missing_rsd_service_only_seals_unavailable_sidecar(self):
        _, _, owner, _, usb, output = self.open_fixture(service=False)
        factory = Mock()
        status = await sidecar.capture(output, 'fixture', asyncio.Event(), transport_kind='remote_pairing',
                                       endpoint=REMOTE_ENDPOINT, factory=factory)
        report, end = sidecar.verify_seal(output)
        self.assertEqual((status, report['status'], report['code'], end.next_seq),
                         (1, 'failed', 'service_unavailable', 0))
        owner.aclose.assert_awaited_once()
        factory.assert_not_called()
        usb.assert_not_called()

    async def test_wrong_rsd_identity_fails_before_diagnostics(self):
        _, _, owner, _, usb, output = self.open_fixture(udid='other')
        factory = Mock()
        status = await sidecar.capture(output, 'fixture', asyncio.Event(), transport_kind='remote_pairing',
                                       endpoint=REMOTE_ENDPOINT, factory=factory)
        report, end = sidecar.verify_seal(output)
        self.assertEqual((status, report['code'], end.next_seq), (1, 'device_unavailable', 0))
        owner.aclose.assert_awaited_once()
        factory.assert_not_called()
        usb.assert_not_called()

    async def test_stop_during_rsd_open_cancels_connection_and_seals(self):
        _, _, owner, _, usb, output = self.open_fixture()
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        stop = asyncio.Event()

        async def opening():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        owner.aopen.side_effect = opening
        factory = Mock()
        task = asyncio.create_task(sidecar.capture(output, 'fixture', stop, transport_kind='remote_pairing',
                                                   endpoint=REMOTE_ENDPOINT, factory=factory))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            stop.set()
            self.assertEqual(await asyncio.wait_for(task, 2), 0)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        report, end = sidecar.verify_seal(output)
        self.assertEqual((report['status'], report['rsd_cleanup'], end.next_seq),
                         ('stopped', 'local_call_returned', 0))
        self.assertTrue(cancelled.is_set())
        owner.aclose.assert_awaited_once()
        factory.assert_not_called()
        usb.assert_not_called()

    async def test_supervisor_requires_and_passes_explicit_endpoint(self):
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / sidecar.DIRECTORY
        stop = asyncio.Event()
        children = []
        started = asyncio.Event()

        async def spawn(*args, **kwargs):
            self.assertEqual(args[-6:], ('--transport', 'remote_pairing', '--host',
                                         REMOTE_ENDPOINT['host'], '--port', str(REMOTE_ENDPOINT['port'])))
            process = await asyncio.create_subprocess_exec(
                args[0], '-B', '-c', 'import sys; sys.stdin.buffer.read()', **kwargs)
            children.append(process)
            started.set()
            return process

        missing_spawn = AsyncMock()
        missing = await sidecar.supervise(output, 'fixture', stop, transport_kind='remote_pairing', spawn=missing_spawn)
        self.assertEqual((missing['status'], missing['code']), ('start_failed', 'protocol_error'))
        missing_spawn.assert_not_called()

        task = asyncio.create_task(sidecar.supervise(output, 'fixture', stop,
            transport_kind='remote_pairing', endpoint=REMOTE_ENDPOINT, spawn=spawn))
        try:
            await asyncio.wait_for(started.wait(), 4)
            stop.set()
            result = await asyncio.wait_for(task, 6)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual((result['status'], result['route'], children[0].returncode),
                         ('finished', 'windows_remote_pairing_rsd', 0))


class TemperatureSidecarTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_two_seconds_and_separate_point_budget(self):
        stop = asyncio.Event()
        lockdown = paired_usb()

        class Device(FakeDiagnostics):
            async def get_battery(self):
                value = await super().get_battery()
                stop.set()
                return value

        async def connect(**_):
            return lockdown

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / sidecar.DIRECTORY
            status = await sidecar.capture(output, 'fixture', stop, connect=connect, interval_s=2,
                factory=lambda _: Device([{'Temperature': 3187}]))
            report, limit = sidecar.verify_seal(output)
            self.assertEqual((status, report['interval_s'], limit.next_seq), (0, 2, 1))
            self.assertGreater(report['point_limit'], 1800)
            self.assertEqual(report['file_limit_bytes'], 4 << 20)
            self.assertEqual(report['points_file_limit_bytes'], 16 << 20)
            for bad in (True, 2.0, 3):
                with self.assertRaises(ValueError):
                    sidecar.validate_interval(bad)

    async def test_two_durable_points_and_clean_stop_without_zero_filling(self):
        stop = asyncio.Event()
        lockdown = paired_usb()

        class Device(FakeDiagnostics):
            async def get_battery(self):
                value = await super().get_battery()
                if self.get_calls == 2:
                    stop.set()
                return value

        diagnostics = Device([{'Temperature': 3187, 'Voltage': 4000}, {'Voltage': 4000}])

        async def connect(**kwargs):
            self.assertEqual(kwargs, {'serial': 'fixture', 'connection_type': 'USB', 'autopair': False,
                                      'pair_timeout': 0})
            return lockdown

        with tempfile.TemporaryDirectory() as tmp, patch.object(sidecar, 'INTERVAL_S', .06), \
                patch.object(sidecar, 'STAGE_TIMEOUT_S', .035):
            output = Path(tmp) / sidecar.DIRECTORY
            self.assertEqual(await sidecar.capture(output, 'fixture', stop, connect=connect,
                                                   factory=lambda parent: diagnostics), 0)
            observations = [json.loads(line) for line in (output / sidecar.POINTS_FILE).read_bytes().splitlines()]
            native = (output / sidecar.NATIVE_FILE).read_bytes()
            report = json.loads((output / sidecar.REPORT_FILE).read_bytes())
            self.assertEqual([row['point_seq'] for row in observations], [0, 1])
            metric = observations[0]['metrics']['temperature.battery_c']
            self.assertAlmostEqual(metric['value'], 31.87)
            self.assertEqual((metric['scope'], metric['native_unit']), ('device', 'centi_celsius'))
            self.assertEqual(observations[1]['metrics'], {})
            self.assertEqual(observations[1]['availability'], 'unsupported')
            self.assertEqual(report['status'], 'stopped')
            self.assertEqual(report['availability_counts'], {'supported': 1, 'unsupported': 1})
            cursor, first = sidecar.read_committed_points(output, max_points=1)
            cursor, second = sidecar.read_committed_points(output, cursor)
            self.assertEqual(first + second, observations)
            self.assertEqual(vars(cursor), report['committed_prefix'])
            self.assertEqual(sidecar.verify_seal(output), (report, cursor))
            with (output / sidecar.COMMITS_FILE).open('ab') as commits:
                commits.write(b'{"point_seq":2')
            self.assertEqual(sidecar.read_committed_points(output, cursor), (cursor, []))
            with self.assertRaisesRegex(ValueError, 'file seals'):
                sidecar.verify_seal(output)
            self.assertNotIn(b'Voltage', native)
            for point in observations:
                ref = point['raw_evidence_ref']
                self.assertEqual(hashlib.sha256(native[ref['offset']:ref['offset']+ref['length']]).hexdigest(),
                                 ref['sha256'])
                self.assertGreater(point['host_observed_unix_ns'], 0)
            self.assertEqual((diagnostics.exit_calls, lockdown.close_calls), (1, 1))
            with self.assertRaises(FileExistsError):
                await sidecar.capture(output, 'fixture', stop, connect=connect)

    async def test_stop_during_read_cancels_read_then_closes_both_owners(self):
        stop = asyncio.Event()
        entered_read = asyncio.Event()
        cancelled_read = asyncio.Event()
        lockdown = paired_usb()

        class Device(FakeDiagnostics):
            async def get_battery(self):
                entered_read.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled_read.set()

            async def __aexit__(self, *args):
                self.assert_read_cancelled = cancelled_read.is_set()
                await asyncio.sleep(.02)
                await super().__aexit__(*args)

        diagnostics = Device([])

        async def connect(**_):
            return lockdown

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / sidecar.DIRECTORY
            task = asyncio.create_task(sidecar.capture(output, 'fixture', stop, connect=connect,
                                                      factory=lambda _parent: diagnostics))
            await asyncio.wait_for(entered_read.wait(), 1)
            self.assertIsNone(sidecar.verify_seal(output))
            self.assertEqual(sidecar.read_committed_points(output), (sidecar.Cursor(), []))
            stop.set()
            self.assertEqual(await asyncio.wait_for(task, 1), 0)
            report, limit = sidecar.verify_seal(output)
            self.assertEqual((report['status'], limit), ('stopped', sidecar.Cursor()))
            self.assertTrue(diagnostics.assert_read_cancelled)
            self.assertEqual((diagnostics.exit_calls, lockdown.close_calls), (1, 1))

    async def test_timeout_reopens_only_diagnostics_and_preserves_committed_sequence(self):
        lockdown = paired_usb()
        connect = AsyncMock(return_value=lockdown)
        first = FakeDiagnostics([{'Temperature': 3199}], hang_read=True)
        replacement = FakeDiagnostics([{'Temperature': 3223}])
        factory = Mock(side_effect=[first, replacement])
        with tempfile.TemporaryDirectory() as tmp, patch.object(sidecar, 'INTERVAL_S', .01), \
                patch.object(sidecar, 'STAGE_TIMEOUT_S', .06), patch.object(sidecar, 'MAX_POINTS', 2), \
                patch.object(temperature_source, 'RECOVERY_BACKOFF_S', (.01, .02, .04)):
            output = Path(tmp) / sidecar.DIRECTORY
            result = await sidecar.capture(output, 'fixture', asyncio.Event(), connect=connect, factory=factory)
            report, end = sidecar.verify_seal(output)
            _, points = sidecar.read_committed_points(output)
            evidence = [json.loads(line) for line in (output / sidecar.NATIVE_FILE).read_bytes().splitlines()]
            self.assertEqual((result, report['status'], end.next_seq), (0, 'complete', 2))
            self.assertEqual([p['point_seq'] for p in points], [0, 1])
            self.assertEqual([e['response_seq'] for e in evidence], [0, 1])
            for point, expected in zip(points, (31.99, 32.23), strict=True):
                self.assertAlmostEqual(point['metrics']['temperature.battery_c']['value'], expected)
            self.assertEqual(report['sampling']['recovery'], {
                'transient_failures': 1, 'channel_reopens': 1, 'provider_reopens': 0, 'recovered_reads': 1})
        connect.assert_awaited_once()
        self.assertEqual((first.get_calls, replacement.get_calls), (2, 1))
        self.assertEqual((first.exit_calls, replacement.exit_calls, lockdown.close_calls), (1, 1, 1))

    async def test_permanent_rpc_error_does_not_retry(self):
        lockdown = paired_usb()
        connect = AsyncMock(return_value=lockdown)
        diagnostics = FakeDiagnostics([], read_error=PermissionError('denied'))
        factory = Mock(return_value=diagnostics)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / sidecar.DIRECTORY
            result = await sidecar.capture(output, 'fixture', asyncio.Event(), connect=connect, factory=factory)
            report, end = sidecar.verify_seal(output)
        self.assertEqual((result, report['error_type'], end.next_seq), (1, 'PermissionError', 0))
        self.assertNotIn('recovery', report['sampling'])
        connect.assert_awaited_once()
        factory.assert_called_once()
        self.assertEqual((diagnostics.get_calls, diagnostics.exit_calls, lockdown.close_calls), (1, 1, 1))

    async def test_stop_during_recovery_backoff_does_not_reopen(self):
        lockdown = paired_usb()
        connect = AsyncMock(return_value=lockdown)
        closed = asyncio.Event()
        stop = asyncio.Event()

        class Diagnostics(FakeDiagnostics):
            async def __aexit__(self, *args):
                await super().__aexit__(*args)
                closed.set()

        diagnostics = Diagnostics([], read_error=TimeoutError())
        factory = Mock(return_value=diagnostics)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / sidecar.DIRECTORY
            task = asyncio.create_task(sidecar.capture(output, 'fixture', stop, connect=connect, factory=factory))
            try:
                await asyncio.wait_for(closed.wait(), 2)
                stop.set()
                self.assertEqual(await asyncio.wait_for(task, 1), 0)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            report, end = sidecar.verify_seal(output)
        self.assertEqual((report['status'], end.next_seq, lockdown.close_calls), ('stopped', 0, 1))
        factory.assert_called_once()
        connect.assert_awaited_once()

    async def test_opt_in_child_stops_when_parent_closes_pipe(self):
        stop = asyncio.Event()
        started = asyncio.Event()

        async def spawn(*args, **kwargs):
            self.assertIn('perfcollectios.temperature_sidecar', args)
            self.assertIn('fixture', args)
            process = await asyncio.create_subprocess_exec(args[0], '-B', '-c',
                'import sys; sys.stdin.buffer.read()', **kwargs)
            started.set()
            return process

        task = asyncio.create_task(sidecar.supervise(Path('unused'), 'fixture', stop, spawn=spawn))
        await asyncio.wait_for(started.wait(), 4)
        stop.set()
        result = await asyncio.wait_for(task, 6)
        self.assertEqual((result['status'], result['exit_code']), ('finished', 0))

    async def test_cancelling_supervisor_reaps_child_that_ignores_stop_pipe(self):
        stop = asyncio.Event()
        started = asyncio.Event()
        children = []

        async def spawn(*args, **kwargs):
            process = await asyncio.create_subprocess_exec(args[0], '-B', '-c', 'import time; time.sleep(60)', **kwargs)
            children.append(process)
            started.set()
            return process

        task = asyncio.create_task(sidecar.supervise(Path('unused'), 'fixture', stop, spawn=spawn))
        await asyncio.wait_for(started.wait(), 4)
        stop.set()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        self.assertIsNotNone(children[0].returncode)

    async def test_parent_seals_committed_prefix_only_after_forced_exit(self):
        stop = asyncio.Event()
        child_script = r"""
import os,sys,time
from importlib.metadata import version
from pathlib import Path
from perfcollectios import temperature_sidecar as s
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.diagnostics import DiagnosticsService
assert version('pymobiledevice3') == '11.32.0'
out = Path(sys.argv[1])
out.mkdir()
with (out/s.NATIVE_FILE).open('xb') as raw, (out/s.POINTS_FILE).open('xb') as pts, (out/s.COMMITS_FILE).open('xb') as commits:
    ref = s._persist(raw, {'Temperature': 3479})['reference']
    point = {'format':'perfcollectios-temperature-observation-v1', 'point_seq':0,
             'host_observed_perf_ns':1, 'host_observed_unix_ns':10, 'raw_evidence_ref':ref,
             'availability':'supported', 'metrics':{'temperature.battery_c':{'scope':'device','unit':'c','value':34.79}}}
    ref = s._persist(pts, point)['reference']
    s._persist(commits, {'point_seq':0,'point_ref':ref})
    s._persist(raw, {'uncommitted': True})
    commits.write(b'{"point_seq":1')
    commits.flush()
    (out/(s.REPORT_FILE+'.tmp')).write_bytes(b'{"partial_report":')
    (out/'ready.tmp').write_text(str(os.getpid()))
    (out/'ready.tmp').replace(out/'ready')
    time.sleep(60)
"""
        children = []

        async def spawn(*args, **kwargs):
            bootstrap = sidecar._WINDOWS_SITE_BOOTSTRAP if os.name == 'nt' else ''
            child = await asyncio.create_subprocess_exec(args[0], '-B', '-c', bootstrap + child_script, str(output), **kwargs)
            children.append(child)
            return child

        with tempfile.TemporaryDirectory() as tmp, patch.object(sidecar, 'STOP_GRACE_S', .05):
            output = Path(tmp) / sidecar.DIRECTORY
            task = asyncio.create_task(sidecar.supervise(output, 'fixture', stop, spawn=spawn))
            try:
                async with asyncio.timeout(10):
                    while not (output / 'ready').exists():
                        await asyncio.sleep(.01)
                self.assertIsNone(sidecar.verify_seal(output))
                self.assertIsNone(children[0].returncode)
                self.assertEqual(int((output / 'ready').read_text()), children[0].pid)
                stop.set()
                result = await asyncio.wait_for(task, 10)
                self.assertEqual(result['terminal_seal'], 'failed_seal_recovered')
                self.assertIsNotNone(children[0].returncode)
                self.assertFalse((output / (sidecar.REPORT_FILE + '.tmp')).exists())
                report, limit = sidecar.verify_seal(output)
                self.assertEqual((report['status'], report['code'], report['remote_cleanup']),
                                 ('failed', 'reaped_after_stop_timeout', 'unknown'))
                cursor, rows = sidecar.read_committed_points(output, through=limit)
                self.assertEqual(cursor, limit)
                self.assertEqual([row['metrics']['temperature.battery_c']['value'] for row in rows], [34.79])
                for name in (sidecar.COMMITS_FILE, sidecar.NATIVE_FILE):
                    self.assertGreater(report['files'][name]['file_bytes'], report['files'][name]['committed_bytes'])
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                for child in children:
                    if child.returncode is None:
                        try:
                            child.kill()
                        except ProcessLookupError:
                            pass
                        await asyncio.wait_for(child.wait(), 10)

    def test_two_second_committed_points_replay_and_seal_past_native_file_limit(self):
        def append(stream, filename, data):
            ref = {'file': filename, 'offset': stream.tell(), 'length': len(data),
                   'sha256': hashlib.sha256(data).hexdigest()}
            stream.write(data)
            return ref

        point_size = 8192
        boundary_seq = sidecar.FILE_LIMIT // point_size
        point_count = boundary_seq + 1
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (root / sidecar.POINTS_FILE).open('wb') as points, \
                    (root / sidecar.NATIVE_FILE).open('wb') as native, \
                    (root / sidecar.COMMITS_FILE).open('wb') as commits:
                for seq in range(point_count):
                    raw_ref = append(native, sidecar.NATIVE_FILE, b'{}\n')
                    point = {'format': 'perfcollectios-temperature-observation-v1', 'point_seq': seq,
                             'host_observed_perf_ns': seq + 1, 'host_observed_unix_ns': seq + 1,
                             'raw_evidence_ref': raw_ref, 'availability': 'unsupported',
                             'metrics': {}, 'reason': ''}
                    point['reason'] = 'x' * (point_size - len(sidecar._json_line(point)))
                    point_ref = append(points, sidecar.POINTS_FILE, sidecar._json_line(point))
                    commits.write(sidecar._json_line({'point_seq': seq, 'point_ref': point_ref}))
                limit = sidecar.Cursor(commits.tell(), points.tell(), native.tell(), point_count, point_count)

            self.assertEqual(limit.point_offset, sidecar.FILE_LIMIT + point_size)
            self.assertLess(limit.native_offset, sidecar.FILE_LIMIT)
            cursor = sidecar.Cursor()
            while cursor.next_seq < boundary_seq:
                cursor, batch = sidecar.read_committed_points(root, cursor)
                self.assertTrue(batch)
            self.assertEqual(cursor.point_offset, sidecar.FILE_LIMIT)
            resumed, batch = sidecar.read_committed_points(root, cursor, max_points=1)
            self.assertEqual(resumed, limit)
            self.assertEqual([point['point_seq'] for point in batch], [boundary_seq])

            sidecar._publish_report(root, {
                'format': 'perfcollectios-temperature-sidecar-v1', 'status': 'stopped', 'interval_s': 2,
                'file_limit_bytes': sidecar.FILE_LIMIT, 'points_file_limit_bytes': sidecar.POINTS_LIMIT,
                'point_limit': sidecar.FAST_MAX_POINTS, 'availability_counts': {'unsupported': point_count},
            }, limit)
            self.assertEqual(sidecar.verify_seal(root)[1], limit)

            with (root / sidecar.POINTS_FILE).open('r+b') as points:
                points.seek(cursor.point_offset)
                points.write(b'[')
            with self.assertRaisesRegex(ValueError, 'missing or has changed'):
                sidecar.read_committed_points(root, cursor)

    def test_reference_rejects_records_crossing_their_file_budget(self):
        for filename, limit in ((sidecar.POINTS_FILE, sidecar.POINTS_LIMIT),
                                (sidecar.NATIVE_FILE, sidecar.FILE_LIMIT)):
            with self.subTest(filename=filename):
                ref = {'file': filename, 'offset': limit - 1, 'length': 2}
                with self.assertRaisesRegex(ValueError, 'Invalid temperature record reference'):
                    sidecar._read_reference(None, ref, filename, limit - 1, file_limit=limit)

    def test_reader_rejects_invalid_sequence_clocks_and_nonfinite_values_even_with_valid_hashes(self):
        def write_point(root, fields):
            with (root / sidecar.NATIVE_FILE).open('ab') as raw:
                raw_ref = sidecar._persist(raw, {'fixture': True})['reference']
            payload = (json.dumps({'format': 'perfcollectios-temperature-observation-v1',
                       'raw_evidence_ref': raw_ref, 'host_observed_unix_ns': 10, 'availability': 'unsupported',
                       'metrics': {}, **fields}) + '\n').encode()
            with (root / sidecar.POINTS_FILE).open('ab') as observed:
                ref = {'file': sidecar.POINTS_FILE, 'offset': observed.tell(), 'length': len(payload),
                       'sha256': hashlib.sha256(payload).hexdigest()}
                observed.write(payload)
            with (root / sidecar.COMMITS_FILE).open('ab') as commits:
                sidecar._persist(commits, {'point_seq': 1, 'point_ref': ref} if fields['point_seq'] == 1
                                 else {'point_seq': 0, 'point_ref': ref})

        cases = (({'point_seq': False, 'host_observed_perf_ns': 1}, 'sequence'),
                 ({'point_seq': 1, 'host_observed_perf_ns': 1}, 'clock'),
                 ({'point_seq': 0, 'host_observed_perf_ns': 1, 'availability': 'supported',
                   'metrics': {'temperature.battery_c': {'scope': 'device', 'unit': 'c', 'value': float('nan')}}},
                  'Nonfinite'))
        for fields, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cursor = sidecar.Cursor()
                if message == 'clock':
                    write_point(root, {'point_seq': 0, 'host_observed_perf_ns': 1})
                    cursor, _ = sidecar.read_committed_points(root)
                write_point(root, fields)
                with self.assertRaisesRegex(ValueError, message):
                    sidecar.read_committed_points(root, cursor)


if __name__ == '__main__':
    unittest.main()
