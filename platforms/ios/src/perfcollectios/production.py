"""Explicit production construction; import/construct/describe never touches a phone."""
import json
import threading

from .pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport
from .sysmon_footprint import SysmonFootprintTransport
from .transport import TransportError
from .timeouts import TimeoutPolicy
from .target_capabilities import capabilities, TARGET_POLICIES
from .sysmon_profiles import validate_profile
from .dtx_budget import MAX_QUEUE_WAIT_S
from .native_packets import MAX_HEARTBEATS, HEARTBEAT_SUMMARY_RESERVE
from .capacity import capacity, WINDOW_PROFILE, WINDOW_MAX_BATCHES


class Dvt16ProviderFactory:
    execution = "device_capture"
    def __init__(self, *, interval_ms=1000, batch_size=1, runner_factory=None, execution="device_capture", target_policy="debuggable_memory"):
        if target_policy not in TARGET_POLICIES:
            raise ValueError("Unknown target_policy")
        self.target_policy = target_policy
        if type(interval_ms) is not int or not 100 <= interval_ms <= 60000 or type(batch_size) is not int or not 1 <= batch_size <= 10:
            raise ValueError("DVT interval/batch out of bounds")
        self.interval_ms, self.batch_size = interval_ms, batch_size
        if execution not in ("device_capture", "synthetic") or (execution == "synthetic" and runner_factory is None):
            raise ValueError("Synthetic execution requires an explicitly injected runner factory")
        self.execution = execution
        self.runner_factory = runner_factory or (lambda: BoundedWorkerRunner(
            request_options={"interval_ms": interval_ms, "batch_size": batch_size, "target_policy": target_policy}, cooperative_cancel=True))

    def describe(self):
        result = {"production_provider": "Dvt16ProviderFactory", "stage": "production_dvt_offline_verified",
                "registration_state": "production_implemented_device_unverified" if self.execution == "device_capture" else "synthetic_provider_test_only",
                "route": "windows_usb_ios16", "code_gate": {"host": "Windows NT build>=19045", "device_class": "iPhone",
                "ios": "16.x only", "sdk": "pymobiledevice3==11.32.0", "connection_type": "USB"},
                "real_device_support": False, "real_device_validation": "not_run", "rsd_route": "unsupported; iOS17+ refused",
                "connection_modes": ["existing_usb"], "requires_target_running": True,
                "discovery_scope": "USB inventory is not a performance allowlist; preflight enforces gates",
                "capture_model": "one finite worker/tap per batch, stopped/closed before synchronous emit; gaps retained",
                "requirements": ["existing trusted pairing", "Developer Mode already enabled", "existing mounted DDI/DVT service",
                                 "running development-signed debuggable target"],
                "budgets": {"dtx_message_bytes": 262144, "dtx_header_bytes": 256, "fragments_per_message": 64,
                            "tap_full_queue_wait_cap_s":MAX_QUEUE_WAIT_S,
                            "native_full_records":64, "native_non_heartbeat_packets":64,
                            "heartbeat_count":MAX_HEARTBEATS, "heartbeat_summary_reserved_bytes":HEARTBEAT_SUMMARY_RESERVE,
                            "assembly_count": 4, "assembly_bytes": 524288, "queue_messages": 8, "channels": 8,
                            "transaction_wire_bytes": 8388608, "transaction_fragments": 512, "native_batch_bytes": 524288,
                            "worker_stdout_stderr_bytes": 1048576, "scope": "wire/queues; not whole-process RAM"},
                "stop_mechanism": "parent cancellation flag -> worker finally -> local terminate/kill fallback",
                "cooperative_grace_s": 2, "real_cancel_bound_s": "unknown", "remote_cleanup": "unknown"}
        result["target_policy"] = self.target_policy
        result["target_capabilities"] = capabilities(self.target_policy)
        result["requires_debuggable_target"] = self.target_policy == "debuggable_memory"
        if self.target_policy == "sysmon_observe":
            result["requirements"][-1] = "running selected bundle; system-authorized sysmon visibility required"
        return result

    def preflight(self, device_id, app_id, stop_event, timeout_s):
        try:
            result = self.runner_factory().run("dvt_preflight", device_id, app_id, stop_event, timeout_s)
            readiness = result["data"].get("readiness")
            if not isinstance(readiness, dict) or readiness.get("route") not in self.allowed_routes():
                raise TransportError("protocol_error", "Invalid DVT preflight response")
            if result.get("provenance") != self.execution or readiness.get("device", {}).get("device_id") != device_id or readiness.get("app_id") != app_id:
                raise TransportError("protocol_error", "DVT preflight provenance/target mismatch")
            if readiness.get("target_policy", "debuggable_memory") != self.target_policy:
                raise TransportError("protocol_error", "Worker target policy mismatch")
            if readiness.get("sysmon_profile", "minimal") != getattr(self, "sysmon_profile", "minimal"):
                raise TransportError("protocol_error", "Worker sysmon profile mismatch")
            return {"ok": True, "execution": self.execution, "real_device_support": False,
                    "cleanup": result["data"].get("cleanup", []), **readiness}
        except TransportError as exc:
            return {"ok": False, "execution": self.execution, "code": exc.code, "reason": str(exc), "evidence": exc.evidence}

    def allowed_routes(self):
        return {"windows_usb_ios16"}

    def create_capture(self, request, interval_ms, batch_size):
        if (interval_ms, batch_size) != (self.interval_ms, self.batch_size):
            raise TransportError("protocol_error", "Factory/transport capture configuration differs")
        return _ProductionHandle(self, request)


