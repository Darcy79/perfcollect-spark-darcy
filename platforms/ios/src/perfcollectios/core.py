"""Bounded synchronous event core, independent of SDK, Web, and storage."""
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import math
import threading

from .transport import TransportError, UnavailableTransport

CONTRACT = "perfcollect-adapter-v0.1-draft"
ADAPTER_ID = "perfcollectios"
VERSION = "0.22.0"
MAX_SAMPLES = 10
MAX_BYTES = 8 * 1024 * 1024
EVENT_OVERHEAD = 4  # session_info + initial diagnostic + failure/cancel diagnostic + end
ERROR_CODES = ("tool_unavailable", "unauthorized", "device_unavailable", "target_disappeared",
               "permission_denied", "timeout", "stopping", "invalid_batch", "budget_exceeded",
               "source_time_regressed", "source_clock_changed", "emit_failed", "cleanup_failed",
               "source_semantics_unknown", "cancelled", "internal_error", "unsupported_version",
               "service_unavailable", "protocol_error")


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def describe():
    """Pure function: no filesystem, clock, SDK, transport, or device access."""
    return {"adapter_id": ADAPTER_ID, "adapter_version": VERSION, "contract_version": CONTRACT,
            "platform": "ios", "stage": "offline_I2", "real_device_support": False,
            "interfaces": ["describe", "discover", "preflight", "apps", "collect"],
            "mode": "batch", "max_samples_per_batch": MAX_SAMPLES, "max_event_bytes": MAX_BYTES,
            "refresh_period_s": "unknown", "stop_mechanism": "cooperative stop; finally close",
            "real_cancel_bound_s": "unknown", "real_remote_cleanup": "unknown",
            "retry": "same event_seq and byte-equivalent event only; receiver owns deduplication",
            "source_clock_regression": "end failed; caller starts a new session_id",
            "identity_observation": "synthetic fixture only; no verified live process identity",
            "error_codes": list(ERROR_CODES),
            "metrics": [{"key": "memory.footprint_bytes", "display_name": "Memory footprint (synthetic)",
                         "unit": "bytes", "scope": "application", "source": "synthetic_fixture",
                         "source_version": "fixture-v1", "statistic": "instantaneous",
                         "window": {"value": None, "unit": "s", "reason": "fixture has no measured window"},
                         "availability": "unknown", "semantic_status": "synthetic_only",
                         "reason": "Fixture tests event plumbing only; no real footprint/PSS/CPU/FPS claim"}]}


