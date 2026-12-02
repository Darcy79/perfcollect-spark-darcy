"""Exercise the production warmup IPC and ownership with an offline SDK."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from ios_continuous_backend import IOSContinuousBackend, request_for


CHILD = r'''
import asyncio
from functools import partial
import json
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

sys.path.insert(0, str(Path(sys.argv[1]).parent))
import ios_continuous_worker as worker
trace = Path(os.environ['FAKE_IOS_TRACE'])
is_warm = sys.argv[2] == '--warmup'
if is_warm and os.environ.get('FAKE_IOS_EXPIRE'):
    worker._await_lease = partial(worker._await_lease, ttl_s=.3)

def record(event, serial):
    with trace.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps([event, serial, os.getpid()]) + '\n')

class Budget:
    def __init__(self):
        self.failed = asyncio.Event()
        self.wire_bytes = self.fragments = self.progress_wire_bytes = self.progress_fragments = 0

    def enable_stream(self):
        pass

    async def guard(self, coro):
        return await coro

    def snapshot(self):
        return {'wire_bytes': self.wire_bytes}

class SDK:
    def __init__(self):
        self.budget = Budget()

    async def connect(self, *, serial, connection_type, autopair, pair_timeout):
        assert (connection_type, autopair, pair_timeout) == (os.environ.get('TEST_IOS_ROUTE','USB'), False, 0)
        record('open_lockdown', serial)
        async def close():
            record('close_lockdown', serial)
        async def developer_mode():
            return not (is_warm and os.environ.get('FAKE_IOS_OPEN_FAIL'))
        return SimpleNamespace(udid=serial, paired=True, all_values={'Serial':serial},
            service=SimpleNamespace(mux_device=SimpleNamespace(connection_type=connection_type, serial=serial),
                writer=SimpleNamespace(is_closing=lambda: False)),
            get_developer_mode_status=developer_mode, close=close)

    def rsd_owner(self, client, connection_type='USB'):
        assert client.service.mux_device.connection_type == connection_type
        async def open_rsd():
            record('open_rsd', client.udid)
            return client
        async def close_rsd():
            record('close_rsd', client.udid)
        return SimpleNamespace(aopen=open_rsd, aclose=close_rsd)

    def dvt(self, client):
        budget = self.budget
        class Dvt:
            def __init__(self):
                self.dtx = SimpleNamespace(_reader_task=None, _closed=False)
            async def connect(self):
                record('open_dvt', client.udid)
                self.dtx._reader_task = asyncio.create_task(asyncio.Event().wait())
                budget.wire_bytes = budget.progress_wire_bytes = 512
                budget.fragments = budget.progress_fragments = 3
                if is_warm and os.environ.get('FAKE_IOS_DVT_LOST'):
                    asyncio.get_running_loop().call_later(.25, self.dtx._reader_task.cancel)
            async def close(self):
                self.dtx._closed = True
                self.dtx._reader_task.cancel()
                await asyncio.gather(self.dtx._reader_task, return_exceptions=True)
                record('close_dvt', client.udid)
        return Dvt()

async def bounded(coro, *_args, **_kwargs):
    return await coro

async def capture(dvt, cfg, *, sdk, emit, stop_event, on_selected, on_ready, diagnostics_lockdown):
    assert cfg['transport']['kind'] == os.environ.get('TEST_IOS_ROUTE','USB').lower()
    serial = cfg['transport']['serial']
    assert not dvt.dtx._reader_task.done()
    assert sdk.budget.wire_bytes == (0 if is_warm else 512)
    assert cfg['app_id'] == 'com.synthetic.app' and 'pid' not in cfg
    record('resolve_target', serial)
    assert on_selected({'pid': 321})
    record('subscribe_sources', serial)
    output = Path(cfg['output'])
    output.mkdir()
    (output / 'pid.txt').write_text(str(os.getpid()), encoding='ascii')
    assert on_ready({'format': 'ios-continuous-ready-v1', 'run_id': cfg['continuous']['run_id'],
                     'required_sources': ['sysmon']})
    assert emit({'pid': os.getpid()})
    await asyncio.wait_for(stop_event.wait(), 3)
    return {'continuous': {'status': 'stopped', 'stop_reason': 'user_requested'}}

sys.path.insert(0, str(Path(worker.__file__).resolve().parents[1] / 'platforms/ios/src'))
from perfcollectios import dvt_api
dvt_api.PmdDvtSDK = SDK
dvt_api.version_route = lambda *args, **kwargs: {'route':'fixture_rsd'}
dvt_api.validate_rsd = lambda *args, **kwargs: None
package = ModuleType('perfcollectios')
package.activity_frame_probe = SimpleNamespace(verify_sdk_contract=lambda: None)
sys.modules.update({
    'perfcollectios': package,
    'perfcollectios.dvt_api': dvt_api,
    'perfcollectios.frame_trace_source': SimpleNamespace(bounded=bounded),
    'perfcollectios.rsd_route': SimpleNamespace(
        version_route=lambda *_: {'route': 'windows_usb_rsd_coredevice'},
        validate_rsd=lambda provider, serial, values: None),
    'perfcollectios.ios_target_preparation': SimpleNamespace(capture_bundle_frames_owned=capture),
})
sys.argv.pop(0)
worker.main()
'''


class WarmupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.child = self.root / 'fake_child.py'
        self.child.write_text(CHILD, encoding='utf-8')
        self.trace = self.root / 'owner.jsonl'
        self.processes = []
        self.transport = SimpleNamespace(execution='device_capture', connection_type='USB',
            revalidate_connection=Mock(side_effect=AssertionError('unexpected fallback trust lookup')))
        self.backend = IOSContinuousBackend(SimpleNamespace(transport=self.transport))
        popen = subprocess.Popen

        def spawn(argv, **kwargs):
            kwargs['env']['FAKE_IOS_TRACE'] = str(self.trace)
            process = popen([*argv[:2], str(self.child), *argv[2:]], **kwargs)
            self.processes.append(process)
            return process

        patcher = patch('ios_backend.subprocess.Popen', side_effect=spawn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.close)

    def close(self):
        self.backend.close_warmup()
        self.assertTrue(all(p.poll() is not None for p in self.processes))

    def wait_for(self, *expected):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            state = self.backend.warmup_status()
            if state['status'] in expected:
                return state
            time.sleep(.02)
        self.fail(f'Expected {expected}, got {self.backend.warmup_status()}')

    def events(self):
        return [json.loads(line) for line in self.trace.read_text(encoding='utf-8').splitlines()]

    def capture(self, serial='fixture'):
        stop = threading.Event()
        def selected(target):
            self.assertEqual(self.backend.close_warmup()['status'], 'idle')
            self.assertEqual(self.backend.warmup_status()['status'], 'busy')
            return target == {'pid': 321}

        result = self.backend._run_continuous(serial, 'com.synthetic.app', self.root / 'capture', stop,
            continuous_request=request_for('fixture-session', coreprofile=True),
            on_point=lambda _: stop.set() or True, on_selected=selected)
        self.assertIsNone(result['public_owner_error'])
        self.assertEqual(result['result']['continuous']['stop_reason'], 'user_requested')
        return result

    def test_ready_worker_has_no_capture_and_same_pid_is_reused(self):
        self.assertEqual(self.backend.warmup('fixture')['status'], 'warming')
        status = self.wait_for('ready')
        self.assertGreater(status['expires_in_s'], 0)
        self.assertLessEqual(status['expires_in_s'], 120)
        self.assertEqual(self.backend.warmup('fixture')['status'], 'ready')
        self.assertEqual(self.backend.revalidate_connection('fixture'), 'fixture')
        self.transport.revalidate_connection.assert_not_called()
        self.assertEqual([row[0] for row in self.events()], ['open_lockdown', 'open_rsd', 'open_dvt'])
        self.assertFalse((self.root / 'capture').exists())
        result = self.capture()
        pid = self.processes[0].pid
        self.assertEqual(result['warmup']['worker_pid'], pid)
        self.assertEqual(result['warmup']['setup_counters']['wire_bytes'], 512)
        self.assertEqual(result['wire_budget']['wire_bytes'], 0)
        self.assertEqual([row[0] for row in self.events()][3:],
            ['resolve_target', 'subscribe_sources', 'close_dvt', 'close_rsd', 'close_lockdown'])
        self.assertEqual({row[2] for row in self.events()}, {pid})
        self.assertEqual(len(self.processes), 1)

    def test_wireless_catalog_overlaps_one_capture_lease_and_releases_it_on_failure(self):
        endpoint = {'host': '192.0.2.12', 'port': 50100}
        self.transport.connection_type = 'RemotePairing'
        self.transport.runner = SimpleNamespace(request_options={'remote_pairing_endpoint': endpoint})
        lease = Mock(serial='fixture', endpoint=endpoint)
        lease.status.return_value = {'status': 'warming'}
        lease.reusable.return_value = True
        with patch('ios_continuous_backend.IOSWarmupLease', return_value=lease) as spawn:
            def catalog(serial, stop, timeout):
                self.assertEqual(spawn.call_count, 1)
                self.assertEqual(spawn.call_args.kwargs['endpoint'], endpoint)
                return {'ok': True, 'paired': True, 'device': {'device_id': serial, 'transport': 'remote_pairing'}}

            self.transport.prepare_workspace = Mock(side_effect=catalog)
            self.assertEqual(self.backend.prepare('fixture'), 'fixture')
            self.assertEqual(self.backend.warmup('fixture'), {'status': 'warming'})
            self.assertEqual(spawn.call_count, 1)
            self.backend.reset()
            lease.close.assert_called_once_with()
            lease.reset_mock()
            self.transport.prepare_workspace.side_effect = TimeoutError('catalog')
            with self.assertRaisesRegex(TimeoutError, 'catalog'):
                self.backend.prepare('fixture')
            lease.cancel.assert_called_once_with()
            lease.close.assert_called_once_with()
            self.assertEqual(self.backend.warmup_status()['status'], 'idle')

    def test_expired_lease_closes_and_capture_falls_back_to_fresh_owner(self):
        with patch.dict(os.environ, {'FAKE_IOS_EXPIRE': '1'}):
            self.backend.warmup('fixture')
            self.assertEqual(self.wait_for('expired')['reason'], 'expired')
        result = self.capture()
        self.assertFalse(result['warmup']['reused'])
        self.assertEqual(result['warmup']['fallback']['status'], 'expired')
        self.assertEqual(len(self.processes), 2)
        self.assertEqual(self.events()[5][0], 'close_lockdown')
        self.assertEqual(self.events()[6][0], 'open_lockdown')

    def test_reader_loss_invalidates_warm_owner_before_cold_capture(self):
        with patch.dict(os.environ, {'FAKE_IOS_DVT_LOST': '1'}):
            self.backend.warmup('fixture')
            state = self.wait_for('failed')
            self.assertEqual((state['stage'], state['reason']), ('warmup_lease', 'dvt_unhealthy'))
        result = self.capture()
        self.assertFalse(result['warmup']['reused'])
        self.assertEqual(len(self.processes), 2)

    def test_open_failure_reports_stage_and_falls_back(self):
        with patch.dict(os.environ, {'FAKE_IOS_OPEN_FAIL': '1'}):
            self.backend.warmup('fixture')
            self.assertEqual(self.wait_for('failed')['stage'], 'developer_mode')
        result = self.capture()
        self.assertFalse(result['warmup']['reused'])
        self.assertEqual(len(self.processes), 2)
        self.assertEqual([row[0] for row in self.events()[:2]], ['open_lockdown', 'close_lockdown'])

    def test_replacing_usb_device_closes_previous_before_open_and_network_cannot_warm(self):
        self.backend.warmup('first')
        self.wait_for('ready')
        self.backend.warmup('second')
        self.assertEqual(self.wait_for('ready')['serial'], 'second')
        self.assertEqual([(row[0], row[1]) for row in self.events()][5:7],
            [('close_lockdown', 'first'), ('open_lockdown', 'second')])
        self.transport.connection_type = 'Network'
        self.assertEqual(self.backend.warmup('second')['status'], 'unavailable')
        self.assertEqual(self.backend.close_warmup()['status'], 'closed')
        self.assertEqual(self.backend.close_warmup()['status'], 'idle')
        self.assertEqual(len(self.processes), 2)
        with patch.dict(os.environ, {'TEST_IOS_ROUTE':'Network'}):
            self.capture('second')

    def test_claim_without_parent_commit_cannot_subscribe_or_create_capture(self):
        self.backend.warmup('fixture')
        self.wait_for('ready')
        lease = self.backend._warmup
        request_file = self.root / 'pending.json'
        request_file.write_text(json.dumps({'mode': 'capture', 'target_mode': 'bundle_main',
            'ios_source': str(self.backend._ios_source), 'serial': 'fixture', 'app_id': 'com.synthetic.app',
            'output': str(self.root / 'capture'), 'result_file': str(self.root / 'result.json'),
            'continuous_request': request_for('fixture-session', coreprofile=True)}), encoding='utf-8')
        lease._worker.send({'start': str(request_file)})
        self.assertIn('warmup_claimed', lease._worker.messages.get(timeout=4))
        self.assertFalse((self.root / 'capture').exists())
        self.assertEqual(self.backend.close_warmup()['status'], 'closed')
        self.assertFalse((self.root / 'capture').exists())
        self.assertFalse((self.root / 'result.json').exists())
        self.assertEqual([row[0] for row in self.events()][3:], ['close_dvt', 'close_rsd', 'close_lockdown'])

    def test_parent_eof_closes_idle_owned_resources(self):
        self.backend.warmup('fixture')
        self.wait_for('ready')
        self.processes[0].stdin.close()
        self.wait_for('closed')
        self.assertEqual([row[0] for row in self.events()][3:], ['close_dvt', 'close_rsd', 'close_lockdown'])
