"""No-device checks for the explicit existing RemotePairing worker route."""
import asyncio
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from perfcollectios.activity_frame_probe import validate_capture
from perfcollectios.dvt_api import open_continuous_dvt
from perfcollectios.dtx_budget import BudgetState
from perfcollectios.pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport
from perfcollectios.pmd_worker import dispatch
from perfcollectios import remote_pairing as rp
from perfcollectios.rsd_route import DVT_SERVICE
from perfcollectios.transport import TransportError

SERIAL = "FIXTURE-UDID"
ENDPOINT = {"host": "paired-device.example", "port": 49153}
CATALOG = {"com.fixture.test": {"CFBundleIdentifier": "com.fixture.test"}}


def sdk_for(*, actual=SERIAL, properties_id=SERIAL, install=True, dvt=True):
    properties = {"UniqueDeviceID": properties_id, "ProductType": "iPhone17,2",
                  "OSVersion": "26.0", "BuildVersion": "fixture"}
    services = {}
    if install:
        services[rp.INSTALLATION_PROXY] = {"Port": 2345}
    if dvt:
        services[DVT_SERVICE] = {"Port": 3456}
    rsd = SimpleNamespace(udid=actual, peer_info={"Properties": properties, "Services": services},
                          is_in_process_tunnel=True)
    owner = SimpleNamespace(aopen=AsyncMock(return_value=rsd), aclose=AsyncMock())
    dvt_provider = SimpleNamespace(connect=AsyncMock(), close=AsyncMock())
    proxy = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), lookup=AsyncMock(return_value=CATALOG))
    sdk = SimpleNamespace(execution="synthetic", source_version="fixture", budget=BudgetState(),
                          remote_pairing_owner=Mock(return_value=owner), proxy=Mock(return_value=proxy),
                          dvt=Mock(return_value=dvt_provider), connect=AsyncMock(), rsd_owner=Mock())
    return sdk, rsd, owner


