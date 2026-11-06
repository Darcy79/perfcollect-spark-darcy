"""Bounded per-process network counters over a caller-owned DVT provider."""
import asyncio
import datetime
import inspect
import json
import math
import sys
import time

from .native_packets import SECRET_KEYS, encode_native, type_name
from .transport import TransportError

OBSERVATION_FORMAT = "perfcollectios-network-observation-v1"
EVIDENCE_FORMAT = "perfcollectios-network-evidence-v1"
SOURCE_VERSION = "pymobiledevice3/11.32.0"
COUNTER_FIELDS = (
    ("net.rx.bytes", "network.process_rx_bytes"),
    ("net.tx.bytes", "network.process_tx_bytes"),
)
_MISSING = object()


def _default_factory(dvt, pid_list, interval_ms):
    from pymobiledevice3.services.dvt.instruments.network_statistics import NetworkStatistics

    class WarmupPreservingNetworkStatistics:
        """Retain the SDK's discarded reply and expose empty periodic replies."""

        def __init__(self):
            self.service = NetworkStatistics(dvt, pid_list, interval_ms=interval_ms)
            self.warmup_sample = _MISSING

        async def __aenter__(self):
            await self.service.connect()
            await self.service.service.start_sampling_for_pids_(pid_list)
            self.warmup_sample = await self.service._sample_once()
            return self

        async def __aexit__(self, exc_type, exc, tb):
            await self.service.__aexit__(exc_type, exc, tb)

        async def __aiter__(self):
            while True:
                await asyncio.sleep(interval_ms / 1000)
                yield await self.service._sample_once()

    return WarmupPreservingNetworkStatistics()


