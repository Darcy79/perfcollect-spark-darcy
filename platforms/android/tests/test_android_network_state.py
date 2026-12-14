from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from platforms.android import android_capture
from platforms.android.android_network_state import snapshot_network_state
from platforms.android.android_preparation import AndroidPreparation
from perfcollect.capture.capture_session import CaptureSession


def _dump(default, first="WIFI", second="CELLULAR"):
    return f"""Active default network: {default}
Current Networks:
  NetworkAgentInfo{{network{{101}} handle{{111}} ni{{WIFI CONNECTED}} nc{{[ Transports: {first} Capabilities: INTERNET]}}}}
    NetworkRequest [ LISTEN id=1, [ Transports: CELLULAR|WIFI Capabilities: INTERNET ] ]
  NetworkAgentInfo{{network{{102}} handle{{222}} ni{{MOBILE CONNECTED}} nc{{[ Transports: {second} Capabilities: INTERNET]}}}}

Status for known UIDs:
  NetworkAgentInfo{{network{{103}} handle{{333}} nc{{[ Transports: WIFI Capabilities: INTERNET]}}}}
"""


class AndroidNetworkStateTests(unittest.TestCase):
    def test_wireless_adb_and_unclassified_transport_issue_no_queries(self):
        adb = Mock()
        wifi = snapshot_network_state(adb, "wifi")
        self.assertEqual(wifi["state"], "wifi")
        self.assertEqual(wifi["semantics"], "wireless_adb_link")
        self.assertEqual(snapshot_network_state(adb, "unknown"), {"state": "unknown"})
        adb._run.assert_not_called()

    def test_usb_only_uses_the_active_default_network(self):
        for default, expected in ((101, "wifi"), (102, "cellular")):
            with self.subTest(default=default):
                adb = Mock()
                adb._run.return_value = _dump(default)
                state = snapshot_network_state(adb, "usb")
                self.assertEqual(state["state"], expected)
                self.assertEqual(state["semantics"], "active_default_network")
                adb._run.assert_called_once_with(
                    ["shell", "dumpsys", "-t", "1", "connectivity"], timeout=2)

    def test_no_default_ambiguous_or_unrecognized_evidence_is_unknown(self):
        for output in (
                _dump("none"), _dump(103), _dump(101, first="ETHERNET"),
                _dump(101, first="WIFI|VPN"), _dump(101, first="CELLULAR|WIFI"),
                _dump(101, first="WIFI | VPN"), _dump(101, first="WIFI ETHERNET"),
                _dump(101).replace("nc{[ Transports: WIFI ", "nc{[ "),
                _dump(101) + "Active default network: 102\n",
                _dump(101) + "x" * (256 * 1024), "Permission Denial"):
            with self.subTest(output=output[:60]):
                adb = Mock()
                adb._run.return_value = output
                self.assertEqual(snapshot_network_state(adb, "usb")["state"], "unknown")
                self.assertEqual(adb._run.call_count, 1)

    def test_timeout_is_cached_for_the_connection_until_a_new_connection(self):
        adb = Mock(serial="USB")
        adb._run.side_effect = [TimeoutExpired("adb", 2), _dump(101)]
        prep = AndroidPreparation(adb_factory=Mock(return_value=adb),
                                  connection_reader=lambda adb: {"transport": "usb"},
                                  cores_reader=lambda adb: 8, device_reader=lambda adb: {})
        connection = prep.connect("USB")
        self.assertEqual(prep.probe_device(connection).device_info["network_state"]["state"], "unknown")
        self.assertEqual(prep.probe_device(connection).device_info["network_state"]["state"], "unknown")
        self.assertEqual(adb._run.call_count, 1)
        connection.close()
        with_new_connection = prep.connect("USB")
        self.addCleanup(with_new_connection.close)
        self.assertEqual(prep.probe_device(with_new_connection).device_info["network_state"]["state"], "wifi")
        self.assertEqual(adb._run.call_count, 2)

    def test_workspace_preparation_running_status_and_jsonl_share_the_snapshot(self):
        adb = Mock(serial="USB")
        adb._run.return_value = _dump(102)
        resolver = Mock(pid=7, proc_name="example.app")
        resolver.resolve.return_value = 7
        prep = AndroidPreparation(
            adb_factory=Mock(return_value=adb),
            connection_reader=lambda adb: {"transport": "usb", "label": "USB", "network_note": None},
            cores_reader=lambda adb: 8, device_reader=lambda adb: {"model": "Fixture"},
            resolver_factory=Mock(return_value=resolver), collectors_factory=Mock(return_value={}),
            thermal_factory=Mock())
        session = CaptureSession()
        runtime = Mock(scheduler=None, cpu_backend=None, monitor=None)
        runtime.begin_reporting.side_effect = session.request_stop
        ui = Mock(port=18880)
        ui.probe_candidates.return_value = {"direct": True}
        ui.take_start_request.return_value = {"start": True}
        sampling = {"experimental_cpu_cadence": False, "cpu_probe": {"reason": "disabled"}}
        with TemporaryDirectory() as folder:
            args = SimpleNamespace(
                auto=False, config="", cpu_probe=None, duration=1, fps_probe="auto",
                fps_query_mode="oneshot", interval=0.5, no_browser=True, no_csv=True,
                output=folder, package="example.app", port=None, probe_interval=0.25,
                process_pattern="", sampling_config=None, serial="", show_foreground=False,
                web=True)
            with patch.object(android_capture, "AndroidPreparation", return_value=prep), \
                    patch.object(android_capture, "CaptureSession", return_value=session), \
                    patch.object(android_capture, "AndroidRuntime", return_value=runtime), \
                    patch.object(android_capture, "configure_sampling", return_value=(None, sampling, {})), \
                    patch.object(android_capture, "load_config", return_value={}), \
                    patch.object(android_capture, "finalize_capture_outputs", return_value=None), \
                    patch.object(android_capture.signal, "signal"), redirect_stdout(io.StringIO()):
                android_capture.run_android_capture(args, self.fail, object(), "USB",
                                                    ui_factory=Mock(return_value=ui))
            [report] = Path(folder).glob("android/*/*.jsonl")
            with report.open(encoding="utf-8") as stream:
                meta = json.loads(stream.readline())
        [prepared, running] = [call.kwargs for call in ui.set_status.call_args_list
                               if "device_info" in call.kwargs]
        self.assertEqual(running["phase"], "running")
        self.assertEqual(prepared["device_info"]["network_state"], {"state": "cellular",
                         "source": "android_connectivity", "semantics": "active_default_network"})
        self.assertEqual(prepared["device_info"]["network_state"], running["device_info"]["network_state"])
        self.assertEqual(running["device_info"], meta["device"])
        self.assertEqual(adb._run.call_count, 1)
