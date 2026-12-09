"""Offline Bonjour and selected USB RemotePairing endpoint discovery."""
import asyncio
import base64
import ipaddress
from pathlib import Path
import plistlib
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pymobiledevice3.bonjour import Address, ServiceInstance, encode_name, parse_mdns_message
from pymobiledevice3.exceptions import ConnectionFailedError, PairingError, RemotePairingCompletedError
from pymobiledevice3.remote.siphash import compute_auth_tag, validate_auth_tag
from perfcollectios import remote_pairing_discovery as discovery
from perfcollectios.pmd_api import classify_error
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.pmd_worker import dispatch, dispatch_with_cancel
from perfcollectios.transport import TransportError

SERIAL = "FIXTURE-UDID"
OTHER = "OTHER-UDID"
TOKEN = "fixture-opaque-service-id"
IRK = bytes(range(16))
INSTANCE = "fixture." + discovery.SERVICE
SRV_HOST = "fixture.local."
ADDRESS = "192.0.2.17"
PORT = 50142


def rc(irk=IRK, **changes):
    return {"private_key": b"x" * 32, "peer_alt_irk": irk,
            "peer_model": "iPhone17,2", "peer_udid": SERIAL, **changes}


def mdns_frame(*, typ=33, owner=INSTANCE, ttl=120, source=b"\xc0\x00\x02\x11", flags=0x8400,
               interface=b"en0", port=PORT, udp_source=5353, ipv6=False, advertise_ipv4=False, direction=0):
    rdata = struct.pack("!HHH", 0, 0, port) + encode_name(SRV_HOST)
    rr = encode_name(owner) + struct.pack("!HHIH", typ, 1, ttl, len(rdata)) + rdata
    extra = b""
    if advertise_ipv4:
        extra = encode_name(SRV_HOST) + struct.pack("!HHIH", 1, 1, ttl, 4) + ipaddress.ip_address(ADDRESS).packed
    dns = struct.pack("!6H", 0, flags, 0, 1, 0, int(bool(extra))) + rr + extra
    udp = struct.pack("!4H", udp_source, 5353, len(dns) + 8, 0) + dns
    if ipv6:
        ip = struct.pack("!IHBB16s16s", 6 << 28, len(udp), 17, 255,
                         ipaddress.ip_address("fe80::17").packed, ipaddress.ip_address("ff02::fb").packed)
        ether_type = b"\x86\xdd"
    else:
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 255, 17, 0,
                         source, b"\xe0\x00\x00\xfb")
        ether_type = b"\x08\x00"
    packet = bytes(12) + ether_type + ip + udp
    header = bytearray(95)
    struct.pack_into(">IBIB", header, 0, len(header), 2, len(packet), 6)
    header[12] = direction
    header[25:25 + len(interface)] = interface
    payload = plistlib.dumps(bytes(header) + packet, fmt=plistlib.FMT_BINARY)
    return struct.pack("!I", len(payload)) + payload


class Wire:
    def __init__(self, *frames):
        self.buffer = bytearray(b"".join(frames))
        self.reads = []

    async def recvall(self, size):
        self.reads.append(size)
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data


