"""Opt-in real SDK transport, statically reviewed but not device validated.

The default IOSAdapter remains unavailable. A worker runs one request at a time;
pipe readers bound output, with no sampling queue or read-ahead across emit.
"""
from datetime import datetime, timezone
import json
import copy
from collections import OrderedDict
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import tempfile
import base64
import hashlib

from .pmd_api import MAX_IPC_BYTES, SDK_VERSION, _app_map
from .core import VERSION, CONTRACT, ERROR_CODES
from .transport import RawBatch, TransportError
from .projection import app_info
from .capacity import capacity

PREPARED_APPS_TTL_S = 30
TRANSPORT_KINDS = {"USB": "usb", "Network": "network", "RemotePairing": "remote_pairing"}


def pmd_describe():
    return {"adapter_id": "perfcollectios", "adapter_version": VERSION,
            "contract_version": CONTRACT, "platform": "ios",
            "stage": "real_transport_offline_prepared", "registration_state": "experimental_unverified",
            "real_device_support": False, "real_device_validation": "not_run",
            "transport": "pymobiledevice3 USB lockdown / installation_proxy.Lookup",
            "reviewed_sdk_version": SDK_VERSION, "dependency_state": "not probed by pure describe",
            "reviewed_source_commit": "29aadfe30c14e91148fd14f399ccbae1fa937149",
            "supported_ios_versions": "unknown; no device versions validated",
            "error_codes": list(ERROR_CODES), "process_identity": "not observed by installed-app Lookup",
            "mode": "batch", "max_samples_per_batch": 1, "max_event_bytes": 8 * 1024 * 1024,
            "max_worker_output_bytes": MAX_IPC_BYTES, "max_request_bytes": 65536,
            "connection_modes": ["existing_usb"], "application_scope": "visible_user_installed",
            "requires_target_running": False,
            "pairing": "existing pairing only; autopair=False", "developer_services_required": False,
            "developer_performance_metrics": "unavailable; no DVT/tunnel implementation",
            "registration_blockers": ["SDK import and real device path not exercised", "Production performance provider, device cadence and permissions unvalidated",
                                      "DVT/RSD performance provider not yet safely integrated"],
            "usbmux_max_packet_bytes": MAX_IPC_BYTES,
            "stop_mechanism": "cooperative interval/worker poll; terminate/kill own local worker",
            "real_cancel_bound_s": "unknown", "real_remote_cleanup": "unknown",
            "metrics": [{"key": "inventory.visible_user_app_count", "display_name": "Visible user application count",
                         "unit": "count", "scope": "device.visible_user_installation_lookup",
                         "source": "pymobiledevice3.installation_proxy.Lookup", "source_version": "pymobiledevice3/" + SDK_VERSION,
                         "statistic": "cardinality_of_lookup_result", "window": {"value": None, "unit": "s",
                         "reason": "Device observation window not provided by Lookup"},
                         "availability": "unknown", "semantic_status": "derived_unverified",
                         "reason": "Count of returned User entries; inventory only, not target runtime performance"}]}