class RemoteRouteTests(unittest.IsolatedAsyncioTestCase):
    def request(self, operation, **changes):
        return {"operation": operation, "connection_type": rp.CONNECTION_TYPE,
                "device_id": SERIAL, "remote_pairing_endpoint": ENDPOINT, **changes}

    async def open(self, sdk, **changes):
        stages, resources = [], []

        async def call(coro, stage):
            self.assertEqual(stages[-1], stage)
            return await coro

        options = {"serial": SERIAL, "connection_type": rp.CONNECTION_TYPE,
                   "remote_pairing_endpoint": ENDPOINT, **changes}
        try:
            return await open_continuous_dvt(sdk, call=call, resources=resources,
                                              set_stage=stages.append, **options)
        finally:
            self.closed = []
            for name, close in reversed(resources):
                self.closed.append(name)
                await close()

    async def test_continuous_open_authenticates_explicit_endpoint_then_uses_owned_rsd(self):
        sdk, rsd, owner = sdk_for()
        provider, usb_lockdown, route = await self.open(sdk)
        self.assertEqual(route["route"], "windows_remote_pairing_rsd")
        self.assertTrue(route["identity_verified"])
        self.assertIsNone(usb_lockdown)
        self.assertEqual(self.closed, ["dvt", "rsd"])
        owner.aopen.assert_awaited_once()
        owner.aclose.assert_awaited_once()
        sdk.remote_pairing_owner.assert_called_once_with(SERIAL, ENDPOINT)
        sdk.dvt.assert_called_once_with(rsd)
        provider.connect.assert_awaited_once()
        sdk.connect.assert_not_awaited()
        sdk.rsd_owner.assert_not_called()

    async def test_wrong_peer_and_missing_dvt_are_rejected_before_open(self):
        for changes, code in (({"actual": "other"}, "device_unavailable"),
                              ({"properties_id": "other"}, "device_unavailable"),
                              ({"dvt": False}, "service_unavailable")):
            with self.subTest(changes=changes):
                sdk, _, owner = sdk_for(**changes)
                with self.assertRaises(TransportError) as rejected:
                    await self.open(sdk)
                self.assertEqual(rejected.exception.code, code)
                self.assertEqual(self.closed, ["rsd"])
                owner.aclose.assert_awaited_once()
                sdk.dvt.assert_not_called()
                sdk.connect.assert_not_awaited()

    async def test_endpoint_failure_does_not_fall_back(self):
        sdk, _, owner = sdk_for()
        owner.aopen.side_effect = TimeoutError("stale endpoint")
        with self.assertRaises(TimeoutError):
            await self.open(sdk)
        self.assertEqual(self.closed, ["rsd"])
        sdk.remote_pairing_owner.assert_called_once_with(SERIAL, ENDPOINT)
        sdk.connect.assert_not_awaited()
        sdk.dvt.assert_not_called()

    async def test_catalog_uses_advertised_installation_proxy_without_dvt(self):
        sdk, rsd, owner = sdk_for(dvt=False)
        result = (await dispatch(self.request("prepare_workspace"), sdk))["data"]
        self.assertEqual(result["device"]["device_id_source"], "RSD.Properties.UniqueDeviceID")
        self.assertEqual(result["device"]["transport"], rp.TRANSPORT_KIND)
        self.assertEqual(result["app_catalog"]["lookup_result"], CATALOG)
        self.assertEqual(result["app_catalog"]["source"], "RSD." + rp.INSTALLATION_PROXY + ".Lookup")
        sdk.proxy.assert_called_once_with(rsd)
        sdk.proxy.return_value.lookup.assert_awaited_once()
        self.assertEqual(sdk.proxy.return_value.lookup.call_args.kwargs["options"]["ApplicationType"], "User")
        sdk.proxy.return_value.close.assert_awaited_once()
        sdk.dvt.assert_not_called()
        owner.aclose.assert_awaited_once()
        sdk.connect.assert_not_awaited()

    async def test_fresh_rsd_identity_on_each_preparation_and_catalog_failure_is_explicit(self):
        sdk, rsd, owner = sdk_for(install=False)
        result = (await dispatch(self.request("prepare_workspace"), sdk))["data"]
        self.assertNotIn("app_catalog", result)
        self.assertEqual(result["apps_error"]["code"], "service_unavailable")
        sdk.proxy.assert_not_called()
        rsd.peer_info["Properties"]["UniqueDeviceID"] = "different-reconnected-peer"
        with self.assertRaises(TransportError) as rejected:
            await dispatch(self.request("prepare_workspace"), sdk)
        self.assertEqual(rejected.exception.code, "device_unavailable")
        self.assertEqual(sdk.remote_pairing_owner.call_count, 2)
        self.assertEqual(owner.aclose.await_count, 2)
        sdk.proxy.assert_not_called()
        sdk.dvt.assert_not_called()

    async def test_mixed_routes_or_invalid_endpoint_never_dial(self):
        sdk, _, _ = sdk_for()
        for options in ({"serial": "../bad"}, {"remote_pairing_endpoint": None},
                        {"remote_pairing_endpoint": {"host": "https://wrong", "port": 22}},
                        {"remote_pairing_endpoint": {"host": "device", "port": True}},
                        {"connection_type": "USB"}):
            with self.subTest(options=options), self.assertRaises(TransportError):
                await self.open(sdk, **options)
        with self.assertRaises(TransportError):
            await dispatch(self.request("prepare_workspace", connection_type="USB"), sdk)
        sdk.connect.assert_not_awaited()
        sdk.remote_pairing_owner.assert_not_called()

    def test_owned_only_capture_transport(self):
        config = {"execute": True, "allow_all_process": True, "review": "synthetic-route-test",
                  "app_id": "example.fixture", "pid": 42, "output": "unused",
                  "transport": {"kind": rp.TRANSPORT_KIND, "serial": SERIAL}}
        validate_capture(config, owned=True)
        with self.assertRaises(ValueError):
            validate_capture(config)


