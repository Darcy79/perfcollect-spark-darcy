import asyncio
import json
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import probe_pcapd_cellular as probe


def packet(interface_type, *, pid=9, epid=7, version=2, payload=b'192.0.2.10 private-payload', extra=4):
    header = bytearray(probe.HEADER_BYTES + extra)
    struct.pack_into('>IBIB', header, 0, len(header), version, len(payload), interface_type)
    header[25:34] = b'privateIF'
    struct.pack_into('<I', header, 41, pid)
    header[45:56] = b'privateProc'
    struct.pack_into('<I', header, 66, epid)
    struct.pack_into('>II', header, 87, 1_794_000_000, 123_456)
    return bytes(header) + payload


def framed(packet, fmt=plistlib.FMT_BINARY):
    data = plistlib.dumps(packet, fmt=fmt)
    return struct.pack('>I', len(data)), data


class Connection:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.read_sizes = []

    async def recvall(self, size):
        self.read_sizes.append(size)
        chunk = next(self.chunks, None)
        if chunk is None:
            await asyncio.Event().wait()
        return chunk


class PcapdProbeTests(unittest.IsolatedAsyncioTestCase):
    def test_fixed_sdk_layout_agrees_on_header_only(self):
        from pymobiledevice3.services.pcapd import DevicePacket

        raw = packet(255)
        sdk = DevicePacket.parse(raw[:probe.HEADER_BYTES])
        result = probe.packet_fields(raw)
        self.assertEqual(result, (sdk.interface_type, sdk.packet_length, sdk.pid, sdk.epid,
                                  sdk.seconds * 1_000_000 + sdk.microseconds))
        self.assertEqual(result[0], 255)
        for bad in (raw[:94], raw[:-1], packet(255, version=1), raw + b'x'):
            with self.assertRaises(ValueError):
                probe.packet_fields(bad)

    async def test_cellular_is_explicit_and_pid_fields_are_counted_without_payload(self):
        chunks = [*framed(packet(6), plistlib.FMT_XML), *framed(packet(255, epid=9)),
                  *framed(packet(255, pid=9, epid=9)), *framed(packet(255, payload=b''))]
        conn = Connection(chunks)
        with patch.object(probe, 'MAX_PACKETS', 4):
            result = probe.empty_sample(9)
            await probe.collect(conn, result)
        self.assertEqual(result['cellular_traffic'], 'observed')
        self.assertEqual(result['target_cellular_traffic'], 'observed_pid_field_match')
        self.assertEqual(result['completed_read_bytes'], sum(map(len, chunks)))
        self.assertEqual(result['frames_decoded'], 4)
        ethernet, cellular = result['by_interface_type']
        self.assertEqual((ethernet['interface_type'], ethernet['packets']), (6, 1))
        self.assertEqual((cellular['packets'], cellular['target_pid_matches'], cellular['target_epid_matches'],
                          cellular['target_either_matches']), (2, 2, 2, 2))
        self.assertLessEqual(cellular['first_host_perf_ns'], cellular['last_host_perf_ns'])
        for secret in ('192.0.2.10', 'private-payload', 'privateProc', 'privateIF'):
            self.assertNotIn(secret, json.dumps(result))

    async def test_rejects_oversized_announcements_before_reading_body(self):
        for frame_len, cap, reason in ((1025, 4096, 'frame_size_rejected'), (1000, 800, 'framed_byte_budget')):
            with self.subTest(reason=reason), patch.object(probe, 'MAX_FRAME_BYTES', 1024), \
                    patch.object(probe, 'MAX_FRAMED_BYTES', cap):
                conn = Connection([struct.pack('>I', frame_len)])
                result = probe.empty_sample(None)
                await probe.collect(conn, result)
                self.assertEqual(conn.read_sizes, [4])
                self.assertEqual(result['requested_read_bytes'], 4)
                self.assertEqual(result['end_reason'], reason)
                self.assertEqual(result['cellular_traffic'], 'unknown')

    async def test_wifi_and_no_traffic_do_not_infer_cellular(self):
        with patch.object(probe, 'WINDOW_S', .02):
            conn = Connection(framed(packet(6)))
            result = probe.empty_sample(9)
            await probe.collect(conn, result)
        self.assertEqual(result['end_reason'], 'window_elapsed')
        self.assertEqual(result['cellular_traffic'], 'unknown')
        self.assertEqual(probe.wifi_projection({'before': {'value': 'wifi_associated'},
                                                'after': {'value': 'wifi_not_associated'}}), 'unknown')
        self.assertEqual(probe.wifi_projection({'before': {'value': 'wifi_associated'},
                                                'after': {'value': 'wifi_link_active'}}),
                         'associated_at_both_observations')

    async def test_partial_body_has_bounded_requested_bytes(self):
        with patch.object(probe, 'WINDOW_S', .02):
            conn = Connection([struct.pack('>I', 55)])
            result = probe.empty_sample(None)
            await probe.collect(conn, result)
        self.assertEqual(result['end_reason'], 'window_elapsed_mid_frame')
        self.assertEqual((result['completed_read_bytes'], result['requested_read_bytes']), (4, 59))

    async def test_lifecycle_closes_pcap_before_wifi_and_lockdown(self):
        calls = []

        async def close_lockdown():
            calls.append('lockdown_close')

        client = SimpleNamespace(udid='device', paired=True, close=close_lockdown,
                                 service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB')))

        async def connect(**kwargs):
            self.assertFalse(kwargs['autopair'])
            return client

        class Service:
            service_name = 'com.apple.pcapd'

            def __init__(self, owner):
                if owner is not client:
                    raise AssertionError('Did not borrow the paired Lockdown session')
                self.service = Connection(framed(packet(255)))

            async def connect(self):
                calls.append('pcap_open')

            async def close(self):
                calls.append('pcap_close')

        async def wifi(owner, _factory):
            self.assertIs(owner, client)
            calls.append('wifi')
            return dict(value='wifi_associated', source='fake', availability='supported', reason=None, observed_at=1)

        with patch('perfcollectios.dvt_api.PmdDvtSDK', return_value=SimpleNamespace(connect=connect, diagnostics=None)), \
                patch('perfcollectios.device_network.prepare_network', new=wifi), \
                patch.object(probe, 'preflight', return_value=Service), patch.object(probe, 'MAX_PACKETS', 1):
            report = await probe.capture(SimpleNamespace(device_id='device', route='usb', target_pid=None,
                                                         with_wifi_association=True))
        self.assertEqual(calls, ['wifi', 'pcap_open', 'pcap_close', 'wifi', 'lockdown_close'])
        self.assertEqual(report['status'], 'complete')
        self.assertEqual(report['sample']['cellular_traffic'], 'observed')
        self.assertEqual(report['remote_capture_released'], 'unverified')

    def test_actual_child_bootstrap_verifies_sdk_without_device(self):
        cmd, env = probe.worker_command(['--check-sdk'])
        result = subprocess.run(cmd, env=env, capture_output=True, check=True, timeout=20)
        report = json.loads(result.stdout)
        self.assertEqual(report['sdk_version'], '11.32.0')
        self.assertFalse(report['device_commands'])