class BonjourTests(unittest.IsolatedAsyncioTestCase):
    def answer(self, irk=IRK, **changes):
        tag = base64.b64encode(compute_auth_tag(irk, TOKEN)).decode("ascii")
        options = {"instance": INSTANCE, "host": "fixture.local", "port": PORT,
                   "addresses": [Address("fe80::1", "3"), Address(ADDRESS, "ethernet")],
                   "properties": {"identifier": TOKEN, "authTag": tag}}
        return ServiceInstance(**(options | changes))

    async def test_matches_existing_record_not_broadcast_identifier_and_dedupes(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / f"remote_{SERIAL}.plist").write_bytes(plistlib.dumps(rc()))
            (folder / f"remote_{OTHER}.plist").write_bytes(plistlib.dumps(rc(peer_udid=OTHER, peer_alt_irk=b"y" * 16)))
            (folder / "remote_BAD.plist").write_bytes(plistlib.dumps(rc(private_key=b"", peer_udid="BAD")))
            answers = [self.answer(), self.answer(), self.answer(irk=b"z" * 16),
                       self.answer(properties={"identifier": SERIAL}),
                       self.answer(instance="fixture._remoted._tcp.local."),
                       self.answer(port=0)]
            with patch.object(discovery, "_pairing_folder", return_value=folder), patch(
                    "pymobiledevice3.bonjour.browse_remotepairing", new=AsyncMock(return_value=answers)) as browse, patch.object(
                    discovery, "observe_selected_usb", new=AsyncMock()) as observe:
                envelope = await dispatch({"operation": "discover_remote_pairing",
                    "connection_type": "RemotePairing"}, SimpleNamespace(execution="synthetic", source_version="fixture"))
            browse.assert_awaited_once_with(timeout=discovery.BONJOUR_WINDOW_S)
            observe.assert_not_called()
            self.assertEqual(envelope["data"], {"outcome": "matched", "endpoints": [{
                "udid": SERIAL, "host": ADDRESS, "port": PORT, "srv_host": "fixture.local",
                "model": "iPhone17,2", "source": "bonjour"}]})

    async def test_ambiguous_record_never_produces_endpoint_and_missing_record_does_not_browse(self):
        self.assertEqual(discovery._bonjour_candidates([self.answer()],
            {SERIAL: (IRK, None), OTHER: (IRK, None)}, validate_auth_tag), [])
        with tempfile.TemporaryDirectory() as directory, patch.object(
                discovery, "_pairing_folder", return_value=Path(directory)), patch(
                "pymobiledevice3.bonjour.browse_remotepairing", new=AsyncMock()) as browse:
            self.assertEqual(await discovery.discover_bonjour(),
                             {"outcome": "no_matching_pair_records", "endpoints": []})
            browse.assert_not_called()