class _ProductionHandle:
    def __init__(self, factory, request):
        self.factory, self.request = factory, request
        self.closed = threading.Event()
        self.runner = factory.runner_factory()

    def read_batch(self, stop_event, timeout_s):
        if self.closed.is_set(): raise TransportError("device_unavailable", "Production handle closed")
        factory = self.factory
        if factory.batch_size * factory.interval_ms / 1000 + 1 > timeout_s:
            raise TransportError("timeout", "Read budget below configured batch duration plus 1s minimum reserve; this is not an RSD setup-time estimate")
        class Token:
            def is_set(token): return self.closed.is_set() or stop_event.is_set()
        result = self.runner.run("dvt_sample", self.request.device_id, self.request.app_id, Token(), timeout_s)
        envelope = result["data"].get("envelope")
        if not isinstance(envelope, dict) or envelope.get("provenance") != self.factory.execution:
            raise TransportError("protocol_error", "Production sysmon envelope provenance mismatch")
        if envelope.get("readiness", {}).get("target_policy", "debuggable_memory") != factory.target_policy:
            raise TransportError("protocol_error", "Sample target policy mismatch")
        if envelope.get("readiness", {}).get("sysmon_profile", "minimal") != getattr(factory,"sysmon_profile","minimal"):
            raise TransportError("protocol_error", "Sample sysmon profile mismatch")
        return json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

    def close(self):
        self.closed.set()