class RunnerTests(unittest.TestCase):
    def test_bounded_runner_forwards_endpoint_only_for_explicit_remote_pairing(self):
        options = {"remote_pairing_endpoint": ENDPOINT}
        with self.assertRaises(ValueError):
            BoundedWorkerRunner(connection_type="USB", request_options=options)
        echo = ("import json, sys; print(json.dumps({'ok': True, 'provenance': 'synthetic', "
                "'source_version': 'fixture', 'data': json.load(sys.stdin)}))")
        runner = BoundedWorkerRunner(command=[sys.executable, "-c", echo], execution="synthetic",
                                     connection_type=rp.CONNECTION_TYPE, request_options=options)
        result = runner.run("prepare_workspace", SERIAL, None, threading.Event(), 5)
        self.assertEqual(result["data"]["connection_type"], rp.CONNECTION_TYPE)
        self.assertEqual(result["data"]["device_id"], SERIAL)
        self.assertEqual(result["data"]["remote_pairing_endpoint"], ENDPOINT)


class TransportFacadeTests(unittest.TestCase):
    def make(self, **options):
        sdk, rsd, owner = sdk_for(**options)
        runner = Mock(connection_type=rp.CONNECTION_TYPE, execution="synthetic")
        stop = threading.Event()

        def run(operation, device_id, app_id, stop_event, timeout_s):
            self.assertIs(stop_event, stop)
            return asyncio.run(dispatch({"operation": operation, "connection_type": runner.connection_type,
                "device_id": device_id, "app_id": app_id, "remote_pairing_endpoint": ENDPOINT}, sdk))

        runner.run.side_effect = run
        transport = PymobiledeviceTransport(runner, connection_type=rp.CONNECTION_TYPE)
        return transport, runner, stop, sdk, rsd, owner

    def test_public_facade_prepares_caches_refreshes_and_revalidates_real_worker_envelopes(self):
        transport, runner, stop, sdk, _, owner = self.make()
        prepared = transport.prepare_workspace(SERIAL, stop, 40)
        self.assertTrue(prepared["ok"], prepared)
        self.assertIs(prepared["paired"], True)
        self.assertEqual(prepared["device"]["transport"], rp.TRANSPORT_KIND)
        cached = transport.apps(SERIAL, stop, 40)
        self.assertTrue(cached["cache"]["hit"])
        fresh = transport.apps(SERIAL, stop, 39, force=True)
        self.assertTrue(fresh["ok"], fresh)
        self.assertFalse(fresh["cache"]["hit"])
        self.assertEqual(fresh["apps"], cached["apps"])
        self.assertEqual([row["app_id"] for row in fresh["apps"]], list(CATALOG))
        verified = transport.revalidate_connection(SERIAL, stop, 27)
        self.assertEqual(verified, {"ok": True, "device": prepared["device"], "paired": True})
        self.assertEqual([call.args for call in runner.run.call_args_list], [
            ("prepare_workspace", SERIAL, None, stop, 40),
            ("apps", SERIAL, None, stop, 39),
            ("prepare_device", SERIAL, None, stop, 27),
        ])
        self.assertEqual(sdk.proxy.call_count, 2)
        self.assertEqual(owner.aopen.await_count, 3)
        sdk.connect.assert_not_awaited()
        self.assertTrue(all(call.args == (SERIAL, ENDPOINT) for call in sdk.remote_pairing_owner.call_args_list))

    def test_apps_reports_remote_catalog_error_instead_of_stale_or_empty_success(self):
        transport, _, stop, _, rsd, _ = self.make()
        self.assertTrue(transport.prepare_workspace(SERIAL, stop, 40)["ok"])
        rsd.peer_info["Services"].pop(rp.INSTALLATION_PROXY)
        failure = transport.apps(SERIAL, stop, 40, force=True)
        self.assertFalse(failure["ok"])
        self.assertEqual(failure["code"], "service_unavailable")
        self.assertEqual(failure["apps"], [])
        self.assertFalse(transport.apps(SERIAL, stop, 40)["ok"])

    def test_revalidation_rejects_unconfirmed_pairing_wrong_udid_or_wrong_transport(self):
        transport, runner, stop, _, _, _ = self.make()
        dispatch_worker = runner.run.side_effect
        for location, field, value, code in (
                ("data", "paired", None, "unauthorized"),
                ("device", "paired", False, "unauthorized"),
                ("device", "transport", "remotepairing", "device_unavailable"),
                ("device", "device_id", "other", "device_unavailable")):
            with self.subTest(location=location, field=field):
                def inconsistent_reply(*args):
                    reply = dispatch_worker(*args)
                    target = reply["data"] if location == "data" else reply["data"]["device"]
                    target[field] = value
                    return reply

                runner.run.side_effect = inconsistent_reply
                result = transport.revalidate_connection(SERIAL, stop, 27)
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], code)


class PreparationHandshakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_identity_skips_remote_lockdown_while_catalog_keeps_full_rsd_setup(self):
        from perfcollectios.rsd_route import rsd_handshake_only_type
        from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
        from pymobiledevice3.services.installation_proxy import InstallationProxyService

        for with_apps in (False, True):
            with self.subTest(with_apps=with_apps):
                Rsd = (RemoteServiceDiscoveryService if with_apps
                       else rsd_handshake_only_type(RemoteServiceDiscoveryService))
                rsd = Rsd(("::1", 1234), open_connection=AsyncMock())
                rsd.service = SimpleNamespace(
                    connect=AsyncMock(), send_device_handshake=AsyncMock(),
                    receive_response=AsyncMock(return_value={
                        "Properties": {"UniqueDeviceID": SERIAL, "ProductType": "iPhone17,2",
                                       "OSVersion": "26.0", "BuildVersion": "fixture"},
                        "Services": {"com.apple.mobile.lockdown.remote.trusted": {"Port": 8888},
                                     rp.INSTALLATION_PROXY: {"Port": 3456}},
                    }), close=AsyncMock(),
                )
                installation = SimpleNamespace(
                    start=AsyncMock(), send_recv_plist=AsyncMock(return_value={"Request": "RSDCheckin"}),
                    recv_plist=AsyncMock(side_effect=[{"Request": "StartService"}, {"LookupResult": CATALOG}]),
                    send_plist=AsyncMock(), close=AsyncMock(),
                )
                trusted = SimpleNamespace(
                    start=AsyncMock(), send_recv_plist=AsyncMock(return_value={"Request": "RSDCheckin"}),
                    recv_plist=AsyncMock(return_value={"Request": "StartService"}),
                )
                lockdown = SimpleNamespace(all_values={"source": "full_remote_lockdown"}, close=AsyncMock())
                rsd.create_service_connection = AsyncMock(side_effect=[trusted, installation])

                async def open_owned():
                    await rsd.connect()
                    return rsd

                owner = SimpleNamespace(aopen=open_owned, aclose=rsd.close)
                sdk = SimpleNamespace(remote_pairing_owner=Mock(return_value=owner), budget=BudgetState(),
                                      proxy=InstallationProxyService)
                with patch("pymobiledevice3.remote.remote_service_discovery.create_using_remote",
                           new=AsyncMock(return_value=lockdown)) as open_lockdown:
                    result = await rp.prepare_remote_pairing(sdk, serial=SERIAL, endpoint=ENDPOINT,
                                                             with_apps=with_apps)
                self.assertEqual(result["device"]["model"], "iPhone17,2")
                self.assertEqual(result["device"]["device_id"], SERIAL)
                self.assertEqual(result["device"]["transport"], "remote_pairing")
                self.assertIs(result["device"]["paired"], True)
                self.assertIs(result["paired"], True)
                rsd.service.connect.assert_awaited_once()
                rsd.service.send_device_handshake.assert_awaited_once_with(rsd.handshake_uuid)
                rsd.service.receive_response.assert_awaited_once()
                rsd.service.close.assert_awaited_once()
                sdk.remote_pairing_owner.assert_called_once_with(SERIAL, ENDPOINT)
                if with_apps:
                    self.assertEqual([call.args for call in rsd.create_service_connection.await_args_list],
                                     [(8888,), (3456,)])
                    open_lockdown.assert_awaited_once_with(trusted, identifier=SERIAL)
                    self.assertIs(rsd.lockdown, lockdown)
                    lockdown.close.assert_awaited_once()
                    self.assertEqual(result["app_catalog"]["lookup_result"], CATALOG)
                    self.assertEqual(installation.send_recv_plist.call_args.args[0]["Request"], "RSDCheckin")
                    self.assertEqual(installation.send_plist.call_args.args[0]["Command"], "Lookup")
                    installation.close.assert_awaited_once()
                else:
                    self.assertIsNone(rsd.lockdown)
                    self.assertEqual(rsd.all_values, {})
                    open_lockdown.assert_not_awaited()
                    rsd.create_service_connection.assert_not_awaited()
                    self.assertNotIn("app_catalog", result)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def make(self, record):
        calls = []

        class Service:
            def __init__(self, serial, host, port):
                self.selection = serial, host, port
                self.hostname = host
                self.remote_identifier = serial
                self.encryption_key = b"k" * 32
                self.auxiliary_metadata = {}

            @property
            def pair_record(self):
                return record

            async def connect(self, *, autopair):
                calls.append(("connect", self.selection, autopair))
                _ = self.pair_record

            async def close(self):
                calls.append("provider_close")

        async def original(*args):
            raise AssertionError("SDK default selection attempted")

        module = SimpleNamespace(_create_no_root_tunnel_provider=original)

        class Tunnel:
            def __init__(self, **selection):
                self.selection = selection
                self.provider = None

            async def aopen(self):
                self.provider, borrowed_lockdown = await module._create_no_root_tunnel_provider(**self.selection)
                if borrowed_lockdown is not None:
                    raise AssertionError("Unexpected lockdown fallback")
                return self.provider

            async def aclose(self):
                if self.provider is not None:
                    await self.provider.close()

        module.UserspaceRsdTunnel = Tunnel
        tunnels = SimpleNamespace(RemotePairingTunnelService=Service)
        owner = rp.OwnedRemotePairingRsd(SERIAL, ENDPOINT["host"], ENDPOINT["port"],
                                        module, rp._existing_service_type(tunnels))
        return owner, module, tunnels, calls, original

    async def test_preparation_factory_restores_original_on_open_and_cancel(self):
        for cancel in (False, True):
            owner, module, _, calls, _ = self.make({"private_key": b"k" * 32})
            previous_factory = module.RemoteServiceDiscoveryService = object()
            owner.rsd_factory = object()
            original_open = module.UserspaceRsdTunnel.aopen
            entered = asyncio.Event()

            async def open_tunnel(tunnel):
                self.assertIs(module.RemoteServiceDiscoveryService, owner.rsd_factory)
                entered.set()
                if cancel:
                    await asyncio.Future()
                return await original_open(tunnel)

            module.UserspaceRsdTunnel.aopen = open_tunnel
            opening = asyncio.create_task(owner.aopen())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                if cancel:
                    opening.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await opening
                    self.assertFalse(calls)
                else:
                    await opening
                self.assertIs(module.RemoteServiceDiscoveryService, previous_factory)
            finally:
                if not opening.done():
                    opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
                await owner.aclose()

    async def test_record_required_before_tcp_and_owned_provider_closed_once(self):
        for record in (None, {"private_key": bytes(32)}, {"private_key": b"k" * 32}):
            owner, module, _, calls, original = self.make(record)
            if record and record["private_key"] != bytes(32):
                await owner.aopen()
                self.assertEqual(calls, [("connect", (SERIAL, ENDPOINT["host"], ENDPOINT["port"]), False)])
                with self.assertRaises(TransportError):
                    other = rp.OwnedRemotePairingRsd(SERIAL, ENDPOINT["host"], ENDPOINT["port"],
                                                   module, owner.service_type)
                    await other.aopen()
                await owner.aclose()
                self.assertEqual(calls[-1], "provider_close")
                self.assertEqual(calls.count("provider_close"), 1)
            else:
                with self.assertRaises(TransportError) as denied:
                    await owner.aopen()
                self.assertEqual(denied.exception.code, "unauthorized")
                self.assertFalse(calls)
            await owner.aclose()
            self.assertIs(module._create_no_root_tunnel_provider, original)

    async def test_tls_dial_uses_selected_host_and_negotiated_port_and_cleans_up_cancel(self):
        owner, _, sdk, _, _ = self.make({"private_key": b"k" * 32})
        provider = await owner.aopen()
        provider.create_tcp_listener = AsyncMock(return_value={"port": 53243})
        writer = Mock(wait_closed=AsyncMock())
        reader = object()
        entered = asyncio.Event()

        async def wait_for_reply():
            entered.set()
            await asyncio.Future()

        tunnel = SimpleNamespace(request_tunnel_establish=AsyncMock(side_effect=wait_for_reply),
                                 stop_tunnel=AsyncMock())
        sdk.OSUTIL = SimpleNamespace(set_keepalive=Mock())
        sdk.RemotePairingTcpTunnel = Mock(return_value=tunnel)
        tls = object()

        async def run():
            async with provider.start_tcp_tunnel():
                self.fail("cancel must occur before tunnel readiness")

        try:
            with patch.object(rp, "_psk_context", return_value=tls), patch.object(
                    rp.asyncio, "open_connection", new=AsyncMock(return_value=(reader, writer))) as dial:
                task = asyncio.create_task(run())
                await asyncio.wait_for(entered.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                dial.assert_awaited_once_with(ENDPOINT["host"], 53243, ssl=tls, server_hostname="")
                tunnel.stop_tunnel.assert_awaited_once()
                writer.close.assert_called_once()
                writer.wait_closed.assert_awaited_once()
        finally:
            await owner.aclose()

    async def test_tls_tunnel_passes_the_sdk_result_to_the_userspace_owner(self):
        owner, _, sdk, _, _ = self.make({"private_key": b"k" * 32})
        provider = await owner.aopen()
        provider.create_tcp_listener = AsyncMock(return_value={"port": 53243})
        writer = Mock(wait_closed=AsyncMock())
        tunnel = SimpleNamespace(tun=SimpleNamespace(name="fixture-tun"),
            request_tunnel_establish=AsyncMock(return_value={
                "clientParameters": {"address": "::2", "mtu": 1280},
                "serverAddress": "::1", "serverRSDPort": 1234,
            }), start_tunnel=AsyncMock(), stop_tunnel=AsyncMock())
        sdk.OSUTIL = SimpleNamespace(set_keepalive=Mock())
        sdk.RemotePairingTcpTunnel = Mock(return_value=tunnel)
        sdk.DEFAULT_INTERFACE_NAME = "fixture"
        sdk.TunnelProtocol = SimpleNamespace(TCP="tcp")
        sdk.TunnelResult = Mock()
        try:
            with patch.object(rp, "_psk_context"), patch.object(
                    rp.asyncio, "open_connection", new=AsyncMock(return_value=(object(), writer))):
                async with provider.start_tcp_tunnel() as result:
                    self.assertIs(result, sdk.TunnelResult.return_value)
                    tunnel.start_tunnel.assert_awaited_once_with("::2", 1280, interface_name="fixture-" + SERIAL)
                    sdk.TunnelResult.assert_called_once_with("fixture-tun", "::1", 1234, "tcp", tunnel, {})
                    tunnel.stop_tunnel.assert_not_awaited()
                tunnel.stop_tunnel.assert_awaited_once()
                writer.close.assert_called_once()
        finally:
            await owner.aclose()

    def test_preflight_classifies_missing_python312_psk(self):
        with patch.object(rp.sys, "version_info", (3, 12, 13)):
            with self.assertRaises(TransportError) as rejected:
                rp._psk_context(SimpleNamespace(SSLPSKContext=None), b"k" * 32)
        self.assertEqual(rejected.exception.code, "tool_unavailable")
        self.assertEqual(rejected.exception.evidence["gate"], "remote_pairing_tls_psk")