@dataclass(frozen=True)
class CaptureRequest:
    session_id: str
    device_id: str
    app_id: str
    target_generation: int = 0
    max_batches: int = 100
    read_timeout_s: float | None = None
    preflight_timeout_s: float | None = None
    first_batch_timeout_s: float | None = None

    @classmethod
    def interactive(cls, session_id, device_id, app_id, *, event_budget=100000,
                    max_batches=None, **options):
        """User-stoppable bounded session; reserve terminal events in receiver budget.

        This is not infinite capture. The caller must surface the safety cap and
        use a fresh session ID if another bounded session is requested.
        """
        if type(event_budget) is not int or event_budget < EVENT_OVERHEAD + 1:
            raise ValueError("event_budget must be an integer >=5")
        available = min(100000, event_budget - EVENT_OVERHEAD)
        if max_batches is None:
            max_batches = available
        if type(max_batches) is not int or not 1 <= max_batches <= available:
            raise ValueError("max_batches exceeds bounded receiver event budget")
        return cls(session_id, device_id, app_id, max_batches=max_batches, **options)

    def __post_init__(self):
        for name in ("session_id", "device_id", "app_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 1024:
                raise ValueError(name + " must be a nonempty string <=1024 characters")
        if type(self.target_generation) is not int or self.target_generation < 0:
            raise ValueError("target_generation must be a nonnegative integer")
        if type(self.max_batches) is not int or not 1 <= self.max_batches <= 100000:
            raise ValueError("max_batches must be 1..100000")
        from .timeouts import seconds
        for value in (self.read_timeout_s, self.preflight_timeout_s, self.first_batch_timeout_s):
            if value is not None: seconds(value)



class CaptureFailure(RuntimeError):
    def __init__(self, summary):
        self.summary = summary
        super().__init__(summary["reason"])


class _EmitFailure(RuntimeError):
    pass


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate_rows(raw, request, last_time, clock_domain, max_bytes=MAX_BYTES,independent_sources=()):
    """Validate a complete batch before publishing any point; never infer units."""
    if not isinstance(raw.raw, str):
        raise TransportError("invalid_batch", "Raw evidence must be UTF-8 text")
    if len(raw.raw) > max_bytes or len(raw.raw.encode("utf-8")) > max_bytes:
        raise TransportError("budget_exceeded", "Raw evidence exceeds event budget")
    if raw.provenance not in ("synthetic", "device_capture") or not _text(raw.source) or not _text(raw.source_version):
        raise TransportError("invalid_batch", "Missing evidence provenance/source/version")
    if type(raw.host_received_monotonic_ns) is not int or raw.host_received_monotonic_ns < 0:
        raise TransportError("invalid_batch", "Invalid host receipt monotonic time")
    try:
        receipt = datetime.fromisoformat(raw.host_received_utc)
        if receipt.utcoffset() != timedelta(0):
            raise ValueError("not UTC")
        data = json.loads(raw.raw)
        rows = data["samples"]
    except (ValueError, TypeError, KeyError) as exc:
        raise TransportError("invalid_batch", "Invalid normalized evidence/host UTC") from exc
    if not isinstance(data, dict) or data.get("provenance") != raw.provenance:
        raise TransportError("invalid_batch", "Evidence provenance mismatch")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_SAMPLES:
        raise TransportError("invalid_batch", "Batch must contain 1..10 samples")
    output = []
    previous = last_time
    domain = clock_domain
    times=dict(last_time or {}) if independent_sources else None
    domains=dict(clock_domain or {}) if independent_sources else None
    for row in rows:
        if not isinstance(row, dict):
            raise TransportError("invalid_batch", "Row is not an object")
        target = row.get("target", {})
        if not isinstance(target, dict) or type(target.get("target_generation")) is not int or (target.get("device_id"), target.get("app_id"), target.get("target_generation")) != (request.device_id, request.app_id, request.target_generation):
            raise TransportError("target_disappeared", "Target identity/generation changed; new session required")
        if not _text(target.get("device_id_source")) or not _text(target.get("device_id_stability")):
            raise TransportError("invalid_batch", "Missing device identity provenance")
        pid, instance = target.get("process_id"), target.get("process_instance")
        if pid is not None and (type(pid) is not int or pid <= 0):
            raise TransportError("invalid_batch", "Invalid process PID")
        if not isinstance(instance, dict) or not _text(instance.get("value")) or (instance["value"] == "unknown" and not _text(instance.get("reason"))):
            raise TransportError("invalid_batch", "Unknown process instance requires a reason")
        stamp = row.get("source_timestamp", {})
        if independent_sources:
            source=row.get("observation_source")
            if source not in independent_sources or row.get("observation_mode")!="metric_update":
                raise TransportError("invalid_batch","Unknown independent observation source")
            previous=times.get(source); domain=domains.get(source)
        if not isinstance(stamp, dict) or not _finite(stamp.get("value")) or not _text(stamp.get("unit")) or not _text(stamp.get("clock_domain")):
            raise TransportError("invalid_batch", "Missing finite source timestamp/unit/clock domain")
        observed = (stamp["unit"], stamp["clock_domain"])
        if domain is not None and domain != observed:
            raise TransportError("source_clock_changed", "Source clock domain changed; new session required")
        domain = observed
        if previous is not None and stamp["value"] < previous:
            raise TransportError("source_time_regressed", "Source time regressed; new session required")
        previous = stamp["value"]
        if independent_sources: times[source]=previous; domains[source]=domain
        metrics = row.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            raise TransportError("invalid_batch", "Missing metric objects")
        for key, metric in metrics.items():
            required = ("value", "display_name", "unit", "scope", "source", "source_version", "statistic",
                        "window", "availability", "semantic_status", "quality", "reason")
            if not _text(key) or not isinstance(metric, dict) or any(field not in metric for field in required):
                raise TransportError("invalid_batch", "Missing metric semantics")
            for field in ("display_name", "unit", "scope", "source", "source_version", "statistic", "semantic_status", "quality"):
                if not _text(metric[field]):
                    raise TransportError("invalid_batch", "Invalid metric semantics: " + field)
                if metric[field] == "unknown" and not _text(metric["reason"]):
                    raise TransportError("invalid_batch", "Unknown metric semantics require a reason")
            if metric["availability"] not in ("supported", "unsupported", "permission_denied", "temporarily_unavailable", "unknown"):
                raise TransportError("invalid_batch", "Invalid availability")
            value = metric["value"]
            if value is None:
                if not _text(metric["reason"]) or metric["quality"] != "missing":
                    raise TransportError("invalid_batch", "Missing value needs reason and missing quality")
            elif not _finite(value) or metric["availability"] != "supported":
                raise TransportError("invalid_batch", "Non-numeric/non-finite or unavailable metric value")
            if raw.provenance == "synthetic" and (metric["semantic_status"] != "synthetic_only" or metric["source"] != "synthetic_fixture"):
                raise TransportError("invalid_batch", "Synthetic metrics must stay explicitly synthetic")
            if not isinstance(metric["window"], dict) or any(field not in metric["window"] for field in ("value", "unit")):
                raise TransportError("invalid_batch", "Missing metric window")
            if metric["window"]["value"] is None and not _text(metric["window"].get("reason")):
                raise TransportError("invalid_batch", "Unknown window needs reason")
            if not _text(metric["window"]["unit"]) or (metric["window"]["value"] is not None and
                    (not _finite(metric["window"]["value"]) or metric["window"]["value"] < 0)):
                raise TransportError("invalid_batch", "Invalid window value/unit")
        output.append(copy.deepcopy(row))
    return output, times if independent_sources else previous, domains if independent_sources else domain


class IOSAdapter:
    def __init__(self, transport=None):
        self.transport = transport if transport is not None else UnavailableTransport()

    def describe(self):
        transport_describe = getattr(self.transport, "describe", None)
        return transport_describe() if transport_describe is not None else describe()

    def _timeout(self, name, value=None):
        from .timeouts import seconds
        return seconds(value if value is not None else getattr(self.transport, "timeout_defaults", {}).get(name, 5))

    def discover(self, stop_event=None, timeout_s=None):
        return self.transport.discover(stop_event if stop_event is not None else threading.Event(), self._timeout("discover", timeout_s))

    def preflight(self, device_id, app_id=None, stop_event=None, timeout_s=None):
        return self.transport.preflight(device_id, app_id, stop_event if stop_event is not None else threading.Event(), self._timeout("preflight", timeout_s))

    def apps(self, device_id, stop_event=None, timeout_s=None):
        return self.transport.apps(device_id, stop_event if stop_event is not None else threading.Event(), self._timeout("apps", timeout_s))

    def collect(self, request, emit, stop_event):
        """One fresh handle per call. No storage or producer queue.

        emit must synchronously acknowledge with durable=True or accepted=True.
        A broken emit channel stops all further emission: admission is ambiguous;
        return local failure via CaptureFailure.summary, never fake a terminal ack.
        Ordinary source failures emit diagnostic/end after close, then raise.
        """
        if not isinstance(request, CaptureRequest):
            raise TypeError("request must be CaptureRequest")
        from .capacity import transport_capacity, BOUNDED_PROFILE, WINDOW_PROFILE, WINDOW_MAX_BATCHES
        limits = transport_capacity(self.transport)
        if hasattr(self.transport,"validate_capture_request"):
            self.transport.validate_capture_request(request)
        if getattr(getattr(self.transport,"factory",None),"sysmon_profile",None)==BOUNDED_PROFILE and request.max_batches!=1:
            raise ValueError("Bounded large-message comparison requires max_batches=1")
        if getattr(getattr(self.transport,"factory",None),"sysmon_profile",None)==WINDOW_PROFILE and request.max_batches>WINDOW_MAX_BATCHES:
            raise ValueError("Bounded window requires max_batches=1..3")
        event_limit = limits.event
        read_timeout = self._timeout("read", request.read_timeout_s)
        preflight_timeout = self._timeout("preflight", request.preflight_timeout_s)
        first_timeout = self._timeout("first_batch", request.first_batch_timeout_s if request.first_batch_timeout_s is not None else request.read_timeout_s)
        seq = count = batches = 0
        handle = None
        last_time = domain = None
        status, reason, code = "complete", "source exhausted", None
        broken = False
        terminal = False
        cleanup = "not_opened"
        cleanup_error = None

        def send(kind, payload):
            nonlocal seq, broken
            event = {"event": kind, "contract_version": CONTRACT, "session_id": request.session_id,
                     "platform": "ios", "adapter_id": ADAPTER_ID, "adapter_version": VERSION,
                     "event_seq": seq, "payload": payload}
            if len(encoded(event)) > event_limit:
                raise TransportError("budget_exceeded", "Complete event exceeds selected profile limit; no truncation")
            try:
                ack = emit(event)
                if not isinstance(ack, dict) or ack.get("accepted") is False or ack.get("ok") is False or ack.get("error") or not (ack.get("durable") is True or ack.get("accepted") is True):
                    raise ValueError("emit did not acknowledge admission")
                if kind=="sample_batch" and getattr(self.transport,"requires_durable_ack",False) and ack.get("durable") is not True:
                    raise ValueError("Persistent stream requires durable ACK")
            except Exception as exc:
                broken = True
                raise _EmitFailure("Synchronous emit rejected/failed; admission of last event unknown") from exc
            seq += 1
            return ack

        failed_evidence = None
        transport_evidence = None
        try:
            send("session_info", {"execution": self.transport.execution, "capabilities": self.describe(),
                                  "target": {"device_id": request.device_id, "app_id": request.app_id,
                                             "target_generation": request.target_generation,
                                             "device_id_source": "caller_request; not yet observed",
                                             "device_id_stability": "unknown; no live validation",
                                             "process_id": None,
                                             "process_instance": {"value": "unknown", "reason": "Not resolved before preflight; sample carries batch observation"}},
                                  "limits": {"max_batches": request.max_batches,
                                             "max_event_overhead": EVENT_OVERHEAD,
                                             "read_timeout_s": read_timeout, "preflight_timeout_s": preflight_timeout,
                                             "first_batch_timeout_s": first_timeout}})
            send("diagnostic", {"severity": "info", "code": "source_semantics_unknown",
                                "execution": self.transport.execution,
                                "reason": ("Experimental SDK inventory route; device compatibility and remote cleanup unverified"
                                           if self.transport.execution == "device_capture" else
                                           "Offline I2; real SDK, metric semantics and remote cancellation unverified")})
            if stop_event.is_set():
                status, reason, code = "cancelled", "stop requested before production", "cancelled"
            else:
                check = self.preflight(request.device_id, request.app_id, stop_event, preflight_timeout)
                if not check.get("ok"):
                    if check.get("code") == "cancelled":
                        status, reason, code = "cancelled", "stop requested during preflight", "cancelled"
                    else:
                        raise TransportError(check.get("code", "device_unavailable"), check.get("reason", "preflight failed"), evidence=check.get("evidence"))
                if status != "cancelled":
                    handle = self.transport.create_capture(request)
                    while batches < request.max_batches:
                        if stop_event.is_set():
                            status, reason, code = "cancelled", "stop requested; production stopped", "cancelled"
                            break
                        raw = handle.read_batch(stop_event, first_timeout if batches == 0 else read_timeout)
                        if stop_event.is_set():
                            status, reason, code = "cancelled", "stop requested during read; unsubmitted batch discarded", "cancelled"
                            break
                        if raw is None:
                            reason=getattr(handle,"end_reason",reason)
                            break
                        failed_evidence = raw
                        rows, next_time, next_domain = _validate_rows(raw, request, last_time, domain,event_limit,
                            getattr(self.transport,"independent_source_clocks",()))
                        if raw.provenance != self.transport.execution:
                            raise TransportError("invalid_batch", "Transport/evidence execution mismatch")
                        batch_id = f"{request.session_id}:batch:{batches}"
                        for index, row in enumerate(rows):
                            row.update(sample_id=f"{batch_id}:{index}", index=index)
                        payload = {"batch_id": batch_id, "validation": "passed", "execution": raw.provenance,
                                   "samples": rows, "host_received_monotonic_ns": raw.host_received_monotonic_ns,
                                   "host_received_utc": raw.host_received_utc,
                                   "raw_evidence": {"text": raw.raw, "encoding": "utf-8", "provenance": raw.provenance,
                                                    "source": raw.source, "source_version": raw.source_version,
                                                    "sha256": hashlib.sha256(raw.raw.encode("utf-8")).hexdigest()},
                                   "identity_observation": "batch snapshot only; no continuous process validation"}
                        batch_timing = json.loads(raw.raw).get("batch_timing")
                        if batch_timing is not None:
                            if not isinstance(batch_timing, dict):
                                raise TransportError("invalid_batch", "batch_timing must be an object")
                            payload["batch_timing"] = batch_timing
                        ack=send("sample_batch", payload)
                        count += len(rows)
                        batches += 1
                        last_time, domain = next_time, next_domain
                        failed_evidence = None
                        if hasattr(handle,"acknowledge_batch"):
                            handle.acknowledge_batch(ack,stop_event)
                    else:
                        reason = "requested batch limit reached"
                    if stop_event.is_set() and status == "complete":
                        status, reason, code = "cancelled", "stop requested; production stopped", "cancelled"
        except _EmitFailure as exc:
            status, reason, code = "failed", str(exc), "emit_failed"
        except Exception as exc:
            status, reason = "failed", str(exc)
            code = exc.code if isinstance(exc, TransportError) and exc.code in ERROR_CODES else "internal_error"
            if isinstance(exc, TransportError) and isinstance(exc.evidence, dict):
                transport_evidence = exc.evidence
            if code == "cancelled" and stop_event.is_set():
                status = "cancelled"
        except BaseException as exc:
            status, reason, code = "failed", type(exc).__name__, "internal_error"
            raise
        finally:
            # Close BEFORE terminal emission so cleanup failures cannot masquerade as success.
            if handle is not None:
                try:
                    handle.close()
                    cleanup = "local_handle_closed"
                except Exception as exc:
                    cleanup, cleanup_error = "failed", str(exc)
                    if status != "failed":
                        status, reason, code = "failed", "Capture cleanup failed", "cleanup_failed"
            stream_terminal=getattr(handle,"terminal_metadata",None) if handle is not None else None
            if (isinstance(stream_terminal,dict) and stream_terminal.get("status") in ("failed","cancelled") and
                (status!="failed" or (cleanup=="local_handle_closed" and code in ("service_unavailable","protocol_error")))):
                status=stream_terminal["status"]
                reason=stream_terminal.get("reason","Stream ended")
                code=stream_terminal.get("code") or ("cancelled" if status=="cancelled" else "service_unavailable")
            summary = {"status": status, "reason": reason, "code": code,
                       "termination_trigger": ("stop_requested" if status == "cancelled" else
                                               "error" if status == "failed" else
                                               "duration_limit" if reason=="stream duration limit reached" else
                                               "batch_limit" if reason == "requested batch limit reached" else "source_exhausted"),
                       "sample_count": count, "batch_count": batches, "execution": self.transport.execution,
                       "cleanup": cleanup, "cleanup_error": cleanup_error, "remote_cleanup": "unknown",
                       "real_cancel_bound_s": "unknown", "terminal_delivered": False,
                       "counts_scope": "acknowledged admission only; ambiguous emit may have persisted"}
            if handle is not None and hasattr(handle,"terminal_metadata"):
                summary["stream_terminal"]=handle.terminal_metadata
            if not broken:
                try:
                    if status != "complete":
                        diagnostic = {"severity": "error" if status == "failed" else "info", "code": code,
                                      "reason": reason, "cleanup": cleanup, "cleanup_error": cleanup_error}
                        if transport_evidence is not None:
                            diagnostic["transport_evidence"] = copy.deepcopy(transport_evidence)
                            if len(encoded(diagnostic)) > event_limit - 32768:
                                diagnostic["transport_evidence"].pop("text", None)
                                diagnostic["transport_evidence"]["omission_reason"] = "diagnostic budget; native evidence hash/length retained"
                        if failed_evidence is not None and isinstance(failed_evidence.raw, str):
                            evidence = failed_evidence.raw
                            diagnostic["evidence"] = {"byte_length": len(evidence.encode("utf-8")),
                                                      "sha256": hashlib.sha256(evidence.encode("utf-8")).hexdigest(),
                                                      "provenance": failed_evidence.provenance,
                                                      "source": failed_evidence.source,
                                                      "source_version": failed_evidence.source_version,
                                                      "retained_by_transport": False}
                            # Keep full evidence if bounded; otherwise preserve hash/length and explicit omission.
                            if len(evidence.encode("utf-8")) <= event_limit // 4:
                                diagnostic["evidence"]["text"] = evidence
                            else:
                                diagnostic["evidence"]["omission_reason"] = "failed evidence exceeds diagnostic budget; no valid samples were clipped"
                            if len(encoded(diagnostic)) > event_limit - 32768:
                                diagnostic["evidence"].pop("text", None)
                                diagnostic["evidence"]["omission_reason"] = "failed evidence JSON encoding exceeds diagnostic budget; hash and length retained"
                        send("diagnostic", diagnostic)
                    send("session_end", {k: v for k, v in summary.items() if k != "terminal_delivered"})
                    terminal = True
                except Exception as exc:
                    status, reason, code = "failed", str(exc), "emit_failed"
            summary = {**summary, "status": status, "reason": reason, "code": code,
                       "termination_trigger": "error" if status == "failed" else summary["termination_trigger"],
                       "terminal_delivered": terminal}
        if status == "failed":
            raise CaptureFailure(summary)
        return summary
