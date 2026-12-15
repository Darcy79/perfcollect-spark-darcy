"""Explicit preparation control paths without UAC, listeners or device I/O."""
import asyncio
from contextlib import contextmanager, nullcontext
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from perfcollectios import prepare_usb_device as prep
from perfcollectios.transport import TransportError


SERIAL = "FIXTURE-USB"
IOS17 = ("iPhone15,2", "17.3.1", "fixture-build")
IOS27 = ("iPhone15,2", "27.0", "fixture-build")


def absent_tunneld():
    return TransportError("service_unavailable", "unavailable", evidence={"phase": "tunneld_list"})


def absent_dvt():
    return TransportError("service_unavailable", "no advertisement", evidence={
        "phase": "rsd_service", "required_service": prep.DVT_SERVICE})


class SignalFixture:
    def __init__(self):
        self.raised = set()

    def set(self, key):
        self.raised.add(key)

    def is_set(self, key):
        return key in self.raised

    @contextmanager
    def signals(self, token, *, create):
        assert create and len(token) == 32
        yield self


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_classic_download_uses_exact_sdk_version_and_requires_both_files(self):
        from developer_disk_image.repo import DeveloperDiskImageRepository

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            repo = Mock()
            with patch.object(DeveloperDiskImageRepository, "create", return_value=repo):
                repo.get_developer_disk_image.return_value = SimpleNamespace(image=b"test image", signature=None)
                with self.assertRaises(ValueError):
                    prep._download_legacy_ddi("15.7", folder)
                self.assertEqual(list(folder.iterdir()), [])
                repo.get_developer_disk_image.assert_called_once_with("15.7")
                repo.get_developer_disk_image.return_value.signature = b"test signature"
                prep._download_legacy_ddi("15.7", folder)
                self.assertEqual([path.name for path in sorted(folder.iterdir())], list(prep.LEGACY_IMAGE_FILES))

    async def test_classic_download_timeout_kills_only_its_child(self):
        async def wait():
            if child.returncode is None:
                await asyncio.Event().wait()
            return child.returncode
        child = SimpleNamespace(returncode=None, wait=AsyncMock(side_effect=wait))
        child.kill = Mock(side_effect=lambda: setattr(child, "returncode", -1))
        with (patch.object(prep.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=child)),
              patch.object(prep, "LEGACY_DOWNLOAD_S", .01), tempfile.TemporaryDirectory() as directory):
            with self.assertRaises(TransportError) as error:
                await prep._fetch_legacy_ddi("15.7", Path(directory))
            self.assertEqual(error.exception.code, "timeout")
            child.kill.assert_called_once()
            self.assertEqual(child.wait.await_count, 2)

    async def test_ipad_coredevice_prepares_by_direct_probe_only(self):
        sdk = Mock()
        client = SimpleNamespace(all_values={"DeviceClass": "iPad", "ProductType": "iPad11,3",
                                             "ProductVersion": "26.0", "BuildVersion": "fixture-build"})
        with (patch.object(prep, "PmdDvtSDK", return_value=sdk),
              patch.object(prep, "_selected_usb", new=AsyncMock(return_value=client)),
              patch.object(prep, "_probe", new=AsyncMock()) as probe,
              patch.object(prep, "_fetch_legacy_ddi", new=AsyncMock()) as download):
            receipt = await prep.prepare(SERIAL, 1, 1.0, None)
            self.assertEqual(receipt["preparation"], "existing_dvt")
            self.assertEqual(receipt["support_status"], "experimental_device_unverified")
            probe.assert_awaited_once_with(sdk, SERIAL, ("iPad11,3", "26.0", "fixture-build"))
            download.assert_not_awaited()

    async def test_legacy_prepares_only_missing_dvt_and_rechecks_usb_after_fetch(self):
        from pymobiledevice3.services import mobile_image_mounter

        identity = ("iPad11,3", "15.7.1", "fixture-build")
        for outcome in ("ready", "unrelated_error", "already_mounted", "download_failed", "swapped", "mount_failed", "mounted"):
            with self.subTest(outcome=outcome):
                values = dict(zip(("ProductType", "ProductVersion", "BuildVersion"), identity), DeviceClass="iPad")
                client = SimpleNamespace(udid=SERIAL, paired=True, all_values=values,
                    service=SimpleNamespace(mux_device=SimpleNamespace(serial=SERIAL, connection_type="USB")),
                    close=AsyncMock(), get_developer_mode_status=AsyncMock())
                sdk = SimpleNamespace(connect=AsyncMock(return_value=client))
                mounter = SimpleNamespace(is_image_mounted=AsyncMock(return_value=outcome == "already_mounted"),
                                           mount=AsyncMock(), close=AsyncMock())
                if outcome == "mount_failed":
                    mounter.mount.side_effect = ValueError("bad signature")
                missing = TransportError("service_unavailable", "fixture", evidence={"legacy_service_missing": True})
                errors = {"ready": None, "unrelated_error": absent_dvt()}
                async def fetch(version, folder):
                    self.assertEqual(version, "15.7")
                    self.assertTrue(folder.is_dir())
                    if outcome == "download_failed":
                        raise prep._error("fixture download failed")
                    if outcome == "swapped":
                        client.all_values["BuildVersion"] = "changed"
                    return folder / "image", folder / "signature"
                probe = AsyncMock(side_effect=[errors.get(outcome, missing), None])
                with (patch.object(prep, "_probe", probe), patch.object(prep, "_verify_sdk"),
                      patch.object(prep, "_fetch_legacy_ddi", new=AsyncMock(side_effect=fetch)) as download,
                      patch.object(mobile_image_mounter, "DeveloperDiskImageMounter", return_value=mounter)):
                    if outcome in ("ready", "mounted"):
                        self.assertEqual(await prep._prepare_legacy(sdk, SERIAL, identity),
                                         "existing_dvt" if outcome == "ready" else "prepared_ddi")
                    else:
                        with self.assertRaises(TransportError) as error:
                            await prep._prepare_legacy(sdk, SERIAL, identity)
                        if outcome == "swapped":
                            self.assertEqual(error.exception.code, "device_unavailable")
                    self.assertEqual(probe.await_count, 2 if outcome == "mounted" else 1)
                    self.assertEqual(download.await_count, int(outcome not in ("ready", "unrelated_error", "already_mounted")))
                    self.assertEqual(mounter.mount.await_count, int(outcome in ("mounted", "mount_failed")))
                    if download.await_count:
                        self.assertFalse(download.await_args.args[1].exists())
                    client.get_developer_mode_status.assert_not_awaited()

    async def test_external_verified_usb_reused_and_occupied_port_never_elevates(self):
        with (patch.object(prep, "_probe", new=AsyncMock()) as probe,
              patch.object(prep.win, "exclusive_listener", side_effect=OSError("busy")) as bind,
              patch.object(prep.win, "request_elevation", new=AsyncMock()) as elevate):
            self.assertEqual(await prep._prepare_17(None, SERIAL, IOS17, 42, 123.0, SignalFixture()),
                             "existing_tunneld")
            bind.assert_not_called()
            probe.side_effect = absent_tunneld()
            with self.assertRaisesRegex(TransportError, "端口已被占用"):
                await prep._prepare_17(None, SERIAL, IOS17, 42, 123.0, SignalFixture())
            elevate.assert_not_awaited()

    async def test_dedicated_launch_commits_only_after_the_real_probe(self):
        events = SignalFixture()
        async def consent(args):
            self.assertIn("--daemon-token", args)
            self.assertEqual(args[args.index("--udid") + 1], SERIAL)
            self.assertFalse(events.is_set("commit"))
            events.set("ready")
        with (patch.object(prep, "_probe", new=AsyncMock(side_effect=[absent_tunneld(), None])) as probe,
              patch.object(prep, "_verify_sdk"), patch.object(prep.win, "exclusive_listener"),
              patch.object(prep.win, "process_started", return_value=99.0),
              patch.object(prep.win, "request_elevation", new=AsyncMock(side_effect=consent))):
            self.assertEqual(await prep._prepare_17(None, SERIAL, IOS17, 42, 123.0, events), "owned_tunneld")
        self.assertEqual(probe.await_count, 2)
        self.assertTrue(events.is_set("commit"))
        self.assertFalse(events.is_set("abort"))

    async def test_uac_cancel_or_unverified_peer_never_commits(self):
        for issue in ("uac_cancel", "peer_mismatch"):
            with self.subTest(issue=issue):
                events = SignalFixture()
                async def consent(args):
                    if issue == "uac_cancel":
                        raise TransportError("cancelled", "已取消 Windows 管理员授权")
                    events.set("ready")
                with (patch.object(prep, "_probe", new=AsyncMock(side_effect=[absent_tunneld(),
                                TransportError("device_unavailable", "wrong peer")])),
                      patch.object(prep, "_verify_sdk"), patch.object(prep.win, "exclusive_listener"),
                      patch.object(prep.win, "process_started", return_value=99.0),
                      patch.object(prep.win, "request_elevation", new=AsyncMock(side_effect=consent))):
                    with self.assertRaises(TransportError):
                        await prep._prepare_17(None, SERIAL, IOS17, 42, 123.0, events)
                self.assertTrue(events.is_set("abort"))
                self.assertFalse(events.is_set("commit"))

    async def test_startup_deadline_revokes_unconfirmed_helper(self):
        events = SignalFixture()
        with (patch.object(prep, "START_TUNNEL_S", .02),
              patch.object(prep, "_probe", new=AsyncMock(side_effect=absent_tunneld())), patch.object(prep, "_verify_sdk"),
              patch.object(prep.win, "exclusive_listener"), patch.object(prep.win, "process_started", return_value=99.0),
              patch.object(prep.win, "request_elevation", new=AsyncMock())):
            with self.assertRaises(TransportError) as failure:
                await prep._prepare_17(None, SERIAL, IOS17, 42, 123.0, events)
        self.assertEqual(failure.exception.code, "timeout")
        self.assertTrue(events.is_set("abort"))
        self.assertFalse(events.is_set("commit"))

    async def test_next_selection_waits_for_port_release_without_shutting_down_an_instance(self):
        busy = OSError()
        busy.winerror = 10048
        free = Mock()
        with (patch.object(prep.win, "exclusive_listener", side_effect=[busy, free]) as bind,
              patch.object(prep, "PORT_RELEASE_S", .05)):
            await prep._wait_for_free_port()
        self.assertEqual(bind.call_count, 2)
        free.close.assert_called_once()

    async def test_ios27_only_missing_ddi_path_installs_then_reprobes(self):
        for first, expected in ((None, "existing_dvt"), (absent_dvt(), "prepared_ddi"),
                                (TransportError("device_unavailable", "wrong device"), None)):
            with self.subTest(expected=expected):
                with (patch.object(prep, "_probe", new=AsyncMock(side_effect=[first, None])) as probe,
                      patch.object(prep, "_verify_sdk"),
                      patch.object(prep, "_install_missing_ddi", new=AsyncMock(return_value=True)) as mount):
                    if expected is None:
                        with self.assertRaises(TransportError):
                            await prep._prepare_27(None, SERIAL, IOS27)
                    else:
                        self.assertEqual(await prep._prepare_27(None, SERIAL, IOS27), expected)
                self.assertEqual(probe.await_count, 2 if expected == "prepared_ddi" else 1)
                self.assertEqual(mount.await_count, 1 if expected == "prepared_ddi" else 0)

    async def test_malformed_or_existing_device_image_is_never_proven_absent(self):
        image = "com.apple.MobileAsset.DDI"
        mounter = SimpleNamespace(is_image_mounted=AsyncMock(return_value=False),
                                  copy_devices=AsyncMock(return_value=[]))
        class Context:
            async def __aenter__(self):
                return mounter
            async def __aexit__(self, *args):
                pass
        for cryptex_data, mounted_data, expected in (
            ({"remote-cryptex-array": []}, [], True),
            ({"remote-cryptex-array": [{"remote-cryptex-identifier": image}]}, [], False),
            ({"remote-cryptex-array": []}, [{"DiskImageType": "Personalized"}], False),
            (None, [], None), ({"remote-cryptex-array": []}, [{}], None),
        ):
            with self.subTest(data=(cryptex_data, mounted_data)):
                cryptex = SimpleNamespace(invoke=AsyncMock(return_value=cryptex_data))
                mounter.copy_devices.return_value = mounted_data
                args = (object(), cryptex, lambda **kwargs: Context(), image)
                if expected is None:
                    with self.assertRaises(TransportError):
                        await prep._dev_image_absent(*args)
                else:
                    self.assertIs(await prep._dev_image_absent(*args), expected)

    async def test_owned_server_exits_when_desktop_exits_and_only_serves_listing(self):
        from pymobiledevice3.tunneld import server as sdk
        import uvicorn

        routes = [SimpleNamespace(path="/", methods={"GET"}),
                  SimpleNamespace(path="/shutdown", methods={"GET"}),
                  SimpleNamespace(path="/upstream", methods={"POST"})]
        app = SimpleNamespace(router=SimpleNamespace(routes=routes))
        core = SimpleNamespace(handle_new_potential_usb_cdc_ncm_interface_task=AsyncMock())
        construction = Mock(return_value=SimpleNamespace(_app=app, _tunneld_core=core))
        instance = SimpleNamespace(started=False, should_exit=False)
        async def serve(**kwargs):
            instance.started = True
            while not instance.should_exit:
                await asyncio.sleep(.01)
        instance.serve = AsyncMock(side_effect=serve)
        args = SimpleNamespace(udid=SERIAL, parent_pid=1, parent_created=1.0, launch_pid=2, launch_created=2.0)
        signals = SignalFixture()
        original = sdk.create_core_device_tunnel_service_using_rsd
        with (patch.object(prep, "_verify_sdk"), patch.object(prep.win, "exclusive_listener", return_value=nullcontext(object())),
              patch.object(prep, "_daemon_live", side_effect=[True, True, False]),
              patch.object(prep.win, "process_started", return_value=2.0),
              patch.object(sdk, "TunneldRunner", construction), patch.object(uvicorn, "Server", return_value=instance)):
            await prep._daemon(args, signals)
        self.assertTrue(signals.is_set("ready"))
        self.assertTrue(instance.should_exit)
        self.assertEqual([r.path for r in app.router.routes], ["/"])
        self.assertFalse(construction.call_args.kwargs["wifi_monitor"])
        self.assertIs(sdk.create_core_device_tunnel_service_using_rsd, original)

    async def test_owned_committed_server_only_checks_usb_during_tunnel_inactivity(self):
        from pymobiledevice3.tunneld import server as sdk
        import uvicorn

        active = object()
        for label, tunnels, desktop, usb_results, grace in (
            ("healthy", [active] * 3, [True] * 3 + [False], [], 5),
            ("recovered", [None, None, active, active], [True] * 4 + [False], [False], 5),
            ("detached", None, None, [False, False, False], 5),
            ("unconfirmed", None, None, [False, None, True], 1.2),
        ):
            with self.subTest(label=label):
                await self._check_committed_server(sdk, uvicorn, tunnels, desktop, usb_results, grace)

    async def _check_committed_server(self, sdk, uvicorn, tunnels, desktop, usb_results, grace):
        app = SimpleNamespace(router=SimpleNamespace(routes=[]))
        core = SimpleNamespace(
            handle_new_potential_usb_cdc_ncm_interface_task=AsyncMock(),
            get_tunnel=Mock(return_value=None, side_effect=tunnels),
        )
        runner = SimpleNamespace(_app=app, _tunneld_core=core)
        instance = SimpleNamespace(started=False, should_exit=False)
        async def serve(**kwargs):
            instance.started = True
            while not instance.should_exit:
                await asyncio.sleep(.01)
        instance.serve = AsyncMock(side_effect=serve)
        args = SimpleNamespace(udid=SERIAL, parent_pid=1, parent_created=1.0, launch_pid=2, launch_created=2.0)
        signals = SignalFixture()
        signals.set("commit")
        presence = AsyncMock(side_effect=usb_results)
        with (patch.object(prep, "_verify_sdk"), patch.object(prep.win, "exclusive_listener", return_value=nullcontext(object())),
              patch.object(prep, "_daemon_live", return_value=True, side_effect=desktop),
              patch.object(prep, "_selected_usb_attached", presence), patch.object(prep, "USB_CHECK_INTERVAL_S", 0),
              patch.object(prep, "INACTIVE_TUNNEL_GRACE_S", grace),
              patch.object(sdk, "TunneldRunner", return_value=runner),
              patch.object(uvicorn, "Server", return_value=instance)):
            await asyncio.wait_for(prep._daemon(args, signals), 3)
        self.assertEqual(presence.await_count, len(usb_results))
        core.get_tunnel.assert_called_with(SERIAL)
        if tunnels is not None:
            self.assertEqual(core.get_tunnel.call_count, len(tunnels))
        self.assertTrue(instance.should_exit)