def _timeout(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 60:
        raise TransportError("protocol_error", "timeout_s must be finite in (0,60]")


class BoundedWorkerRunner:
    execution = "device_capture"

    def __init__(self, *, command=None, execution="device_capture", connection_type="USB", request_options=None, cooperative_cancel=False, cooperative_grace_s=2, evidence_sink=None):
        # command override is for offline worker tests, never a shell string.
        self.command = tuple(command or (sys.executable, "-m", "perfcollectios.pmd_worker"))
        self.execution = execution
        if not isinstance(connection_type, str) or connection_type not in TRANSPORT_KINDS:
            raise ValueError("connection_type must be USB, Network or RemotePairing")
        self.connection_type = connection_type
        self.request_options = dict(request_options or {})
        self.capacity = capacity(self.request_options.get("sysmon_profile","minimal"))
        allowed_options = {"interval_ms", "batch_size", "route_policy", "timeout_policy", "target_policy",
                           "native_cpu_probe", "sysmon_profile"}
        if connection_type == "RemotePairing":
            allowed_options.add("remote_pairing_endpoint")
        elif connection_type == "USB":
            allowed_options.add("candidate_port")
        if set(self.request_options) - allowed_options:
            raise ValueError("Only options for the selected worker route may be configured")
        from .timeouts import TimeoutPolicy
        self.timeout_policy = TimeoutPolicy(**self.request_options.get("timeout_policy", {}))
        self.cooperative_cancel = cooperative_cancel
        self.evidence_sink = evidence_sink
        if type(cooperative_grace_s) not in (int, float) or not 0 < cooperative_grace_s <= 5:
            raise ValueError("Cooperative grace must be in (0,5] seconds")
        self.cooperative_grace_s = cooperative_grace_s

    def run(self, operation, device_id, app_id, stop_event, timeout_s):
        if self.cooperative_cancel:
            with tempfile.TemporaryDirectory(prefix="perfcollectios-cancel-") as directory:
                if Path(directory).resolve().parent != Path(tempfile.gettempdir()).resolve():
                    raise TransportError("protocol_error", "Unexpected cancellation directory")
                return self._run(operation, device_id, app_id, stop_event, timeout_s, str(Path(directory) / "stop"))
        return self._run(operation, device_id, app_id, stop_event, timeout_s, None)

    def _run(self, operation, device_id, app_id, stop_event, timeout_s, cancel_path):
        _timeout(timeout_s)
        if stop_event.is_set():
            raise TransportError("cancelled", "Stop requested before worker start")
        content = json.dumps({"operation": operation, "device_id": device_id, "app_id": app_id,
                              "connection_type": self.connection_type, **self.request_options,
                              **({"cancel_path": cancel_path} if cancel_path else {})},
                             ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(content) > 65536:
            raise TransportError("budget_exceeded", "Worker request exceeds 64KiB")
        env = os.environ.copy()
        source = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = source + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env, creationflags=creationflags)
        except OSError as exc:
            raise TransportError("tool_unavailable", "Cannot start isolated Python SDK worker",
                evidence={"worker_started":False,"operation":operation,"error_type":type(exc).__name__,"details":str(exc)[:1024]}) from exc
        buffers = [bytearray(), bytearray()]
        budget_lock = threading.Lock()
        total = 0
        overflow, pipe_error = threading.Event(), threading.Event()

        def read_pipe(pipe, index):
            nonlocal total
            try:
                while True:
                    chunk = pipe.read(65536)
                    if not chunk:
                        return
                    with budget_lock:
                        if total + len(chunk) > self.capacity.ipc:
                            overflow.set()
                            return
                        buffers[index].extend(chunk)
                        total += len(chunk)
            except (OSError, ValueError):
                pipe_error.set()

        def write_request():
            try:
                process.stdin.write(content)
                process.stdin.close()
            except (OSError, ValueError):
                pipe_error.set()

        threads = [threading.Thread(target=read_pipe, args=(process.stdout, 0), daemon=True),
                   threading.Thread(target=read_pipe, args=(process.stderr, 1), daemon=True),
                   threading.Thread(target=write_request, daemon=True)]
        for thread in threads:
            thread.start()
        started = time.monotonic()
        deadline = started + timeout_s
        last_known_phase = "startup"
        def phase():
            nonlocal last_known_phase
            if cancel_path:
                try:
                    with open(cancel_path + ".phase", "rb") as stream:
                        value = stream.read(33).decode("ascii")
                    if value in ("startup", "usb", "rsd", "dvt", "tap_start", "first_sample", "next_sample"):
                        last_known_phase = value
                except (OSError, UnicodeError): pass
            return last_known_phase

        def request_worker_stop():
            evidence = {"cooperative_requested": bool(cancel_path), "remote_cleanup": "unknown"}
            if cancel_path:
                Path(cancel_path).write_text("stop", encoding="ascii")
                grace_end = time.monotonic() + self.cooperative_grace_s
                while process.poll() is None and time.monotonic() < grace_end:
                    time.sleep(.02)
                evidence["worker_exited_during_grace"] = process.poll() is not None
                if process.poll() is not None:
                    for thread in threads[:2]: thread.join(.2)
                    try:
                        report = json.loads(buffers[0])
                        evidence["worker_cleanup_report"] = report.get("error_evidence")
                        evidence["worker_result_code"] = report.get("code")
                    except (ValueError, TypeError, UnicodeError):
                        evidence["worker_report_reason"] = "No complete structured worker report"
            return evidence
        try:
            while process.poll() is None:
                if stop_event.is_set():
                    evidence = request_worker_stop()
                    if evidence.get("worker_result_code") == "cleanup_failed":
                        raise TransportError("cleanup_failed", "Worker reported cleanup failure after stop", evidence=evidence)
                    raise TransportError("cancelled", "Stop requested; local SDK worker stop requested; remote cleanup unknown", evidence=evidence)
                if overflow.is_set():
                    evidence = request_worker_stop()
                    raise TransportError("budget_exceeded", f"Combined worker stdout/stderr exceeds {self.capacity.ipc} bytes; no sample published", evidence=evidence)
                if pipe_error.is_set():
                    evidence = request_worker_stop()
                    raise TransportError("protocol_error", "Worker pipe failed", evidence=evidence)
                startup_expired = bool(cancel_path) and phase() == "startup" and time.monotonic() - started >= self.timeout_policy.startup
                if time.monotonic() >= deadline or startup_expired:
                    last_phase = phase()
                    evidence = request_worker_stop()
                    evidence.update(phase=last_phase, deadline_scope="startup" if startup_expired else "operation_total",
                                    timeout_s=self.timeout_policy.startup if startup_expired else timeout_s,
                                    budget_basis="configured_not_measured")
                    if evidence.get("worker_result_code") == "cleanup_failed":
                        evidence["primary_code"] = "timeout"
                        raise TransportError("cleanup_failed", "Worker cleanup failed after deadline", evidence=evidence)
                    raise TransportError("timeout", "SDK worker deadline elapsed; remote cleanup unknown", evidence=evidence)
                time.sleep(.02)
            for thread in threads:
                thread.join(.5)
            if any(thread.is_alive() for thread in threads):
                raise TransportError("cleanup_failed", "Worker pipe threads did not finish within local join budget")
            if overflow.is_set():
                raise TransportError("budget_exceeded", f"Combined worker stdout/stderr exceeds {self.capacity.ipc} bytes; no sample published")
            if pipe_error.is_set():
                raise TransportError("protocol_error", "Worker pipe failed")
            if process.returncode:
                raise TransportError("protocol_error", "SDK worker exited abnormally; no valid result")
            if stop_event.is_set():
                raise TransportError("cancelled", "Stop requested before worker result admission")
            try:
                result = json.loads(buffers[0])
            except (ValueError, UnicodeError) as exc:
                raise TransportError("protocol_error", "Worker stdout is not exactly one JSON response") from exc
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise TransportError("protocol_error", "Invalid worker result object")
            if not result["ok"]:
                allowed = {"tool_unavailable", "unsupported_version", "unauthorized", "permission_denied",
                           "device_unavailable", "target_disappeared", "service_unavailable", "timeout",
                           "protocol_error", "budget_exceeded", "cleanup_failed", "internal_error", "source_semantics_unknown", "cancelled"}
                code = result.get("code") if result.get("code") in allowed else "protocol_error"
                reason = result.get("reason", "Worker failed")
                error_type = result.get("error_type")
                if isinstance(error_type, str) and error_type:
                    reason = str(reason) + " [" + error_type + "]"
                evidence = {"worker_operation":operation, "worker_error_type":error_type,
                            **({"worker_phase":phase()} if cancel_path else {}),
                            **(result.get("error_evidence") if isinstance(result.get("error_evidence"), dict) else {})}
                raise TransportError(code, reason, evidence=evidence)
            if result.get("provenance") != self.execution or not isinstance(result.get("data"), dict):
                raise TransportError("protocol_error", "Worker provenance/data does not match selected transport")
            expected = "pymobiledevice3/" + SDK_VERSION
            if self.execution == "device_capture" and result.get("source_version") != expected:
                raise TransportError("unsupported_version", "Worker source version differs from reviewed version")
            if not isinstance(result.get("source_version"), str) or not result["source_version"]:
                raise TransportError("protocol_error", "Worker source version missing")
            return result
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=.3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=.5)
                    except subprocess.TimeoutExpired as exc:
                        raise TransportError("cleanup_failed", "Local SDK worker could not be reaped") from exc
            for thread in threads:
                thread.join(.5)
            # Do not wait indefinitely for a pipe held by an unexpected child of the SDK.
            if not any(thread.is_alive() for thread in threads):
                for pipe in (process.stdin, process.stdout, process.stderr):
                    pipe.close()
            if self.evidence_sink is not None:
                with budget_lock:
                    raw_stdout, raw_stderr = bytes(buffers[0]), bytes(buffers[1])
                try:
                    self.evidence_sink({"kind":"worker_stdio", "operation":operation,
                        "device_id":device_id, "app_id":app_id, "timeout_s":timeout_s,
                        "stdin_base64":base64.b64encode(content).decode("ascii"),
                        "stdin_sha256":hashlib.sha256(content).hexdigest(),
                        "returncode":process.returncode, "pipes_complete":not any(t.is_alive() for t in threads),
                        "overflow":overflow.is_set(), "stdout_base64":base64.b64encode(raw_stdout).decode("ascii"),
                        "stderr_base64":base64.b64encode(raw_stderr).decode("ascii"),
                        "stdout_sha256":hashlib.sha256(raw_stdout).hexdigest(),
                        "stderr_sha256":hashlib.sha256(raw_stderr).hexdigest(),
                        "evidence_kind":"exact worker pipe bytes; SDK decoded replies, not DTX wire capture"})
                except Exception as exc:
                    raise TransportError("internal_error", "Worker evidence persistence failed; result not admitted") from exc