class VersionedDvtProviderFactory(Dvt16ProviderFactory):
    def __init__(self, *, interval_ms=1000, batch_size=1, runner_factory=None, execution="device_capture", timeout_policy=None, target_policy="debuggable_memory", native_cpu_probe=False, sysmon_profile="minimal"):
        if type(native_cpu_probe) is not bool: raise ValueError("native_cpu_probe must be bool")
        validate_profile(sysmon_profile, batch_size=batch_size, native_cpu_probe=native_cpu_probe)
        self.sysmon_profile = sysmon_profile
        self.native_cpu_probe = native_cpu_probe
        self.timeout_policy = timeout_policy or TimeoutPolicy()
        self.timeout_defaults = self.timeout_policy.as_dict()
        super().__init__(interval_ms=interval_ms, batch_size=batch_size, runner_factory=runner_factory, execution=execution, target_policy=target_policy)
        if runner_factory is None:
            self.runner_factory = lambda: BoundedWorkerRunner(request_options={"interval_ms": interval_ms,
                "batch_size": batch_size, "route_policy": "auto", "target_policy": target_policy,
                "native_cpu_probe":native_cpu_probe,
                "sysmon_profile":sysmon_profile,
                "timeout_policy": self.timeout_defaults}, cooperative_cancel=True, cooperative_grace_s=4)

    def allowed_routes(self):
        return {"windows_usb_ios15", "windows_usb_ios16", "windows_usb_rsd_coredevice", "windows_usb_rsd_tunneld"}

    def describe(self):
        result = super().describe()
        result["requirements"][1] = "Developer Mode already enabled on iOS/iPadOS 16 and later; not applicable on 15.x"
        result.update(production_provider="VersionedDvtProviderFactory", route="windows_usb_versioned",
                      primary_target="Windows USB iPhone iOS26",
                      rsd_route="owned CoreDeviceProxy userspace TCP; 17.0-17.3 borrows verified USB from local tunneld",
                      cooperative_grace_s=4, recommended_preflight_timeout_s=30, recommended_read_timeout_s=30,
                      owned_rsd_close_budget_s=2,
                      external_services_policy="17.0-17.3 USB only: reads local tunneld listing; never starts/stops daemon or tunnel",
                      experimental_ipad_usb_versions=("15.x", "16.x", "17.x", "18.x", "26.x", "27.x"),
                      version_matrix={"15.x": "experimental_usb_legacy_dvt", "16.x": "legacy DVT compatibility", "17.0-17.3.x": "experimental_verified_local_usb_tunneld",
                          "17.4+": "feature_gated_coredevice_tcp", "18.0-18.1": "feature_gated_coredevice_tcp",
                          "18.2+": "feature_gated_tcp_only_no_quic", "26.x": "primary_feature_gated_coredevice_tcp",
                          "27.x": "experimental_usb_coredevice_with_ddi_gate",
                          "other_major_or_unknown": "refused"})
        result["native_cpu_probe"] = {"enabled":self.native_cpu_probe, "field":"cpuUsage",
             "availability":"device_schema_and_native_value_unverified", "normalized_metric":False,
             "warmup":"retain and skip first Processes snapshot when advertised; fixed SDK CLI requires CPU initialization"}
        result["sysmon_profile"] = self.sysmon_profile
        result["profile_capacity"] = capacity(self.sysmon_profile).describe()
        if self.sysmon_profile==WINDOW_PROFILE:
            result["bounded_window"]={"maximum_batches":WINDOW_MAX_BATCHES,"samples_per_batch":1,
                "worker_reuse":False,"retry":False,"cadence":"worker reopen gaps; requested interval is not effective delivery frequency"}
        result["max_event_bytes"] = capacity(self.sysmon_profile).event
        limits=capacity(self.sysmon_profile)
        result["budgets"].update(dtx_message_bytes=limits.message,dtx_fragment_body_bytes=limits.fragment,
            assembly_bytes=limits.assembly,native_batch_bytes=limits.native,
            worker_stdout_stderr_bytes=limits.ipc,native_envelope_bytes=limits.envelope,
            decoded_notification_estimate_bytes=limits.decoded,decoded_nodes=limits.nodes)
        result["code_gate"].update(device_class="iPhone or iPad (experimental USB)",
                                   ios="explicit version groups + RSD identity/service/schema gates")
        result["budgets"].update(rsd_frame_bytes=262144, rsd_reassembly_bytes=262144, userspace_relays=16,
                                 rsd_allowed_http2_streams=[0, 1, 3], tunnel_mtu_max=65535)
        result["timeout_policy"] = {"seconds": self.timeout_defaults, "basis": "recommended_not_measured",
                                    "semantics": "phase caps share the outer operation deadline; cleanup grace is additional"}
        return result


def create_production_transport(*, interval_ms=1000, batch_size=1, legacy_ios16_only=False, timeout_policy=None, target_policy="debuggable_memory"):
    cls = Dvt16ProviderFactory if legacy_ios16_only else VersionedDvtProviderFactory
    factory = cls(interval_ms=interval_ms, batch_size=batch_size, target_policy=target_policy,
                  **({"timeout_policy": timeout_policy} if not legacy_ios16_only else {}))
    return SysmonFootprintTransport(factory, discovery_transport=PymobiledeviceTransport(),
                                   interval_ms=interval_ms, batch_size=batch_size)


def create_sysmon_observation_transport(*, interval_ms=1000, batch_size=1, timeout_policy=None):
    """Ordinary service-authorized process observation; device visibility unverified."""
    return create_production_transport(interval_ms=interval_ms, batch_size=batch_size,
                                      timeout_policy=timeout_policy, target_policy="sysmon_observe")