class CliTests(unittest.TestCase):
    def test_failure_always_ends_in_utf8_json_for_bad_arguments(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="utf-8")
        with patch.object(prep.sys, "stdout", stream):
            self.assertNotEqual(prep.main([]), 0)
        self.assertFalse(json.loads(raw.getvalue().decode("utf-8").splitlines()[-1])["ok"])

    @unittest.skipUnless(os.name == "nt", "Windows handles required")
    def test_named_events_are_shared_and_parallel_preparation_excluded(self):
        api = prep.win.Handles()
        token = secrets.token_hex(16)
        with api.signals(token, create=True) as owner, api.signals(token, create=False) as child:
            child.set("ready")
            self.assertTrue(owner.is_set("ready"))
            owner.set("abort")
            self.assertTrue(child.is_set("abort"))
        with api.lock():
            with self.assertRaises(TransportError), api.lock():
                self.fail("Only one prepare process may own the lock")

    def test_parent_accepts_only_the_verified_single_layer_launcher(self):
        desktop = SimpleNamespace(pid=123, create_time=lambda: 1.0)
        launcher = SimpleNamespace(pid=456, create_time=lambda: 2.0, exe=lambda: sys.executable,
                                   is_running=lambda: True, parent=lambda: desktop)
        worker = SimpleNamespace(create_time=lambda: 3.0, parent=lambda: launcher)
        with (patch("psutil.Process", return_value=worker),
              patch.object(prep.win, "process_started", return_value=1.0),
              patch.object(sys, "prefix", "venv"), patch.object(sys, "base_prefix", "base")):
            self.assertEqual(prep.win.desktop_parent_started(123), 1.0)
            self.assertIsNone(prep.win.desktop_parent_started(789))
            desktop.create_time = lambda: 2.5
            self.assertIsNone(prep.win.desktop_parent_started(123))
            desktop.create_time = lambda: 1.0
            launcher.exe = lambda: "other-python.exe"
            self.assertIsNone(prep.win.desktop_parent_started(123))

    @unittest.skipUnless(os.name == "nt" and sys.prefix != sys.base_prefix, "Windows venv required")
    def test_real_venv_interpreter_accepts_the_launching_process(self):
        code = ("import sys; from perfcollectios.prepare_usb_device_win import desktop_parent_started;"
                "assert desktop_parent_started(int(sys.argv[1])) is not None")
        result = subprocess.run([sys.executable, "-B", "-c", code, str(os.getpid())],
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
