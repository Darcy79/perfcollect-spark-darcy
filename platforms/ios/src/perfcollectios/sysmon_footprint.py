"""Injectable sysmontap decoder. Production factory must be explicitly selected.

The envelope is OUR provider protocol around SDK-native Processes rows. Hand-authored
fixtures prove parsing/lifecycle only; they are never genuine SDK capture evidence.
"""
import copy
import json
import threading
import hashlib
from datetime import datetime, timedelta

from .core import VERSION, CONTRACT
from .transport import RawBatch, TransportError, UnavailableTransport
from .capacity import transport_capacity


def footprint_description(interval_ms=1000, batch_size=1):
    return {"adapter_id": "perfcollectios", "adapter_version": VERSION, "contract_version": CONTRACT,
            "platform": "ios", "stage": "performance_decoder_offline", "real_device_support": False,
            "registration_state": "blocked_no_production_dvt_provider",
            "metric": {"key": "memory.phys_footprint_bytes", "unit": "bytes", "scope": "process",
                       "source": "pymobiledevice3.sysmontap.physFootprint", "source_version": "pymobiledevice3/11.32.0",
                       "availability": "unknown", "semantic_status": "source_defined_unverified",
                       "unit_evidence": "locked CLI _BYTE_FIELDS contains physFootprint; not PSS",
                       "window": {"value": None, "unit": "s", "reason": "SDK code does not establish the device gauge observation window"}},
            "sampling": {"requested_interval_ns": interval_ms * 1000000, "effective_interval_ns": None,
                         "source_interval_ns": None, "source_config_interval_ns": interval_ms * 1000000,
                         "unknown_reason": "Configured interval is not verified effective device cadence",
                         "default_requested_hz": 1, "highest_declared_real_hz": None,
                         "offline_fixture_hz": [1, 4, 10], "max_batch_samples": batch_size,
                         "send_period_ns": None, "send_period_reason": "batch fill and transport dependent; measured per batch",
                         "source_sequence": "unknown; adapter observation ordinal is not native source sequence",
                         "gaps": "host receipt gaps are flagged, never filled or converted into lost-device-sample counts",
                         "duplicates": "receiver deduplicates identical event_seq/content; equal metric values are not deduplicated",
                         "out_of_order": "source observation regression fails whole batch; start a new session"},
            "real_cancel_bound_s": "unknown", "remote_cleanup": "unknown"}


class SysmonFootprintTransport:
    def __init__(self, provider_factory=None, *, discovery_transport=None, interval_ms=1000, batch_size=1):
        if type(interval_ms) is not int or not 100 <= interval_ms <= 60000:
            raise ValueError("Requested interval must be 100..60000 ms; this does not declare device support")
        if type(batch_size) is not int or not 1 <= batch_size <= 10:
            raise ValueError("batch_size must be 1..10")
        self.timeout_defaults = getattr(provider_factory, "timeout_defaults", {})
        self.factory = provider_factory
        self.discovery = discovery_transport or UnavailableTransport()
        self.execution = provider_factory.execution if provider_factory is not None else "unavailable"
        if self.execution not in ("synthetic", "device_capture", "unavailable"):
            raise ValueError("Provider must explicitly declare execution provenance")
        self.interval_ms, self.batch_size = interval_ms, batch_size

    def describe(self):
        description = footprint_description(self.interval_ms, self.batch_size)
        description["execution"] = self.execution
        description["metrics"] = [description["metric"]]
        provider_describe = getattr(self.factory, "describe", None)
        if provider_describe is not None:
            description.update(provider_describe())
        return description

    def discover(self, stop_event, timeout_s):
        return self.discovery.discover(stop_event, timeout_s)

    def apps(self, device_id, stop_event, timeout_s):
        return self.discovery.apps(device_id, stop_event, timeout_s)

    def preflight(self, device_id, app_id, stop_event, timeout_s):
        if stop_event.is_set():
            return {"ok": False, "code": "cancelled", "reason": "stop requested"}
        if self.factory is None:
            return {"ok": False, "code": "service_unavailable", "reason": "No production provider explicitly configured; parser alone is not a performance backend"}
        return self.factory.preflight(device_id, app_id, stop_event, timeout_s)

    def create_capture(self, request):
        return _SysmonHandle(self, request)