def _encode_network_native(value, *, sequence_types=(list, tuple), max_nodes=20000):
    nodes = 0
    omissions = []

    def encode(item, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes or depth > 32:
            raise TransportError("budget_exceeded", "Network evidence node/depth budget exceeded")
        if type(item) is datetime.datetime:
            aware = item.tzinfo is not None and item.utcoffset() is not None
            encoded = {
                "$type": "datetime",
                "python_type": type_name(item),
                "isoformat": item.isoformat(),
                "timezone_status": "offset_aware" if aware else "naive_not_assumed_utc",
                "utc_isoformat": item.astimezone(datetime.timezone.utc).isoformat() if aware else None,
            }
            return encoded
        if type(item) is dict:
            if len(item) > max_nodes:
                raise TransportError("budget_exceeded", "Network evidence mapping exceeds node budget")
            pairs = []
            for key, val in item.items():
                encoded_key = encode(key, depth + 1)
                if type(key) is str and key.lower() in SECRET_KEYS:
                    omissions.append("secret_key_redacted")
                    encoded_val = {"$type": "redacted"}
                else:
                    encoded_val = encode(val, depth + 1)
                pairs.append([encoded_key, encoded_val])
            return {"$type": "dict", "items": pairs}
        if type(item) in sequence_types:
            if len(item) > max_nodes:
                raise TransportError("budget_exceeded", "Network evidence sequence exceeds node budget")
            values = list.__iter__(item) if isinstance(item, list) else tuple.__iter__(item)
            result = [encode(v, depth + 1) for v in values]
            if type(item) is list:
                return result
            if type(item) is tuple:
                return {"$type": "tuple", "items": result}
            return {"$type": "list_subclass", "python_type": type_name(item), "items": result}
        encoded, scalar_omissions = encode_native(item, sequence_types=sequence_types, max_nodes=max_nodes)
        omissions.extend(scalar_omissions)
        return encoded

    encoded = encode(value)
    return encoded, omissions


def _encoded_size(value, limit, stage):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False,
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise TransportError("protocol_error", "Network " + stage + " is not strict UTF-8 JSON") from exc
    if len(encoded) > limit:
        raise TransportError("budget_exceeded", "Network " + stage + " exceeds the single-event byte limit",
                             evidence={"stage": stage, "event_bytes": len(encoded),
                                       "event_byte_limit": limit})
    return encoded


def _counter_state(record, field):
    if field not in record:
        return None, "unsupported", "missing", "Native network record has no " + field
    value = record[field]
    if value is None:
        return None, "temporarily_unavailable", "missing", "Native network counter is null: " + field
    if type(value) is not int or not 0 <= value < 2 ** 64:
        return None, "unknown", "missing", "Native network counter is not an unsigned 64-bit integer: " + field
    return value, "supported", "unverified", "Raw cumulative process counter; accuracy is unverified"


def _native_time(record):
    fields = {}
    for field, value in record.items():
        if field == "time" or (isinstance(field, str) and field.endswith(".time")):
            fields[field] = {
                "value": _encode_network_native(value)[0],
                "native_python_type": type_name(value),
                "unit": "unknown",
                "clock_domain": "unknown",
            }
    return {
        "fields": fields,
        "status": "raw_candidate_unverified" if fields else "not_reported",
        "host_clock_aligned": False,
        "reason": "Native time retained without inferred units or host-clock alignment",
    }


def _source_deltas(record):
    deltas = {}
    for field, value in record.items():
        if isinstance(field, str) and field.endswith(".delta"):
            deltas[field] = {
                "native_field": field,
                "native_value": _encode_network_native(value)[0],
                "native_python_type": type_name(value),
                "statistic": "source_delta",
                "derived_by_perfcollect": False,
                "unit": "bytes" if ".bytes" in field else "unknown",
                "reason": "Source-provided delta retained verbatim; never differenced again",
            }
    return deltas


def _validate_duration(name, value, upper):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
        raise ValueError(name + " must be finite and in (0, " + str(upper) + "]")


def _attach_cleanup(primary, cleanup):
    evidence = {"network_cleanup": cleanup.evidence}
    if isinstance(primary, TransportError):
        primary.evidence = {**(primary.evidence or {}), **evidence}
    else:
        primary.network_cleanup_evidence = evidence


class NetworkSource:
    """Own one NetworkStatistics sampler; the caller owns DVT, persistence and ACKs."""

    def __init__(self, dvt, pid, target_context, evidence_sink, *, factory=None,
                 provenance="device_capture", source_version=SOURCE_VERSION,
                 clock=time.monotonic_ns, interval_ms=1000, max_observations=10,
                 max_events=32, max_event_bytes=256 * 1024,
                 max_evidence_bytes=4 * 1024 * 1024, max_duration_s=15,
                 stage_timeout_s=5, stop_timeout_s=2, sequence_types=(list, tuple),stop_event=None):
        if type(pid) is not int or not 0 < pid < 2 ** 31:
            raise ValueError("pid must be a positive signed 32-bit integer")
        if type(target_context) is not dict or not target_context:
            raise ValueError("target_context must be a non-empty dictionary")
        if any(type(key) is str and key.lower() in SECRET_KEYS for key in target_context):
            raise ValueError("target_context must not contain secret material")
        target_bytes = _encoded_size(target_context, 4096, "target context")
        if not callable(evidence_sink):
            raise TypeError("evidence_sink must be callable")
        if not isinstance(provenance, str) or not provenance:
            raise ValueError("provenance must be a non-empty string")
        if not isinstance(source_version, str) or not source_version:
            raise ValueError("source_version must be a non-empty string")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if type(interval_ms) is not int or not 1 <= interval_ms <= 60000:
            raise ValueError("interval_ms must be an integer in 1..60000")
        if type(max_observations) is not int or not 1 <= max_observations <= 1024:
            raise ValueError("max_observations must be an integer in 1..1024")
        if type(max_events) is not int or not max_observations < max_events <= 4096:
            raise ValueError("max_events must exceed max_observations and be at most 4096")
        if type(max_event_bytes) is not int or not 1024 <= max_event_bytes <= 4 * 1024 * 1024:
            raise ValueError("max_event_bytes must be an integer in 1024..4194304")
        if type(max_evidence_bytes) is not int or not max_event_bytes <= max_evidence_bytes <= 64 * 1024 * 1024:
            raise ValueError("max_evidence_bytes must be between max_event_bytes and 67108864")
        _validate_duration("max_duration_s", max_duration_s, 3600)
        _validate_duration("stage_timeout_s", stage_timeout_s, 300)
        _validate_duration("stop_timeout_s", stop_timeout_s, 30)
        self.dvt = dvt
        self.pid = pid
        self.target_context = json.loads(target_bytes.decode("utf-8"))
        self.evidence_sink = evidence_sink
        self.factory = factory or _default_factory
        self.provenance = provenance
        self.source_version = source_version
        self.clock = clock
        self.interval_ms = interval_ms
        self.max_observations = max_observations
        self.max_events = max_events
        self.max_event_bytes = max_event_bytes
        self.max_evidence_bytes = max_evidence_bytes
        self.max_duration_s = max_duration_s
        self.stage_timeout_s = stage_timeout_s
        self.stop_timeout_s = stop_timeout_s
        self.sequence_types = sequence_types
        self.network = None
        self.cleanup = []
        self.last_summary = None
        self._deadline = None
        self._stop_event = stop_event
        self._exit_started = False
        self._warmup_recorded = False
        self._warmup_events = 0
        self._responses_seen = 0
        self._raw_events = 0
        self._observations = 0
        self._ignored_responses = 0
        self._target_missing = 0
        self._identity_conflicts = 0
        self._counter_resets = 0
        self._evidence_bytes = 0
        self._previous = {}

    def _now(self):
        value = self.clock()
        if type(value) is not int or value < 0:
            raise TransportError("protocol_error", "Injected clock must return non-negative integer nanoseconds")
        return value

    def _summary(self, status, trigger):
        summary = {
            "status": status,
            "termination_trigger": trigger,
            "pid": self.pid,
            "responses_seen": self._responses_seen,
            "raw_events": self._raw_events,
            "observations": self._observations,
            "warmup_events": self._warmup_events,
            "ignored_responses": self._ignored_responses,
            "target_missing_responses": self._target_missing,
            "identity_conflict_responses": self._identity_conflicts,
            "counter_resets": self._counter_resets,
            "evidence_bytes": self._evidence_bytes,
            "observation_limit": self.max_observations,
            "event_limit": self.max_events,
            "evidence_byte_limit": self.max_evidence_bytes,
            "duration_limit_s": self.max_duration_s,
            "cleanup": list(self.cleanup),
        }
        self.last_summary = summary
        return summary

    async def _cancel_tasks(self, *tasks):
        primary = sys.exc_info()[1]
        tasks = tuple(task for task in tasks if task is not None)
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        _, unfinished = await asyncio.wait(tasks, timeout=self.stop_timeout_s)
        for task in tasks:
            if task.done() and not task.cancelled():
                task.exception()
        if unfinished:
            for task in unfinished:
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            record = {"action": "cancel_tasks", "status": "failed", "unsettled_tasks": len(unfinished)}
            self.cleanup.append(record)
            cleanup = TransportError("cleanup_failed", "Network task did not settle after cancellation",
                                     evidence={"cleanup": list(self.cleanup), "remote_cleanup": "unknown"})
            if primary is not None:
                _attach_cleanup(primary, cleanup)
            else:
                raise cleanup

    async def _bounded(self, awaitable, stage):
        pending = asyncio.ensure_future(awaitable)
        watcher = None
        if self._stop_event is not None:
            async def watch_stop():
                while not self._stop_event.is_set():
                    await asyncio.sleep(.01)
            watcher = asyncio.create_task(watch_stop())
        waiting = (pending, watcher) if watcher is not None else (pending,)
        remaining = max(0, min(self.stage_timeout_s, self._deadline - time.monotonic()))
        try:
            done, _ = await asyncio.wait(waiting, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if pending in done:
                return pending.result()
            if watcher in done and self._stop_event.is_set():
                raise asyncio.CancelledError()
            raise TransportError("timeout", "Network stage exceeded its bounded deadline: " + stage,
                                 evidence={"stage": stage, "termination_category": "stage_or_duration_limit"})
        finally:
            await self._cancel_tasks(pending, watcher)

    async def _cleanup_call(self, awaitable):
        pending = asyncio.ensure_future(awaitable)
        try:
            # Acquisition expiry must not erase the independent cleanup grace.
            remaining = self.stop_timeout_s
            done, _ = await asyncio.wait((pending,), timeout=remaining)
            if pending not in done:
                raise TimeoutError("Network cleanup deadline exceeded")
            return pending.result()
        finally:
            await self._cancel_tasks(pending)

    async def _call(self, callback, value, stage):
        result = callback(value)
        if inspect.isawaitable(result):
            result = await self._bounded(result, stage)
        if time.monotonic() >= self._deadline:
            raise TransportError("timeout", "Synchronous network callback exceeded the total deadline",
                                 evidence={"stage": stage, "termination_category": "callback_timeout"})
        return result

    async def _record(self, raw, disposition, reason):
        event_seq = self._raw_events
        observed = self._now()
        encoded_raw, omissions = _encode_network_native(raw, sequence_types=self.sequence_types)
        record = {
            "format": EVIDENCE_FORMAT,
            "event_seq": event_seq,
            "pid": self.pid,
            "target_context": self.target_context,
            "host_observed_monotonic_ns": observed,
            "native_python_type": type_name(raw),
            "disposition": disposition,
            "projection_reason": reason,
            "raw_event": encoded_raw,
            "encoding": "network-native-tagging-v1",
            "encoding_omissions": omissions,
            "evidence_scope": "Complete SDK-decoded response including all PIDs; not DTX wire bytes",
        }
        encoded = _encoded_size(record, self.max_event_bytes, "evidence")
        if self._raw_events >= self.max_events:
            raise TransportError("budget_exceeded", "Network raw response budget exceeded",
                                 evidence={"event_seq": event_seq, "event_limit": self.max_events})
        if self._evidence_bytes + len(encoded) > self.max_evidence_bytes:
            raise TransportError("budget_exceeded", "Network total evidence byte budget exceeded",
                                 evidence={"event_seq": event_seq, "event_bytes": len(encoded),
                                           "evidence_bytes": self._evidence_bytes,
                                           "evidence_byte_limit": self.max_evidence_bytes})
        try:
            ack = await self._call(self.evidence_sink, record, "evidence_sink")
            if not isinstance(ack, dict) or ack.get("durable") is not True \
                    or not isinstance(ack.get("reference"), dict) or not ack["reference"]:
                raise TransportError("evidence_failed",
                                     "Network evidence sink requires durable=True and a nonempty reference")
            reference = ack["reference"]
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if isinstance(exc, TransportError):
                exc.evidence = {**(exc.evidence or {}), "event_seq": event_seq, "stage": "evidence_sink"}
                raise
            raise TransportError("evidence_failed", "Network evidence receiver failed; observation not projected",
                                 evidence={"event_seq": event_seq, "error_type": type(exc).__name__}) from exc
        self._raw_events += 1
        self._evidence_bytes += len(encoded)
        if omissions:
            raise TransportError("protocol_error",
                                 "Network evidence contains redacted or unsupported values; projection blocked")
        return event_seq, observed, reference

    def _target_record(self, raw):
        if not isinstance(raw, dict):
            self._ignored_responses += 1
            return None, "empty_response" if raw is None or raw == {} else "ignored_non_mapping", \
                   "SDK returned an empty/non-mapping response; no process observation"
        if not raw:
            self._ignored_responses += 1
            return None, "empty_response", "SDK returned an empty PID mapping; no process observation"
        if not any(type(key) is int and key == self.pid for key in raw):
            self._target_missing += 1
            return None, "target_missing", "Target PID is absent; other PIDs are retained only as evidence"
        if str(self.pid) in raw:
            self._identity_conflicts += 1
            return None, "identity_conflict", "Ambiguous integer/string keys for target PID; complete response retained"
        record = raw[self.pid]
        if not isinstance(record, dict):
            self._identity_conflicts += 1
            return None, "identity_conflict", "Target PID record is not a dictionary"
        record_pid = record.get("pid", _MISSING)
        if type(record_pid) is not int or record_pid != self.pid:
            self._identity_conflicts += 1
            return None, "identity_conflict", "Mapping key and record.pid are missing, mistyped or inconsistent"
        return record, "observed", "Exact integer mapping key and record.pid match the caller-supplied PID"

    def _counter_metric(self, record, field, key):
        value, availability, quality, reason = _counter_state(record, field)
        continuity = "unavailable"
        previous = self._previous.get(field)
        if value is not None:
            if previous is None:
                continuity = "initial"
            elif value < previous:
                continuity = "reset"
                self._counter_resets += 1
                reason = "Cumulative counter decreased; raw value retained and no rate synthesized"
            else:
                continuity = "continuous"
            self._previous[field] = value
        native = record.get(field)
        return {
            "key": key,
            "display_name": "Process received network bytes" if field=="net.rx.bytes" else "Process sent network bytes",
            "value": value,
            "unit": "bytes",
            "scope": "process",
            "pid": self.pid,
            "source": "synthetic_fixture" if self.provenance == "synthetic"
                      else "pymobiledevice3.network_statistics." + field,
            "source_version": self.source_version,
            "statistic": "cumulative_counter",
            "availability": availability,
            "quality": "synthetic" if self.provenance == "synthetic" and value is not None else quality,
            "semantic_status": "synthetic_only" if self.provenance == "synthetic"
                               else "source_defined_unverified",
            "window": {"value": None, "unit": "s",
                       "reason": "Cumulative counter snapshot; no bytes/s rate is derived"},
            "continuity": continuity,
            "previous_value": previous if value is not None else None,
            "native_field": field,
            "native_python_type": type_name(native),
            "native_value": _encode_network_native(native, sequence_types=self.sequence_types)[0],
            "reason": reason,
        }

    def _observation(self, record, event_seq, observed, reference):
        metrics = {key: self._counter_metric(record, field, key) for field, key in COUNTER_FIELDS}
        return {
            "format": OBSERVATION_FORMAT,
            "event_seq": event_seq,
            "observation_seq": self._observations,
            "provenance": self.provenance,
            "pid": self.pid,
            "target_context": self.target_context,
            "identity_status": "mapping_key_and_record_pid_match",
            "identity_evidence_only": True,
            "host_observed_monotonic_ns": observed,
            "raw_evidence_ref": reference,
            "native_time": _native_time(record),
            "native_record": _encode_network_native(record, sequence_types=self.sequence_types)[0],
            "source_deltas": _source_deltas(record),
            "metrics": metrics,
        }

    async def _emit(self, observation):
        _encoded_size(observation, self.max_event_bytes, "observation")
        try:
            ack = await self._call(self._emitter, observation, "emit")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if isinstance(exc, TransportError):
                exc.evidence = {**(exc.evidence or {}), "event_seq": observation["event_seq"], "stage": "emit"}
                raise
            raise TransportError("emit_failed", "Network observation emitter failed",
                                 evidence={"event_seq": observation["event_seq"],
                                           "error_type": type(exc).__name__}) from exc
        if not isinstance(ack, dict) or ack.get("durable") is not True:
            raise TransportError("emit_failed", "Network emitter requires durable=True; accepted alone is insufficient",
                                 evidence={"event_seq": observation["event_seq"]})
        self._observations += 1

    async def run(self, emit, stop_event):
        """Persist each complete response, then deliver exact-PID observations one at a time."""
        if self.network is None or self._exit_started:
            raise RuntimeError("NetworkSource.run must be called inside its active async context")
        if not callable(emit) or not callable(getattr(stop_event, "is_set", None)):
            raise TypeError("emit must be callable and stop_event must provide is_set()")
        self._emitter = emit
        self._stop_event = stop_event
        iterator = self.network.__aiter__()
        primary = None
        try:
            if not self._warmup_recorded:
                warmup = getattr(self.network, "warmup_sample", _MISSING)
                if warmup is _MISSING:
                    await self._record(None, "warmup_unavailable",
                                       "Injected factory did not expose the SDK warmup response")
                else:
                    self._responses_seen += 1
                    self._warmup_events += 1
                    await self._record(warmup, "warming_up",
                                       "SDK discarded stale-client warmup response; retained only as evidence")
                self._warmup_recorded = True
            while self._observations < self.max_observations:
                if stop_event.is_set():
                    return self._summary("cancelled", "stop_requested")
                if self._raw_events >= self.max_events:
                    raise TransportError("budget_exceeded",
                                         "Network raw response budget reached before observation limit",
                                         evidence={"event_limit": self.max_events})
                try:
                    raw = await self._bounded(anext(iterator), "read")
                except StopAsyncIteration as exc:
                    raise TransportError("service_unavailable",
                                         "Network source closed before the observation limit",
                                         evidence={"termination_category": "source_closed",
                                                   "observations": self._observations}) from exc
                self._responses_seen += 1
                record, disposition, reason = self._target_record(raw)
                event_seq, observed, reference = await self._record(raw, disposition, reason)
                if record is None:
                    continue
                observation = self._observation(record, event_seq, observed, reference)
                await self._emit(observation)
            return self._summary("complete", "observation_limit")
        except asyncio.CancelledError as exc:
            if stop_event.is_set():
                if any(item.get("status")=="failed" for item in self.cleanup):
                    raise TransportError("cleanup_failed","Network cancellation left unsettled tasks",evidence={"cleanup":list(self.cleanup)}) from exc
                return self._summary("cancelled", "stop_requested")
            primary=exc
            self._summary("cancelled", "external_cancellation")
            raise
        except BaseException as exc:
            primary = exc
            self._summary("failed", "error")
            raise
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                try:
                    await self._cleanup_call(close())
                except BaseException as exc:
                    cleanup = TransportError("cleanup_failed",
                                             "Network iterator close failed or exceeded its deadline",
                                             evidence={"action": "iterator_close",
                                                       "error_type": type(exc).__name__,
                                                       "remote_cleanup": "unknown"})
                    self.cleanup.append({"action": "iterator_close", "status": "failed",
                                         "error_type": type(exc).__name__})
                    if primary is None:
                        self._summary("failed", "cleanup_failed")
                        raise cleanup from exc
                    _attach_cleanup(primary, cleanup)

    async def __aenter__(self):
        if self.network is not None or self._exit_started:
            raise RuntimeError("NetworkSource is single-use")
        self._deadline = time.monotonic() + self.max_duration_s
        try:
            self.network = self.factory(self.dvt, [self.pid], self.interval_ms)
            await self._bounded(self.network.__aenter__(), "enter")
            return self
        except BaseException as primary:
            try:
                await self._close(type(primary), primary, primary.__traceback__)
            except TransportError as cleanup:
                _attach_cleanup(primary, cleanup)
            raise

    async def _close(self, exc_type, exc, tb):
        if self._exit_started:
            return
        self._exit_started = True
        if self.network is None:
            return
        record = {"action": "network_exit", "status": "local_call_returned"}
        try:
            await self._cleanup_call(self.network.__aexit__(exc_type, exc, tb))
        except BaseException as error:
            record.update(status="failed", error_type=type(error).__name__, error=str(error)[:1024])
            self.cleanup.append(record)
            if self.last_summary is not None:
                self.last_summary["cleanup"] = list(self.cleanup)
            raise TransportError("cleanup_failed",
                                 "Network stop failed or exceeded its deadline; remote cleanup unknown",
                                 evidence={"cleanup": list(self.cleanup), "remote_cleanup": "unknown"}) from error
        self.cleanup.append(record)
        if self.last_summary is not None:
            self.last_summary["cleanup"] = list(self.cleanup)

    async def __aexit__(self, exc_type, exc, tb):
        try:
            await self._close(exc_type, exc, tb)
        except TransportError as cleanup:
            if exc is not None:
                _attach_cleanup(exc, cleanup)
                return False
            raise
        return False