def _failed(exc, execution):
    return {"ok": False, "execution": execution, "code": exc.code, "reason": str(exc),
            "real_device_support": False, "evidence":exc.evidence}


def _device_snapshot(result, device_id, connection_type=None):
    data = result.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("device"), dict):
        raise TransportError("protocol_error", "Snapshot device object missing")
    if data["device"].get("device_id") != device_id:
        raise TransportError("device_unavailable", "Snapshot does not belong to selected device")
    if connection_type is not None and data["device"].get("transport") != TRANSPORT_KINDS[connection_type]:
        raise TransportError("device_unavailable", "Snapshot transport differs from selected connection type")
    if connection_type == "RemotePairing" and not _confirmed_pairing(data):
        raise TransportError("unauthorized", "Selected connection pairing is not confirmed")
    return data


def _confirmed_pairing(data):
    return data.get("paired") is True and data["device"].get("paired") is True


def _user_apps(data, app_id=None):
    options = data.get("lookup_options")
    if not isinstance(options, dict) or options.get("ApplicationType") != "User":
        raise TransportError("protocol_error", "User application Lookup scope missing")
    lookup = _app_map(data.get("lookup_result"))
    if app_id is not None and app_id not in lookup:
        raise TransportError("target_disappeared", "Selected app missing from current User LookupResult")
    return lookup