class _SysmonHandle:
    def __init__(self, transport, request):
        self.transport, self.request = transport, request
        self.provider = None
        self.closed = False
        self.ordinal = 0
        self.previous_time = None
        self.identity = None

    def read_batch(self, stop_event, timeout_s):
        if self.closed:
            raise TransportError("device_unavailable", "sysmon handle closed")
        if stop_event.is_set():
            return None
        if self.transport.factory is None:
            raise TransportError("service_unavailable", "No production sysmon provider configured")
        if self.provider is None:
            # Factory must create a fresh handle; handle owns partial open cleanup.
            self.provider = self.transport.factory.create_capture(self.request, self.transport.interval_ms, self.transport.batch_size)
        raw = self.provider.read_batch(stop_event, timeout_s)
        if raw is None or stop_event.is_set():
            return None
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > transport_capacity(self.transport).envelope:
            raise TransportError("budget_exceeded", "Whole native sysmon envelope exceeds selected profile budget")
        def fail(code, message):
            return TransportError(code, message, evidence={"format": "perfcollectios-sysmon-envelope-v1",
                                  "text": raw, "provenance": self.transport.execution,
                                  "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(), "byte_length": len(raw.encode("utf-8"))})
        try:
            envelope = json.loads(raw)
            if envelope["format"] != "perfcollectios-sysmon-envelope-v1" or envelope["provenance"] != self.transport.execution:
                raise ValueError("format/provenance mismatch")
            attrs, observations, binding = envelope["process_attributes"], envelope["observations"], envelope["binding"]
            if not isinstance(attrs, list) or not attrs or any(not isinstance(a, str) for a in attrs) or len(set(attrs)) != len(attrs):
                raise ValueError("attribute schema")
            if not isinstance(observations, list) or not 1 <= len(observations) <= self.transport.batch_size:
                raise ValueError("batch sample count")
            pid = binding["pid"]
            if type(pid) is not int or pid <= 0 or binding["device_id"] != self.request.device_id or binding["app_id"] != self.request.app_id:
                raise ValueError("target binding")
            if binding.get("method") != "ProcessControl.bundle_to_pid_snapshot":
                raise ValueError("explicit bundle-to-PID binding evidence required")
            delivery = envelope["host_received_monotonic_ns"]
            if type(delivery) is not int or delivery < 0:
                raise ValueError("delivery timestamp")
            if datetime.fromisoformat(envelope["host_received_utc"]).utcoffset() != timedelta(0):
                raise ValueError("host receipt must include UTC offset")
        except (ValueError, TypeError, KeyError) as exc:
            raise fail("protocol_error", "Invalid sysmon envelope/schema/binding") from exc
        rows = []
        previous, identity = self.previous_time, self.identity
        for observation in observations:
            try:
                stamp = observation["host_observed_monotonic_ns"]
                if type(stamp) is not int or stamp < 0 or stamp > delivery:
                    raise ValueError("observation timestamp")
                if previous is not None and stamp < previous:
                    raise fail("source_time_regressed", "Host observation order regressed; no sorting")
                native = observation["row"]
                values = native["Processes"].get(str(pid))
                if values is None:
                    raise fail("target_disappeared", "Bound PID absent from Processes; no zero-filled memory")
                if not isinstance(values, list) or len(values) != len(attrs):
                    raise ValueError("attribute/value lengths")
                process = dict(zip(attrs, values))
                if "pid" in process and (type(process["pid"]) is not int or process["pid"] != pid):
                    raise ValueError("PID disagrees with native Processes key")
                instance = next(((key, process[key]) for key in ("uniqueID", "startAbsTime") if process.get(key) is not None), None)
                current_identity = (pid, instance)
                if identity is not None and current_identity != identity:
                    raise fail("target_disappeared", "PID/process instance changed; new session required")
                identity = current_identity
                value = process.get("physFootprint")
                if value is not None and (type(value) is not int or value < 0):
                    raise ValueError("physFootprint must be an integer byte count, not formatted text/negative/bool")
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise fail("protocol_error", "Invalid native process attributes/time/byte value") from exc
            missing = value is None
            requested_ns = self.transport.interval_ms * 1000000
            delta = None if previous is None else stamp - previous
            timing = {"requested_interval_ns": requested_ns, "effective_interval_ns": None, "source_interval_ns": None,
                      "source_config_interval_ns": requested_ns, "unknown_reason": "Device cadence unverified; host receipt is not source sampling time",
                      "host_observation_interval_ns": delta, "host_receipt_gap": delta is not None and delta > requested_ns * 1.5,
                      "source_sequence": None, "source_sequence_reason": "No verified native ordinal in selected SDK schema",
                      "adapter_observation_seq": self.ordinal + len(rows), "interpolated": False}
            metric = {"value": value, "display_name": "Process physical footprint", "unit": "bytes", "scope": "process",
                      "source": "synthetic_fixture" if self.transport.execution == "synthetic" else "pymobiledevice3.sysmontap.physFootprint",
                      "source_version": "synthetic-sysmon-v1" if self.transport.execution == "synthetic" else "pymobiledevice3/11.32.0",
                      "statistic": "gauge", "window": {"value": None, "unit": "s", "reason": "Native observation window unverified"},
                      "availability": "temporarily_unavailable" if missing else "supported",
                      "semantic_status": "synthetic_only" if self.transport.execution == "synthetic" else "source_defined_unverified",
                      "quality": "missing" if missing else ("synthetic" if self.transport.execution == "synthetic" else "unverified"),
                      "reason": "physFootprint attribute absent/null" if missing else "Bytes according to pinned SDK CLI; device accuracy/window not validated",
                      "sampling": timing}
            target = {"device_id": self.request.device_id, "app_id": self.request.app_id,
                      "device_id_source": "provider explicit target binding", "device_id_stability": "unverified beyond this batch",
                      "target_generation": self.request.target_generation, "process_id": pid,
                      "process_instance": {"value": "unknown", "reason": "No uniqueID/startAbsTime in snapshot; PID reuse cannot be ruled out"}
                      if instance is None else {"value": f"{instance[0]}:{instance[1]}", "source": "sysmontap." + instance[0], "semantic_status": "unverified_opaque_identity"}}
            from .target_capabilities import attribution
            target["attribution"] = attribution(self.request.app_id)
            target["observation_policy"] = getattr(self.transport.factory, "target_policy", None)
            rows.append({"target": target, "source_timestamp": {"value": stamp, "unit": "ns", "clock_domain": "host.monotonic.sysmon_observation",
                         "reason": "Host observation time; native timestamp retained without invented unit/clock mapping"},
                         "metrics": {"memory.phys_footprint_bytes": metric}, "sequence": timing})
            previous = stamp
        first, last = observations[0]["host_observed_monotonic_ns"], observations[-1]["host_observed_monotonic_ns"]
        payload = {"provenance": self.transport.execution, "samples": rows, "native_envelope_text": raw,
                   "batch_timing": {"sample_count": len(rows), "requested_batch_size": self.transport.batch_size,
                                    "first_observation_to_delivery_ns": delivery - first,
                                    "last_observation_to_delivery_ns": delivery - last,
                                    "observed_span_ns": last - first, "device_source_latency_ns": None,
                                    "reason": "Host observation/delivery intervals only; no device clock mapping"}}
        self.previous_time, self.identity = previous, identity
        self.ordinal += len(rows)
        return RawBatch(json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
                        "synthetic_fixture" if self.transport.execution == "synthetic" else "pymobiledevice3.sysmontap",
                        "synthetic-sysmon-v1" if self.transport.execution == "synthetic" else "pymobiledevice3/11.32.0",
                        self.transport.execution, delivery, envelope["host_received_utc"])

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.provider is not None:
            self.provider.close()