class UsbTests(unittest.IsolatedAsyncioTestCase):
    def resources(self, wire, mux_serial=SERIAL):
        pcap = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), service=wire)
        client = SimpleNamespace(udid=SERIAL, paired=True, all_values={"ProductType": "iPhone17,3"},
            service=SimpleNamespace(mux_device=SimpleNamespace(connection_type="USB", serial=mux_serial)),
            close=AsyncMock())
        sdk = SimpleNamespace(connect=AsyncMock(return_value=client), execution="synthetic", source_version="fixture")
        return sdk, client, pcap

    async def test_explicit_usb_uses_selected_lockdown_and_only_verified_srv(self):
        wire = Wire(mdns_frame(owner="unrelated._remoted._tcp.local."),
                    mdns_frame(ttl=0), mdns_frame(flags=0), mdns_frame(interface=b"utun5"),
                    mdns_frame(udp_source=5000), mdns_frame(port=PORT - 1),
                    mdns_frame(port=PORT - 1), mdns_frame())
        sdk, client, pcap = self.resources(wire)
        service_type = object()
        with patch.object(discovery, "_pairing_folder"), patch.object(
                discovery, "_paired_records", return_value={SERIAL: (IRK, None)}), patch.object(
                discovery.pcapd_sample, "preflight", return_value=Mock(return_value=pcap)) as preflight, patch(
                "perfcollectios.rsd_route.load_rsd_bindings", return_value=(None, None, None, None, {})), patch(
                "perfcollectios.remote_pairing._existing_service_type", return_value=service_type), patch.object(
                discovery, "_verify_observed_endpoint", new=AsyncMock(side_effect=[False, True])) as verify:
            envelope = await dispatch({"operation": "observe_remote_pairing_usb",
                "connection_type": "USB", "device_id": SERIAL}, sdk)
        sdk.connect.assert_awaited_once_with(serial=SERIAL, connection_type="USB", autopair=False, pair_timeout=0)
        preflight.return_value.assert_called_once_with(client)
        pcap.connect.assert_awaited_once()
        pcap.close.assert_awaited_once()
        client.close.assert_awaited_once()
        self.assertEqual([call.args[0]["port"] for call in verify.await_args_list], [PORT - 1, PORT])
        self.assertEqual(envelope["data"], {"outcome": "matched", "endpoints": [{
            "udid": SERIAL, "host": ADDRESS, "port": PORT, "srv_host": SRV_HOST,
            "model": "iPhone17,3", "source": "usb_observed_srv"}]})

    async def test_ipv6_link_local_advertisement_can_provide_routed_srv_address(self):
        wire = Wire(mdns_frame(ipv6=True), mdns_frame(ipv6=True, advertise_ipv4=True))
        verify = AsyncMock(return_value=True)
        result = await discovery._observe_connection(wire, SERIAL, None, parse_mdns_message, verify)
        self.assertEqual(result["endpoints"][0]["host"], ADDRESS)
        verify.assert_awaited_once()

    async def test_rejects_malformed_or_oversized_packet_before_payload_read(self):
        wire = Wire(struct.pack("!I", discovery.PCAP_MAX_FRAME + 1))
        with self.assertRaises(TransportError) as cap:
            await discovery._observe_connection(wire, SERIAL, None, parse_mdns_message, AsyncMock())
        self.assertEqual(cap.exception.code, "budget_exceeded")
        self.assertEqual(wire.reads, [4])

    async def test_observation_window_terminates_pending_read(self):
        wire = Wire()
        async def blocked(size):
            await asyncio.Future()
        wire.recvall = blocked
        with patch.object(discovery, "USB_WINDOW_S", 0.02):
            result = await asyncio.wait_for(
                discovery._observe_connection(wire, SERIAL, None, parse_mdns_message, AsyncMock()), 1)
        self.assertEqual(result, {"endpoints": [], "outcome": "not_observed"})

    async def test_pair_verify_requires_expected_peer_and_closes_without_autopair(self):
        row = {"udid": SERIAL, "host": ADDRESS, "port": PORT}
        for identifier, expected in ((SERIAL, True), (OTHER, False)):
            with self.subTest(identifier=identifier):
                service = SimpleNamespace(pair_record=rc(), connect=AsyncMock(), close=AsyncMock(),
                    client_cip=object(), handshake_info={"peerDeviceInfo": {"identifier": identifier}})
                factory = Mock(return_value=service)
                self.assertIs(await discovery._verify_observed_endpoint(row, factory), expected)
                factory.assert_called_once_with(SERIAL, ADDRESS, PORT)
                service.connect.assert_awaited_once_with(autopair=False)
                service.close.assert_awaited_once()

    async def test_invalid_selection_and_ordinary_discovery_cannot_start_usb_observation(self):
        sdk, _, _ = self.resources(Wire())
        sdk.list_devices = AsyncMock(return_value=[])
        with patch.object(discovery.pcapd_sample, "preflight") as factory:
            for request in ({"operation": "observe_remote_pairing_usb"},
                            {"operation": "observe_remote_pairing_usb", "device_id": "../other"},
                            {"operation": "observe_remote_pairing_usb", "device_id": SERIAL,
                             "connection_type": "Network"}):
                with self.subTest(request=request), self.assertRaises(TransportError):
                    await dispatch(request, sdk)
            result = await dispatch({"operation": "discover"}, sdk)
            self.assertEqual(result["data"]["devices"], [])
            sdk.connect.assert_not_called()
            factory.assert_not_called()


    def configure_pairing(self, folder, pcap):
        service = SimpleNamespace(connect=AsyncMock(), close=AsyncMock())
        create = AsyncMock(return_value=service)
        tunnels = SimpleNamespace(RemotePairingLockdownService=SimpleNamespace(create=create))
        factory = Mock(return_value=pcap)
        self.enterContext(patch.object(discovery, "_pairing_folder", return_value=folder))
        self.enterContext(patch.object(discovery.pcapd_sample, "preflight", return_value=factory))
        self.enterContext(patch("perfcollectios.rsd_route.load_rsd_bindings",
                                return_value=(None, tunnels, None, None, {})))
        self.enterContext(patch("perfcollectios.remote_pairing._existing_service_type", return_value=object()))
        return service, create, factory

    @staticmethod
    def prepare_request(**options):
        return {"operation": "prepare_remote_pairing_usb", "device_id": SERIAL,
                "connection_type": "USB", **options}

    async def test_first_pairing_reuses_selected_usb_and_checks_saved_record_before_observation(self):
        sdk, client, pcap = self.resources(Wire(mdns_frame()))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service, create, factory = self.configure_pairing(folder, pcap)
        record = folder / f"remote_{SERIAL}.plist"

        async def accept(*, autopair):
            self.assertTrue(autopair)
            self.assertFalse(record.exists())
            record.write_bytes(plistlib.dumps(rc()))
            raise RemotePairingCompletedError()

        async def start_capture():
            service.close.assert_awaited_once()
        pcap.connect.side_effect = start_capture
        service.connect.side_effect = accept
        verify = self.enterContext(patch.object(discovery, "_verify_observed_endpoint",
                                                new=AsyncMock(return_value=True)))
        result = await dispatch(self.prepare_request(), sdk)
        self.assertEqual(result["data"]["outcome"], "matched")
        self.assertEqual(result["data"]["endpoints"][0]["port"], PORT)
        create.assert_awaited_once_with(client)
        sdk.connect.assert_awaited_once_with(serial=SERIAL, connection_type="USB", autopair=False, pair_timeout=0)
        factory.assert_called_once_with(client)
        verify.assert_awaited_once()
        pcap.close.assert_awaited_once()
        client.close.assert_awaited_once()

    async def test_observe_missing_record_is_read_only_and_prepare_reuses_valid_record(self):
        sdk, client, pcap = self.resources(Wire(mdns_frame()))
        client.all_values["ProductVersion"] = "18.6"
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service, create, factory = self.configure_pairing(folder, pcap)
        observed = await dispatch({"operation": "observe_remote_pairing_usb", "device_id": SERIAL}, sdk)
        self.assertEqual(observed["data"], {"endpoints": [], "outcome": "no_matching_pair_records"})
        sdk.connect.assert_awaited_once_with(serial=SERIAL, connection_type="USB", autopair=False, pair_timeout=0)
        client.close.assert_awaited_once()
        create.assert_not_called()
        factory.assert_not_called()
        record = folder / f"remote_{SERIAL}.plist"
        contents = plistlib.dumps(rc())
        record.write_bytes(contents)
        self.enterContext(patch.object(discovery, "_verify_observed_endpoint", new=AsyncMock(return_value=True)))
        self.assertEqual((await dispatch(self.prepare_request(), sdk))["data"]["outcome"], "matched")
        self.assertEqual(record.read_bytes(), contents)
        create.assert_not_called()
        service.connect.assert_not_called()

    async def test_selected_ipados_15_reports_wireless_unsupported_before_service_or_capture(self):
        sdk, client, pcap = self.resources(Wire())
        client.all_values.update(DeviceClass="iPad", ProductType="iPad11,3", ProductVersion="15.7")
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service, create, factory = self.configure_pairing(folder, pcap)
        record = folder / f"remote_{SERIAL}.plist"
        for paired in (False, True):
            if paired:
                record.write_bytes(plistlib.dumps(rc()))
            for operation in ("observe_remote_pairing_usb", "prepare_remote_pairing_usb"):
                with self.subTest(paired=paired, operation=operation), self.assertRaises(TransportError) as error:
                    await dispatch({"operation": operation, "device_id": SERIAL, "connection_type": "USB"}, sdk)
                self.assertEqual(error.exception.code, "unsupported_version")
                self.assertEqual(str(error.exception), "当前无线配对流程暂不支持 iOS/iPadOS 15.7。")
                self.assertEqual(error.exception.evidence["phase"], "usb_remote_pairing_support")
        self.assertEqual(client.close.await_count, 4)
        create.assert_not_called()
        service.connect.assert_not_called()
        factory.assert_not_called()

    async def test_service_open_failure_on_other_versions_preserves_usb_phase(self):
        sdk, client, pcap = self.resources(Wire())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service, create, factory = self.configure_pairing(folder, pcap)
        create.side_effect = ConnectionFailedError("Connection failed. Result Number: 3")
        for version in ("18.6", "16.7.12", None):
            client.all_values["ProductVersion"] = version
            with self.subTest(version=version), self.assertRaises(TransportError) as error:
                await dispatch(self.prepare_request(), sdk)
            failure = error.exception
            self.assertEqual(failure.code, "service_unavailable")
            self.assertIn("通过 USB 打开", str(failure))
            self.assertNotIn("Wi-Fi", str(failure))
            self.assertEqual(failure.evidence["phase"], "usb_remote_pairing_service_open")
            self.assertEqual(failure.evidence["product_version"], version)
            self.assertEqual(failure.evidence["sdk_error_type"], "ConnectionFailedError")
            self.assertIn("Result Number: 3", failure.evidence["sdk_error_message"])
        self.assertEqual(create.await_count, 3)
        self.assertEqual(client.close.await_count, 3)
        service.connect.assert_not_called()
        factory.assert_not_called()

    async def test_prepare_does_not_replace_existing_unusable_record(self):
        sdk, client, pcap = self.resources(Wire())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _, create, factory = self.configure_pairing(folder, pcap)
        record = folder / f"remote_{SERIAL}.plist"
        record.write_bytes(b"invalid fixture")
        result = await dispatch(self.prepare_request(), sdk)
        self.assertEqual(result["data"]["outcome"], "no_matching_pair_records")
        self.assertEqual(record.read_bytes(), b"invalid fixture")
        create.assert_not_called()
        factory.assert_not_called()
        client.close.assert_awaited_once()

    async def test_prepare_requires_exact_trusted_usb_before_pairing(self):
        sdk, client, pcap = self.resources(Wire(), mux_serial=OTHER)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _, create, factory = self.configure_pairing(folder, pcap)
        with self.assertRaises(TransportError) as mismatch:
            await dispatch(self.prepare_request(), sdk)
        self.assertEqual(mismatch.exception.code, "device_unavailable")
        client.service.mux_device.serial = SERIAL
        client.paired = False
        with self.assertRaises(TransportError) as untrusted:
            await dispatch(self.prepare_request(), sdk)
        self.assertEqual(untrusted.exception.code, "unauthorized")
        self.assertEqual(client.close.await_count, 2)
        create.assert_not_called()
        factory.assert_not_called()

    async def test_pair_refusal_or_completion_without_record_stops_before_capture(self):
        sdk, client, pcap = self.resources(Wire())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service, _, factory = self.configure_pairing(folder, pcap)
        for failure, expected in ((PairingError("refused"), PairingError),
                                  (RemotePairingCompletedError(), TransportError)):
            with self.subTest(failure=failure):
                service.connect.side_effect = failure
                with self.assertRaises(expected) as err:
                    await dispatch(self.prepare_request(), sdk)
                self.assertEqual(classify_error(err.exception), "unauthorized")
        self.assertEqual(service.close.await_count, 2)
        self.assertEqual(client.close.await_count, 2)
        factory.assert_not_called()

    async def test_pair_timeout_and_cooperative_cancel_close_service_and_client(self):
        sdk, client, pcap = self.resources(Wire())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service, _, factory = self.configure_pairing(folder, pcap)
        stop = folder / "stop"
        started = asyncio.Event()

        async def await_consent(**kwargs):
            started.set()
            await asyncio.Future()

        service.connect.side_effect = await_consent
        with patch.object(discovery, "USB_PAIRING_WINDOW_S", .02):
            with self.assertRaises(TransportError) as timeout:
                await dispatch(self.prepare_request(), sdk)
        self.assertEqual(timeout.exception.code, "timeout")
        self.assertEqual(timeout.exception.evidence["phase"], "usb_remote_pairing")
        started.clear()
        task = asyncio.create_task(dispatch_with_cancel(self.prepare_request(cancel_path=str(stop)), sdk))
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.assertEqual(stop.with_suffix(".phase").read_text(), "usb")
            stop.touch()
            with self.assertRaises(TransportError) as cancelled:
                await asyncio.wait_for(task, 1)
            self.assertEqual(cancelled.exception.code, "cancelled")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(service.close.await_count, 2)
        self.assertEqual(client.close.await_count, 2)
        factory.assert_not_called()

    async def test_outbound_ipv4_prioritizes_phone_and_keeps_failed_candidates_separate(self):
        outbound = mdns_frame(interface=b"en", direction=1, flags=0)
        outbound_srv = mdns_frame(interface=b"en", direction=1, ipv6=True)
        for authenticated in (True, False):
            with self.subTest(authenticated=authenticated):
                verify = AsyncMock(return_value=authenticated)
                result = await discovery._observe_connection(Wire(outbound, outbound_srv), SERIAL,
                                                              None, parse_mdns_message, verify)
                candidate = verify.await_args_list[0].args[0]
                self.assertEqual((candidate["host"], candidate["port"]), (ADDRESS, PORT))
                if authenticated:
                    self.assertEqual(result, {"endpoints": [candidate], "outcome": "matched"})
                    verify.assert_awaited_once()
                else:
                    self.assertEqual(result, {"endpoints": [], "outcome": "identity_unconfirmed",
                                              "unverified_candidates": [candidate]})

    async def test_candidate_port_requires_unique_outbound_en_ipv4_and_authentication(self):
        outbound = mdns_frame(direction=1, flags=0)
        inbound = mdns_frame(direction=16, flags=0, source=b"\xc0\x00\x02\x33")
        unrelated_interface = mdns_frame(direction=1, flags=0, source=b"\xc0\x00\x02\x33", interface=b"utun0")
        another_outbound = mdns_frame(direction=1, flags=0, source=b"\xc0\x00\x02\x33")
        candidate = {"host": ADDRESS, "port": PORT, "udid": SERIAL, "srv_host": None,
                     "source": "usb_outbound_ipv4_candidate_port", "model": None}
        other_direction = mdns_frame(direction=2, flags=0, source=b"\xc0\x00\x02\x33")
        for frames, expected in (((inbound, other_direction, unrelated_interface, outbound), [candidate]),
                                 ((outbound, another_outbound), []), ((inbound, other_direction), [])):
            with self.subTest(expected=expected):
                verify = AsyncMock(return_value=False)
                result = await discovery._observe_connection(Wire(*frames), SERIAL, None,
                                                              parse_mdns_message, verify, candidate_port=PORT)
                self.assertEqual(result["endpoints"], [])
                self.assertEqual(result.get("unverified_candidates", []), expected)
                if expected:
                    verify.assert_awaited_once_with(candidate)
                else:
                    verify.assert_not_called()
        other_srv = mdns_frame(direction=16, source=b"\xc0\x00\x02\x33", port=PORT - 1)
        verify = AsyncMock(side_effect=[False, True])
        result = await discovery._observe_connection(Wire(outbound, other_srv), SERIAL, None, parse_mdns_message,
                                                     verify, candidate_port=PORT)
        self.assertEqual(result, {"endpoints": [candidate], "outcome": "matched"})
        self.assertEqual([call.args[0]["port"] for call in verify.await_args_list], [PORT - 1, PORT])

    async def test_prepare_request_rejects_non_usb_and_invalid_candidate_port(self):
        sdk, _, _ = self.resources(Wire())
        for options in ({"connection_type": "Network"}, {"connection_type": "RemotePairing"},
                        {"candidate_port": 0}, {"candidate_port": True}, {"app_id": "test.app"}):
            with self.subTest(options=options), self.assertRaises(TransportError):
                await dispatch(self.prepare_request(**options), sdk)
        sdk.connect.assert_not_called()
        runner = BoundedWorkerRunner(connection_type="USB", request_options={"candidate_port": PORT})
        self.assertEqual(runner.request_options["candidate_port"], PORT)
        with self.assertRaises(ValueError):
            BoundedWorkerRunner(connection_type="Network", request_options={"candidate_port": PORT})