def _workspace_user_apps(data):
    catalog = data.get("app_catalog")
    if not isinstance(catalog, dict):
        raise TransportError("protocol_error", "Workspace app catalog missing")
    return _user_apps(catalog)


def _snapshot(result, device_id, app_id=None, connection_type=None):
    data = _device_snapshot(result, device_id, connection_type)
    return data, _user_apps(data, app_id)


class PymobiledeviceTransport:
    def __init__(self, runner=None, *, sample_interval_s=2.0, connection_type="USB", apps_cache_ttl_s=2.0):
        if not isinstance(connection_type, str) or connection_type not in TRANSPORT_KINDS:
            raise ValueError("connection_type must be USB, Network or RemotePairing")
        if connection_type == "RemotePairing" and runner is None:
            raise ValueError("RemotePairing requires a runner configured for the selected endpoint")
        self.runner = runner if runner is not None else BoundedWorkerRunner(connection_type=connection_type)
        if getattr(self.runner, "connection_type", "USB") != connection_type:
            raise ValueError("Injected runner connection_type must match transport")
        self.connection_type = connection_type
        self.execution = self.runner.execution
        minimum = 0 if self.execution == "synthetic" else 1
        if type(sample_interval_s) not in (int, float) or not math.isfinite(sample_interval_s) or not minimum <= sample_interval_s <= 60:
            raise ValueError("sample_interval_s must be finite; real route requires 1..60 seconds")
        if self.execution not in ("device_capture", "synthetic"):
            raise ValueError("Runner provenance must be device_capture or synthetic")
        self.sample_interval_s = sample_interval_s
        if type(apps_cache_ttl_s) not in (int, float) or not math.isfinite(apps_cache_ttl_s) or not 0 <= apps_cache_ttl_s <= 30:
            raise ValueError("apps_cache_ttl_s must be in [0,30]")
        self.apps_cache_ttl_s = apps_cache_ttl_s
        self._apps_cache = OrderedDict()
        self._apps_writes = {}
        self._apps_lock = threading.Lock()

    def describe(self):
        result = pmd_describe()
        result["execution"] = self.execution
        result["refresh_period_s"] = "unknown"
        result["minimum_idle_interval_s"] = self.sample_interval_s
        result["connection_modes"] = ["existing_" + TRANSPORT_KINDS[self.connection_type]]
        if self.connection_type == "RemotePairing":
            result["transport"] = "pymobiledevice3 RemotePairing RSD / installation_proxy.Lookup (inventory only)"
            result["wireless_performance"] = "handled by the separate continuous DVT worker"
        else:
            result["transport"] = "pymobiledevice3 " + self.connection_type + " lockdown / installation_proxy.Lookup (inventory only)"
            result["wireless_performance"] = "unavailable; Network here provides inventory only"
        result["apps_cache"] = {"ttl_s": self.apps_cache_ttl_s, "max_devices": 4, "max_encoded_bytes": 2 * MAX_IPC_BYTES,
                                "force_refresh": "transport.apps(..., force=True)", "capture_uses_cache": False}
        if self.execution == "synthetic":
            result["registration_state"] = "synthetic_fake_client_test_only"
            result["metrics"][0].update(source="synthetic_fixture", semantic_status="synthetic_only")
        return result

    def discover(self, stop_event, timeout_s):
        try:
            result = self.runner.run("discover", None, None, stop_event, timeout_s)
            devices = result["data"].get("devices")
            if not isinstance(devices, list) or any(not isinstance(d, dict) or not isinstance(d.get("serial"), str)
                    or not d["serial"] or d.get("device_id") != d["serial"] or d.get("transport") != TRANSPORT_KINDS[self.connection_type]
                    for d in devices):
                raise TransportError("protocol_error", "Missing discovery device list")
            return {"ok": True, "devices": devices, "execution": self.execution, "real_device_support": False}
        except TransportError as exc:
            return {**_failed(exc, self.execution), "devices": []}

    def preflight(self, device_id, app_id, stop_event, timeout_s):
        self.invalidate_apps(device_id)
        try:
            result = self.runner.run("preflight", device_id, app_id, stop_event, timeout_s)
            _snapshot(result, device_id, app_id, self.connection_type)
            return {"ok": True, "execution": self.execution, "device": result["data"]["device"],
                    "application_scope": "visible_user_installed", "real_device_support": False,
                    "developer_services_required": False, "remote_cleanup": "unknown"}
        except TransportError as exc:
            return _failed(exc, self.execution)

    def revalidate_connection(self, device_id, stop_event, timeout_s):
        try:
            operation = "prepare_device" if self.connection_type == "RemotePairing" else "trust_status"
            result = self.runner.run(operation, device_id, None, stop_event, timeout_s)
            data = _device_snapshot(result, device_id, self.connection_type)
            if not _confirmed_pairing(data):
                raise TransportError("unauthorized", "Selected connection pairing is not confirmed")
            return {"ok": True, "device": data["device"], "paired": True}
        except TransportError as exc:
            return _failed(exc, self.execution)

    def invalidate_apps(self, device_id=None):
        with self._apps_lock:
            if device_id is None:
                self._apps_cache.clear()
                self._apps_writes.clear()
            else:
                self._apps_cache.pop(device_id, None)
                self._apps_writes.pop(device_id, None)

    def _begin_apps_locked(self, device_id, *, clear):
        ticket = object()
        self._apps_writes[device_id] = ticket
        if clear:
            self._apps_cache.pop(device_id, None)
        return ticket

    def _project_apps(self, native, ttl):
        apps = [app_info(bundle, info, self.execution) for bundle, info in native.items()]
        reply = {"ok": True, "apps": apps, "resolving": False, "execution": self.execution,
                 "real_device_support": False, "application_scope": "visible_user_installed",
                 "cache": {"hit": False, "age_s": 0, "ttl_s": ttl}}
        size = len(json.dumps(reply, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        if size > 4 * MAX_IPC_BYTES:
            raise TransportError("budget_exceeded", "Projected app list exceeds 4MiB; no entries truncated")
        if not ttl or size > 2 * MAX_IPC_BYTES:
            reply["cache"]["not_stored_reason"] = "cache disabled or reply exceeds aggregate cache byte budget"
        return reply, size

    def _finish_apps(self, device_id, ticket, projected):
        with self._apps_lock:
            if self._apps_writes.get(device_id) is not ticket:
                return
            self._apps_writes.pop(device_id)
            self._apps_cache.pop(device_id, None)
            if projected is None:
                return
            reply, size = projected
            if "not_stored_reason" in reply["cache"]:
                return
            while self._apps_cache and (len(self._apps_cache) >= 4 or
                    sum(e[2] for e in self._apps_cache.values()) + size > 2 * MAX_IPC_BYTES):
                self._apps_cache.popitem(last=False)
            self._apps_cache[device_id] = (time.monotonic(), copy.deepcopy(reply), size)

    def prepare_workspace(self, device_id, stop_event, timeout_s):
        with self._apps_lock:
            ticket = self._begin_apps_locked(device_id, clear=True)
        projected = None
        try:
            result = self.runner.run("prepare_workspace", device_id, None, stop_event, timeout_s)
            data = _device_snapshot(result, device_id, self.connection_type)
            if data.get("paired") is not True:
                raise TransportError("unauthorized", "Workspace device pairing is not confirmed")
            reply = {"ok": True, "device": data["device"], "paired": True}
            if "apps_error" in data:
                reply["apps_error"] = data["apps_error"]
            else:
                try:
                    projected = self._project_apps(_workspace_user_apps(data), PREPARED_APPS_TTL_S)
                except TransportError as exc:
                    reply["apps_error"] = {"code": exc.code, "reason": str(exc)}
            return reply
        except TransportError as exc:
            return _failed(exc, self.execution)
        finally:
            self._finish_apps(device_id, ticket, projected)

    def apps(self, device_id, stop_event, timeout_s, *, force=False):
        ticket = None
        projected = None
        try:
            _timeout(timeout_s)
            if stop_event.is_set():
                raise TransportError("cancelled", "Stop requested before application list")
            with self._apps_lock:
                cached = self._apps_cache.get(device_id)
                if not force and cached:
                    age = time.monotonic() - cached[0]
                    ttl = cached[1]["cache"]["ttl_s"]
                    if age < ttl:
                        reply = copy.deepcopy(cached[1])
                        reply["cache"].update(hit=True, age_s=age,
                                              reason="cached names only; not current target/permission evidence")
                        return reply
                ticket = self._begin_apps_locked(device_id, clear=force)
            result = self.runner.run("apps", device_id, None, stop_event, timeout_s)
            data = _device_snapshot(result, device_id, self.connection_type)
            if self.connection_type == "RemotePairing":
                if "apps_error" in data:
                    error = data["apps_error"]
                    if (not isinstance(error, dict) or not isinstance(error.get("code"), str)
                            or not isinstance(error.get("reason"), str)):
                        raise TransportError("protocol_error", "Workspace app catalog error is malformed")
                    raise TransportError(error["code"], error["reason"], evidence=error)
                native = _workspace_user_apps(data)
            else:
                native = _user_apps(data)
            projected = self._project_apps(native, self.apps_cache_ttl_s)
            return projected[0]
        except TransportError as exc:
            return {**_failed(exc, self.execution), "apps": [], "resolving": False}
        finally:
            if ticket is not None:
                self._finish_apps(device_id, ticket, projected)

    def create_capture(self, request):
        return _PmdHandle(self, request)


class _Stop:
    def __init__(self, *events):
        self.events = events
    def is_set(self):
        return any(event.is_set() for event in self.events)


class _PmdHandle:
    def __init__(self, transport, request):
        self.transport, self.request = transport, request
        self.closed = threading.Event()
        self.next_due = None

    def read_batch(self, stop_event, timeout_s):
        if self.closed.is_set():
            raise TransportError("device_unavailable", "Capture handle already closed")
        stop = _Stop(stop_event, self.closed)
        while self.next_due is not None and time.monotonic() < self.next_due:
            if stop.is_set():
                return None
            self.closed.wait(min(.02, max(0, self.next_due - time.monotonic())))
        result = self.transport.runner.run("sample", self.request.device_id, self.request.app_id, stop, timeout_s)
        # This is explicitly HOST result receipt after SDK cleanup, never a device timestamp.
        received_ns = time.monotonic_ns()
        received_utc = datetime.now(timezone.utc).isoformat()
        data, lookup = _snapshot(result, self.request.device_id, self.request.app_id, self.transport.connection_type)
        provenance = self.transport.execution
        metric = self.transport.describe()["metrics"][0]
        metric = {key: value for key, value in metric.items() if key != "key"}
        metric.update(value=len(lookup), availability="supported", quality="synthetic" if provenance == "synthetic" else "observed_inventory",
                      source_version=result["source_version"],
                      sampling={"requested_interval_ns": None, "effective_interval_ns": None, "source_interval_ns": None,
                                "host_poll_idle_interval_ns": int(self.transport.sample_interval_s * 1e9),
                                "reason": "Post-query idle interval is not an effective device sampling interval", "batch_size": 1,
                                "source_sequence": None, "interpolated": False})
        row = {"target": {"device_id": self.request.device_id, "app_id": self.request.app_id,
                          "device_id_source": "lockdown.UniqueDeviceID", "device_id_stability": "reported UDID; reconnect stability unverified",
                          "target_generation": self.request.target_generation, "process_id": None,
                          "process_instance": {"value": "unknown", "reason": "Installed-app Lookup does not observe a running process"}},
               "source_timestamp": {"value": received_ns, "unit": "ns", "clock_domain": "host.monotonic.worker_result_receipt",
                                    "source_origin": {"value": None, "unit": "ns", "reason": "Host monotonic epoch is unspecified"},
                                    "reason": "Host result receipt after worker cleanup, not device sample time"},
               "metrics": {"inventory.visible_user_app_count": metric}}
        raw = json.dumps({"format": "perfcollectios-normalized-v1", "provenance": provenance, "samples": [row],
                          "native_evidence": data}, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        self.next_due = time.monotonic() + self.transport.sample_interval_s
        return RawBatch(raw, "synthetic_fixture" if provenance == "synthetic" else "pymobiledevice3.installation_proxy.Lookup",
                        result["source_version"], provenance, received_ns, received_utc)

    def close(self):
        # Core calls this after read returned; concurrent close also cancels a running worker poll.
        self.closed.set()
