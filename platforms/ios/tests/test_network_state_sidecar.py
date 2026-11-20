import asyncio
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from perfcollectios import network_state_sidecar as sidecar
from test_pcapd_cellular_probe import Connection, framed, packet


class NetworkStateSidecarTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_capture_retains_only_bounded_type_and_transport_hints(self):
        noisy = bytearray(packet(6, payload=b'192.0.2.44' + b'x' * 6380))
        noisy[25:41] = b'anpi9\0'.ljust(16, b'\0')
        noisy[45:62] = b'DTServiceHub\0'.ljust(17, b'\0')
        noise = framed(bytes(noisy))
        conn = Connection(noise * sidecar.CELLULAR_PACKET_LIMIT + framed(packet(255)))

        class Pcap:
            def __init__(self, _):
                self.service = conn

            async def connect(self):
                pass

            async def close(self):
                pass

        reason, details = await sidecar._probe_cellular(object(), Pcap, [])
        self.assertEqual(reason, 'cellular_probe_packet_limit')
        self.assertEqual(details['interface_type_counts'], [(6, 32)])
        self.assertEqual(details['interface_family_counts'], {'anpi': 32})
        self.assertEqual(details['diagnostic_comm_header_hits'], 32)
        self.assertEqual(details['completed_read_bytes'], 32 * sum(map(len, noise)))
        self.assertNotIn('192.0.2.44', str(details))
        self.assertNotIn('DTServiceHub', str(details))
        self.assertNotIn('anpi9', str(details))

    async def test_formal_probe_scans_past_160044_diagnostics_before_cellular(self):
        def diagnostic(interface_type):
            raw = bytearray(packet(interface_type, payload=b'x' * (13 << 10)))
            raw[45:62] = b'DTServiceHub\0'.ljust(17, b'\0')
            return framed(bytes(raw))

        noise = diagnostic(6)
        # Even a diagnostic record with IFT_CELLULAR is not admitted as
        # ordinary traffic in the formal one-shot path.
        conn = Connection(noise * 21 + diagnostic(255) + framed(packet(255)))

        class Pcap:
            def __init__(self, _):
                self.service = conn

            async def connect(self):
                pass

            async def close(self):
                pass

        reason, details = await sidecar._probe_cellular(object(), Pcap, [], prioritize=True)
        self.assertEqual(reason, 'cellular_observed')
        self.assertEqual(details['candidate_frames'], 1)
        self.assertEqual(details['frames_decoded'], 23)
        self.assertEqual(details['diagnostic_frames_skipped'], 22)
        self.assertGreater(details['diagnostic_framed_bytes'], sidecar.CELLULAR_FRAMED_BYTES)
        self.assertLessEqual(details['requested_read_bytes'], sidecar.FORMAL_CELLULAR_SCAN_BYTES)
        self.assertLessEqual(max(conn.read_sizes), sidecar.CELLULAR_FRAME_BYTES)

    async def test_formal_probe_diagnostic_skips_do_not_extend_hard_length_budget(self):
        raw = bytearray(packet(6, payload=b'x' * (13 << 10)))
        raw[45:62] = b'DTServiceHub\0'.ljust(17, b'\0')
        noise = framed(bytes(raw))
        frame_bytes = sum(map(len, noise))
        conn = Connection(noise * 3)

        class Pcap:
            def __init__(self, _):
                self.service = conn

            async def connect(self):
                pass

            async def close(self):
                pass

        with patch.object(sidecar, 'FORMAL_CELLULAR_SCAN_BYTES', 2 * frame_bytes + 4):
            reason, details = await sidecar._probe_cellular(object(), Pcap, [], prioritize=True)
        self.assertEqual(reason, 'cellular_probe_framed_byte_limit')
        self.assertEqual(details['diagnostic_frames_skipped'], 2)
        self.assertEqual(details['candidate_frames'], 0)
        self.assertEqual(details['requested_read_bytes'], 2 * frame_bytes + 4)
        self.assertEqual(conn.read_sizes, [4, len(noise[1]), 4, len(noise[1]), 4])

    async def test_announced_frame_length_separates_frame_and_total_budgets(self):
        for length, total, expected in ((65537, 262144, 'cellular_probe_frame_size_limit'),
                                        (100, 103, 'cellular_probe_framed_byte_limit')):
            with self.subTest(reason=expected):
                conn = Connection([struct.pack('>I', length)])

                class Pcap:
                    def __init__(self, _):
                        self.service = conn

                    async def connect(self):
                        pass

                    async def close(self):
                        pass

                with patch.object(sidecar, 'CELLULAR_FRAMED_BYTES', total):
                    reason, details = await sidecar._probe_cellular(object(), Pcap, [])
                self.assertEqual(reason, expected)
                self.assertEqual(details['rejected_frame_length'], length)
                self.assertEqual(conn.read_sizes, [4])

    async def test_wire_gap_defers_a_busy_start_and_honors_stop(self):
        class AdvanceWindow(asyncio.Event):
            async def wait(self):
                raise TimeoutError

        counts = iter([0, 200000, 400000, 401000])
        stats = await sidecar._wait_for_wire_gap(lambda: next(counts), AdvanceWindow())
        self.assertEqual(stats, {'checks': 3, 'last_dvt_wire_delta_bytes': 1000, 'quiet_window_seen': True})
        stop = asyncio.Event()
        stop.set()
        stats = await sidecar._wait_for_wire_gap(lambda: 0, stop)
        self.assertTrue(stats['stop_requested'])

    async def test_stopping_during_a_live_pcapd_read_closes_the_service(self):
        stop = asyncio.Event()
        closed = asyncio.Event()

        class Pcap:
            def __init__(self, _):
                self.service = self

            async def connect(self):
                pass

            async def recvall(self, _size):
                stop.set()
                await asyncio.Future()

            async def close(self):
                closed.set()

        reason, details = await sidecar._probe_cellular(object(), Pcap, [], stop=stop)
        self.assertEqual(reason, 'cellular_probe_stopped')
        self.assertTrue(closed.is_set())
        self.assertEqual(details['requested_read_bytes'], 4)

    async def test_cellular_uses_negative_wifi_bracket_and_suppresses_cooldown_without_retimestamping(self):
        calls = []
        client = object()
        chunks = framed(packet(255))

        class StopAfterCooldown(asyncio.Event):
            async def wait(self):
                if calls.count('wifi') == 3:
                    self.set()
                    return True
                raise TimeoutError

        stop = StopAfterCooldown()

        class Diagnostics:
            async def connect(self):
                pass

            async def get_wifi(self):
                calls.append('wifi')
                return {'IOLinkStatus': 1}

            async def close(self):
                calls.append('wifi_close')

        class Pcap:
            def __init__(self, parent):
                if parent is not client:
                    raise AssertionError('Expected borrowed paired connection')
                self.service = Connection(chunks)

            async def connect(self):
                calls.append('pcap_open')

            async def close(self):
                calls.append('pcap_close')

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / sidecar.DIRECTORY
            await sidecar.capture(path, client, lambda _: Diagnostics(), stop, cellular_factory=Pcap)
            report, limit = sidecar.verify_seal(path)
            cursor, (point,) = sidecar.read_committed_points(path, through=limit)
            self.assertEqual(cursor, limit)
            self.assertEqual(calls, ['wifi', 'pcap_open', 'pcap_close', 'wifi', 'wifi', 'wifi_close'])
            self.assertEqual((point['state'], point['basis']), ('cellular', sidecar.CELLULAR_BASIS))
            self.assertEqual(report['cellular_probe']['suppressed_cooldown_polls'], 1)
            self.assertEqual(report['cellular_probe']['requested_read_bytes'], sum(map(len, chunks)))
            for secret in (b'192.0.2.10', b'private-payload', b'privateIF', b'privateProc'):
                self.assertNotIn(secret, (path / sidecar.POINTS).read_bytes())

    async def test_cellular_sample_with_no_packets_or_unconfirmed_close_stays_unknown(self):
        for chunks, fail_close, expected in (((), False, 'cellular_probe_no_evidence'),
                                            (framed(packet(255)), True, 'cellular_probe_close_unconfirmed')):
            with self.subTest(reason=expected):
                class Pcap:
                    def __init__(self, _):
                        self.service = Connection(chunks)

                    async def connect(self):
                        pass

                    async def close(self):
                        if fail_close:
                            raise OSError('close failed')

                with patch.object(sidecar, 'CELLULAR_WINDOW_S', .01):
                    reason, _ = await sidecar._probe_cellular(object(), Pcap, [])
                self.assertEqual(reason, expected)
                point = sidecar._point(0, 1, 2, sidecar.wifi_link_state({'IOLinkStatus': 1}, 1), cellular=reason)
                self.assertEqual((point['state'], point['availability']), ('unknown', 'unknown'))

    def test_wifi_reassociation_wins_and_cellular_requires_its_own_source(self):
        point = sidecar._point(0, 1, 2, sidecar.wifi_link_state({'IOLinkStatus': 3}, 1),
                               cellular='cellular_probe_wifi_recheck_inconclusive')
        self.assertEqual((point['state'], point['source']), ('wifi', sidecar.SOURCE))
        with self.assertRaises(ValueError):
            sidecar._check_point({**point, 'state': 'cellular'}, sidecar.Cursor())

    async def test_pcapd_failure_disables_further_attempts_but_keeps_wifi_observations(self):
        class AdvancePoll(asyncio.Event):
            async def wait(self):
                raise TimeoutError

        stop = AdvancePoll()
        attempts = []

        class Diagnostics:
            remaining = [1, 1, 3]

            async def connect(self):
                pass

            async def get_wifi(self):
                flags = self.remaining.pop(0)
                if not self.remaining:
                    stop.set()
                return {'IOLinkStatus': flags}

            async def close(self):
                pass

        def unavailable(_):
            attempts.append('open')
            raise OSError('pcapd unavailable')

        with tempfile.TemporaryDirectory() as temp, patch.object(sidecar, 'CELLULAR_RETRY_S', 0):
            path = Path(temp) / sidecar.DIRECTORY
            await sidecar.capture(path, object(), lambda _: Diagnostics(), stop, cellular_factory=unavailable)
            report, limit = sidecar.verify_seal(path)
            _, points = sidecar.read_committed_points(path, through=limit)
        self.assertEqual(attempts, ['open'])
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual([p['reason'] for p in points], ['cellular_probe_failed', 'cellular_probe_disabled', None])
        self.assertEqual([p['state'] for p in points], ['unknown', 'unknown', 'wifi'])

    async def test_one_service_and_privacy_safe_observations(self):
        stop = asyncio.Event()
        calls = []
        client = object()

        class Service:
            async def connect(self):
                calls.append('connect')

            async def get_wifi(self):
                calls.append('read')
                if calls.count('read') == 1:
                    return {'IO80211RSNDone': True, 'IO80211SSID': 'private-name', 'IO80211Channel': 36,
                            'IO80211InterfaceRole': 'Infrastructure', 'IP': '192.0.2.1'}
                stop.set()
                return {'IOLinkStatus': 1}

            async def close(self):
                calls.append('close')

        def factory(parent):
            self.assertIs(parent, client)
            return Service()

        with tempfile.TemporaryDirectory() as temp, patch.object(sidecar, 'INTERVAL_S', .01):
            path = Path(temp) / sidecar.DIRECTORY
            result = await sidecar.capture(path, client, factory, stop)
            self.assertEqual(calls, ['connect', 'read', 'read', 'close'])
            self.assertEqual(result['point_count'], 2)
            report, limit = sidecar.verify_seal(path)
            cursor, points = sidecar.read_committed_points(path, through=limit)
            self.assertEqual((report['status'], cursor), ('stopped', limit))
            self.assertEqual([p['state'] for p in points], ['wifi', 'unknown'])
            self.assertEqual(points[1]['reason'], 'wifi_link_inactive')
            self.assertEqual(points[1]['observed_host_perf_ns'], points[1]['attempt_finished_perf_ns'])
            original = (path / sidecar.POINTS).read_bytes()
            self.assertNotIn(b'private-name', original)
            self.assertNotIn(b'192.0.2.1', original)
            with (path / sidecar.COMMITS).open('ab') as commits:
                commits.write(b'{"partial":')
            self.assertEqual(sidecar.read_committed_points(path, cursor), (cursor, []))
            with self.assertRaises(ValueError):
                sidecar.verify_seal(path)

    async def test_prepared_confirmation_never_commits_without_target_binding(self):
        queried = asyncio.Event()

        class Service:
            async def connect(self):
                pass

            async def get_wifi(self):
                queried.set()
                return {'IOLinkStatus': 3}

            async def close(self):
                pass

        client = SimpleNamespace(udid='fixture', paired=True,
            service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB')))
        config = {'transport': {'kind': 'usb', 'serial': 'fixture'}}
        loop = asyncio.get_running_loop()
        with tempfile.TemporaryDirectory() as temp:
            for admitted in (False, True):
                queried.clear()
                path = Path(temp) / str(admitted)
                confirmation = sidecar.SessionConfirmation(config, client, lambda _: Service(), output=path)
                try:
                    await asyncio.wait_for(queried.wait(), 1)
                    self.assertEqual(sidecar.read_committed_points(path)[1], [])
                    if admitted:
                        confirmation.allow_publication()
                    else:
                        confirmation.request_stop()
                    result = await confirmation.finish(loop.time() + 3)
                    self.assertEqual(result['point_count'], int(admitted))
                    _, limit = sidecar.verify_seal(path)
                    self.assertEqual(limit.next_seq, int(admitted))
                finally:
                    confirmation.request_stop()
                    await confirmation.finish(loop.time() + 3)

    async def test_formal_confirmation_runs_once_and_prefers_wifi_without_pcap(self):
        calls = []

        class Service:
            async def connect(self):
                calls.append('connect')

            async def get_wifi(self):
                calls.append('read')
                return {'IOLinkStatus': 3}

            async def close(self):
                calls.append('close')

        def unavailable(_):
            self.fail('Positive Wi-Fi evidence must skip pcapd')

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / sidecar.DIRECTORY
            result = await sidecar.capture(path, object(), lambda _: Service(), asyncio.Event(),
                                           cellular_factory=unavailable, once=True)
            self.assertEqual(calls, ['connect', 'read', 'close'])
            self.assertEqual(result['confirmation_policy'], 'once_per_session')
            report, limit = sidecar.verify_seal(path)
            self.assertEqual(report['confirmation_policy'], 'once_per_session')
            _, (point,) = sidecar.read_committed_points(path, through=limit)
            self.assertEqual(point['state'], 'wifi')

    async def test_formal_negative_wifi_waits_asynchronously_and_retains_unknown(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        class Service:
            async def connect(self):
                pass

            async def get_wifi(self):
                calls.append('read')
                return {'IOLinkStatus': 1}

            async def close(self):
                pass

        async def probe(*args, **kwargs):
            started.set()
            await release.wait()
            return 'cellular_probe_no_evidence', {'requested_read_bytes': 0}

        with tempfile.TemporaryDirectory() as temp, patch.object(sidecar, '_probe_cellular', probe):
            path = Path(temp) / sidecar.DIRECTORY
            confirm = asyncio.create_task(sidecar.capture(path, object(), lambda _: Service(), asyncio.Event(), once=True))
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(0)
            self.assertFalse(confirm.done())
            release.set()
            self.assertEqual((await confirm)['point_count'], 1)
            self.assertEqual(calls, ['read'])
            _, (point,) = sidecar.read_committed_points(path)
            self.assertEqual((point['state'], point['reason']), ('unknown', 'cellular_probe_no_evidence'))

    async def test_query_timeout_is_unknown_and_session_is_not_reconnected(self):
        calls = []

        class Service:
            async def connect(self):
                calls.append('connect')

            async def get_wifi(self):
                calls.append('read')
                await asyncio.sleep(1)

            async def close(self):
                calls.append('close')

        with tempfile.TemporaryDirectory() as temp, patch.object(sidecar, 'QUERY_S', .01):
            path = Path(temp) / sidecar.DIRECTORY
            result = await sidecar.capture(path, object(), lambda _: Service(), asyncio.Event())
            _, (point,) = sidecar.read_committed_points(path)
            self.assertEqual(calls, ['connect', 'read', 'close'])
            self.assertEqual(result['status'], 'source_failed')
            self.assertEqual((point['state'], point['availability'], point['observed_host_perf_ns'], point['reason']),
                             ('unknown', 'temporarily_unavailable', None, 'read_timeout'))

    def test_borrowed_client_must_match_explicit_paired_usb(self):
        client = SimpleNamespace(paired=True, udid='fixture',
                                 service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB')))
        self.assertTrue(sidecar.paired_usb(client, 'fixture'))
        self.assertFalse(sidecar.paired_usb(client, 'other'))
        client.service.mux_device.connection_type = 'Network'
        self.assertFalse(sidecar.paired_usb(client, 'fixture'))
