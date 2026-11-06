"""Bounded Graphics source over a caller-owned DVT provider.

The source owns only the Graphics object it creates. It never closes the parent
DVT provider, USB connection or tunnel, and it never calls Graphics.fps(),
which would compete for the same event queue as direct iteration.
"""
import asyncio
import inspect
import json
import math
import sys
import time

from .native_packets import encode_native, type_name
from .transport import TransportError

OBSERVATION_FORMAT = "perfcollectios-graphics-observation-v1"
EVIDENCE_FORMAT = "perfcollectios-graphics-evidence-v1"
FPS_FIELD = "CoreAnimationFramesPerSecond"
GPU_FIELDS = (
    ("Device Utilization %", "gpu.device_utilization", "Device GPU utilization candidate"),
    ("Renderer Utilization %", "gpu.renderer_utilization", "Renderer GPU utilization candidate"),
    ("Tiler Utilization %", "gpu.tiler_utilization", "Tiler GPU utilization candidate"),
)
NATIVE_TIME_FIELDS = ("time", "timestamp", "StartMachAbsTime", "EndMachAbsTime")


def _default_factory(dvt):
    from pymobiledevice3.services.dvt.instruments.graphics import Graphics
    return Graphics(dvt)


def _valid_number(value):
    try: return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError: return False


def _native_scalar(value):
    if value is None or type(value) is bool:
        return value
    if type(value) is int:
        return value if -(2 ** 64) <= value < 2 ** 64 else None
    if type(value) is float:
        return value if math.isfinite(value) else {"$type": "nonfinite_float", "value": str(value)}
    if type(value) is str:
        return value if len(value) <= 256 else None
    return None


def _field_state(raw, field, *, warmup=False):
    if warmup:
        return None, "temporarily_unavailable", "missing", "First Graphics dictionary event is an incomplete FPS window per the pinned SDK"
    if field not in raw:
        return None, "unsupported", "missing", "Native Graphics event has no " + field
    value = raw[field]
    if value is None:
        return None, "temporarily_unavailable", "missing", "Native Graphics field is null: " + field
    if not _valid_number(value):
        return None, "unknown", "missing", "Native Graphics value is negative, non-finite, or non-numeric: " + field
    return value, "supported", "unverified", "Raw numeric observation; accuracy and exact native window are unverified"


def _metric_common(field, provenance, source_version, statistic, window):
    return {
        "source": "synthetic_fixture" if provenance == "synthetic" else "pymobiledevice3.graphics." + field,
        "source_version": source_version,
        "statistic": statistic,
        "window": window,
        "native_field": field,
        "native_python_type": None,
        "native_value": None,
    }


def _fps_metric(raw, *, warmup, provenance, source_version):
    value, availability, quality, reason = _field_state(raw, FPS_FIELD, warmup=warmup)
    window_reason = ("First event does not cover a complete FPS window" if warmup else
                     "Pinned SDK describes later samples as about one second; exact native window is not reported")
    metric = _metric_common(FPS_FIELD, provenance, source_version, "source_window_average",
                            {"value": None, "unit": "s", "reason": window_reason})
    native = raw.get(FPS_FIELD)
    metric.update(
        value=value,
        display_name="Core Animation FPS (whole display)",
        unit="fps",
        scope="display",
        availability=availability,
        semantic_status="synthetic_only" if provenance == "synthetic" else "source_defined_unverified",
        quality="synthetic" if provenance == "synthetic" and value is not None else quality,
        reason=reason,
        native_python_type=type_name(native),
        native_value=_native_scalar(native),
        attribution="Whole display; not a process or mini-program FPS",
    )
    return metric


def _gpu_metrics(raw, *, provenance, source_version):
    results = {}
    for field, key, label in GPU_FIELDS:
        value, availability, quality, reason = _field_state(raw, field)
        if availability == "supported":
            availability = "unknown"
            reason = "Candidate field name only; pinned SDK provides no unit, accuracy, or exact scope contract"
        native = raw.get(field)
        metric = _metric_common(field, provenance, source_version, "source_gauge_unverified",
                                {"value": None, "unit": "s", "reason": "Native GPU sampling window is unverified"})
        metric.update(
            value=value,
            display_name=label,
            unit="unknown",
            scope="device",
            availability=availability,
            semantic_status="candidate_unverified",
            quality=quality,
            reason=reason,
            native_python_type=type_name(native),
            native_value=_native_scalar(native),
            attribution="Device/graphics-engine candidate only; not process-attributed; exact engine scope unverified",
        )
        results[key] = metric
    return results


def _native_time(raw):
    fields = {}
    for field in NATIVE_TIME_FIELDS:
        if field in raw:
            value = raw[field]
            fields[field] = {"value": _native_scalar(value), "native_python_type": type_name(value),
                             "unit": "unknown", "clock_domain": "unknown"}
    return {
        "fields": fields,
        "status": "raw_candidate_unverified" if fields else "not_reported",
        "reason": ("Raw candidate fields retained without host-clock alignment or inferred units" if fields else
                   "No reviewed native time field in this Graphics event"),
    }


def graphics_observation(raw, event_seq, host_observed_monotonic_ns, raw_evidence_ref, *, warmup,
                         provenance="device_capture", source_version="pymobiledevice3/11.32.0"):
    if not isinstance(raw, dict):
        raise TypeError("A Graphics metric observation requires a dictionary event")
    metrics = {"fps": _fps_metric(raw, warmup=warmup, provenance=provenance, source_version=source_version)}
    metrics.update(_gpu_metrics(raw, provenance=provenance, source_version=source_version))
    return {
        "format": OBSERVATION_FORMAT,
        "event_seq": event_seq,
        "provenance": provenance,
        "event_disposition": "warming_up" if warmup else "observed",
        "host_observed_monotonic_ns": host_observed_monotonic_ns,
        "raw_evidence_ref": raw_evidence_ref,
        "native_time": _native_time(raw),
        "metrics": metrics,
    }


def _validate_limits(max_events, max_evidence_bytes, max_duration_s, stop_timeout_s):
    if type(max_events) is not int or not 1 <= max_events <= 1024:
        raise ValueError("max_events must be an integer in 1..1024")
    if type(max_evidence_bytes) is not int or not 1 <= max_evidence_bytes <= 64 * 1024 * 1024:
        raise ValueError("max_evidence_bytes must be an integer in 1..67108864")
    for name, value, upper in (("max_duration_s", max_duration_s, 3600),
                               ("stop_timeout_s", stop_timeout_s, 30)):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
            raise ValueError(name + " must be finite and in (0, " + str(upper) + "]")


def _attach_cleanup(primary, cleanup):
    evidence = {"graphics_cleanup": cleanup.evidence}
    if isinstance(primary, TransportError):
        primary.evidence = {**(primary.evidence or {}), **evidence}
    else:
        primary.graphics_cleanup_evidence = evidence


class GraphicsSource:
    """One bounded Graphics channel on an existing, caller-owned DVT provider."""

    def __init__(self, dvt, evidence_sink, *, factory=None, provenance="device_capture",
                 source_version="pymobiledevice3/11.32.0", clock=time.monotonic_ns,
                 max_events=16, max_evidence_bytes=4 * 1024 * 1024,
                 max_duration_s=10, stop_timeout_s=2, stop_event=None, sequence_types=(list,tuple),delivery_reserve_s=0):
        if not callable(evidence_sink):
            raise TypeError("evidence_sink must be callable")
        if not isinstance(provenance, str) or not provenance:
            raise ValueError("provenance must be a non-empty string")
        if not isinstance(source_version, str) or not source_version:
            raise ValueError("source_version must be a non-empty string")
        if not callable(clock):
            raise TypeError("clock must be callable")
        _validate_limits(max_events, max_evidence_bytes, max_duration_s, stop_timeout_s)
        if type(delivery_reserve_s) not in (int,float) or not math.isfinite(delivery_reserve_s) or not 0<=delivery_reserve_s<max_duration_s:
            raise ValueError("delivery_reserve_s must be finite, nonnegative and below duration")
        self.delivery_reserve_s=delivery_reserve_s
        self.dvt = dvt
        self.evidence_sink = evidence_sink
        self.factory = factory or _default_factory
        self.provenance = provenance
        self.source_version = source_version
        self.clock = clock
        self.max_events = max_events
        self.max_evidence_bytes = max_evidence_bytes
        self.max_duration_s = max_duration_s
        self.stop_timeout_s = stop_timeout_s
        self.graphics = None
        self.cleanup = []
        self.last_summary = None
        self._exit_started = False
        self._raw_events = 0
        self._observations = 0
        self._warmup_events = 0
        self._ignored_events = 0
        self._evidence_bytes = 0
        self._valid_fps=0
        self._deadline = None
        self._stop_event = stop_event
        self.sequence_types=sequence_types

    def _now(self):
        value = self.clock()
        if type(value) is not int or value < 0:
            raise TransportError("protocol_error", "Injected clock must return a non-negative integer nanosecond value")
        return value

    def _summary(self, status, trigger):
        summary = {"status": status, "termination_trigger": trigger,
                   "raw_events": self._raw_events, "observations": self._observations,
                   "warmup_events": self._warmup_events, "ignored_non_mapping_events": self._ignored_events,
                   "evidence_bytes": self._evidence_bytes, "event_limit": self.max_events,
                   "evidence_byte_limit": self.max_evidence_bytes, "duration_limit_s": self.max_duration_s,
                   "valid_fps_observations":self._valid_fps,
                   "cleanup": list(self.cleanup)}
        self.last_summary = summary
        return summary

    async def _bounded(self, awaitable, stage):
        pending=asyncio.ensure_future(awaitable)
        async def stopped():
            while self._stop_event is None or not self._stop_event.is_set(): await asyncio.sleep(.01)
        watcher=asyncio.create_task(stopped())
        try:
            remaining=max(0,self._deadline-time.monotonic())
            done,_=await asyncio.wait((pending,watcher),timeout=remaining,return_when=asyncio.FIRST_COMPLETED)
            if pending in done: return pending.result()
            if watcher in done: raise asyncio.CancelledError()
            raise TransportError("timeout","Graphics total deadline exceeded during "+stage,
                evidence={"stage":stage,"termination_category":"duration_limit" if stage=="read" else "callback_timeout"})
        finally:
            await self._cancel_pending(pending,watcher)

    async def _cancel_pending(self,*tasks):
        # Cancellation is a request, not a deadline. Do not wait forever for an
        # SDK/callback coroutine that suppresses it. The owning worker process
        # remains the final reap boundary for unsettled third-party tasks.
        primary=sys.exc_info()[1]
        for task in tasks:
            if not task.done(): task.cancel()
        _,unfinished=await asyncio.wait(tasks,timeout=self.stop_timeout_s)
        for task in tasks:
            if task.done() and not task.cancelled(): task.exception()
        if unfinished:
            for task in unfinished:
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            record={"action":"cancel_tasks","status":"failed","unsettled_tasks":len(unfinished)}
            self.cleanup.append(record)
            cleanup=TransportError("cleanup_failed","Graphics task did not settle after cancellation",
                evidence={"cleanup":list(self.cleanup),"remote_cleanup":"unknown"})
            if primary is not None: _attach_cleanup(primary,cleanup)
            else: raise cleanup

    async def _cleanup_call(self,awaitable):
        pending=asyncio.ensure_future(awaitable)
        try:
            done,_=await asyncio.wait((pending,),timeout=self.stop_timeout_s)
            if pending not in done: raise TimeoutError("Graphics cleanup deadline exceeded")
            return pending.result()
        finally:
            await self._cancel_pending(pending)

    async def _call(self, callback, value, stage):
        # Synchronous callbacks must return promptly. Blocking Python cannot be
        # preempted safely; production callbacks are local bounded writes only.
        result = callback(value)
        if inspect.isawaitable(result):
            result = await self._bounded(result,stage)
        if time.monotonic()>=self._deadline:
            raise TransportError("timeout","Synchronous Graphics callback exceeded total deadline",evidence={"stage":stage,"termination_category":"callback_timeout"})
        return result

    async def _record(self, raw, *, disposition):
        event_seq = self._raw_events
        observed = self._now()
        encoded_raw, omissions = encode_native(raw,sequence_types=self.sequence_types)
        record = {"format": EVIDENCE_FORMAT, "event_seq": event_seq,
                  "host_observed_monotonic_ns": observed, "native_python_type": type_name(raw),
                  "disposition": disposition, "raw_event": encoded_raw,
                  "encoding": "native-packets-tagging-v1", "encoding_omissions": omissions,
                  "evidence_scope": "SDK-decoded event; not original DTX wire bytes"}
        try:
            encoded = json.dumps(record, ensure_ascii=False, allow_nan=False,
                                 sort_keys=True, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise TransportError("protocol_error", "Graphics evidence is not strict UTF-8 JSON",
                                 evidence={"event_seq": event_seq}) from exc
        if self._evidence_bytes + len(encoded) > self.max_evidence_bytes:
            raise TransportError("budget_exceeded", "Graphics evidence byte budget exceeded; event not truncated",
                                 evidence={"event_seq": event_seq, "event_bytes": len(encoded),
                                           "evidence_bytes": self._evidence_bytes,
                                           "evidence_byte_limit": self.max_evidence_bytes})
        try:
            ack = await self._call(self.evidence_sink, record,"evidence_sink")
            if not isinstance(ack,dict) or ack.get("durable") is not True or not isinstance(ack.get("reference"),dict) or not ack["reference"]:
                raise TransportError("evidence_failed","Graphics evidence sink requires durable=True and a nonempty reference")
            reference=ack["reference"]
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if isinstance(exc, TransportError):
                exc.evidence = {**(exc.evidence or {}), "event_seq": event_seq, "stage": "evidence_sink"}
                raise
            raise TransportError("evidence_failed", "Graphics evidence receiver failed; observation not delivered",
                                 evidence={"event_seq": event_seq, "error_type": type(exc).__name__}) from exc
        self._raw_events += 1
        self._evidence_bytes += len(encoded)
        if omissions: raise TransportError("protocol_error","Graphics event contains unsupported/redacted native values; raw descriptor retained")
        return event_seq, observed, reference

    async def _next(self, iterator, watcher, stop_event, deadline):
        pending = asyncio.create_task(anext(iterator))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pending.cancel()
            await self._cancel_pending(pending)
            raise TransportError("timeout", "Graphics source total duration limit reached",
                                 evidence={"termination_category": "duration_limit",
                                           "raw_events": self._raw_events})
        try:
            done, _ = await asyncio.wait({pending, watcher}, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if pending in done and time.monotonic()<deadline:
                try:
                    return False, pending.result()
                except StopAsyncIteration as exc:
                    raise TransportError("service_unavailable", "Graphics source closed before the configured event limit",
                                         evidence={"termination_category": "source_closed",
                                                   "raw_events": self._raw_events}) from exc
            pending.cancel()
            if watcher in done and stop_event.is_set():
                return True, None
            raise TransportError("timeout", "Graphics source total duration limit reached",
                                 evidence={"termination_category": "duration_limit",
                                           "raw_events": self._raw_events,"stage":"read"})
        finally:
            if not pending.done():
                pending.cancel()
                await self._cancel_pending(pending)

    async def run(self, emit, stop_event):
        """Deliver each dictionary event immediately; return a bounded terminal summary."""
        if self.graphics is None or self._exit_started:
            raise RuntimeError("GraphicsSource.run must be called inside its active async context")
        if not callable(emit) or not callable(getattr(stop_event, "is_set", None)):
            raise TypeError("emit must be callable and stop_event must provide is_set()")
        iterator = self.graphics.__aiter__()
        deadline = self._deadline-self.delivery_reserve_s
        self._stop_event=stop_event

        async def watch_stop():
            while not stop_event.is_set():
                await asyncio.sleep(.01)

        watcher = asyncio.create_task(watch_stop())
        primary=None
        try:
            while self._raw_events < self.max_events:
                if stop_event.is_set():
                    return self._summary("cancelled", "stop_requested")
                stopped, raw = await self._next(iterator, watcher, stop_event, deadline)
                if stopped:
                    return self._summary("cancelled", "stop_requested")
                payload=raw
                selector=None
                if (type(raw) is tuple and len(raw)==2 and isinstance(raw[0],str) and len(raw[0])<=256
                    and isinstance(raw[1],list) and len(raw[1])==1 and isinstance(raw[1][0],dict)):
                    selector=raw[0]; payload=raw[1][0]
                if not isinstance(payload, dict):
                    await self._record(raw, disposition="ignored_non_mapping")
                    self._ignored_events += 1
                    continue
                warmup = self._warmup_events == 0 and self._observations == 0
                disposition = "warming_up" if warmup else "observed"
                event_seq, observed, reference = await self._record(raw, disposition=disposition)
                if warmup:
                    self._warmup_events += 1
                observation = graphics_observation(payload, event_seq, observed, reference, warmup=warmup,
                                                   provenance=self.provenance, source_version=self.source_version)
                if selector is not None: observation["sdk_dispatch_selector"]=selector
                ack=await self._call(emit, observation,"emit")
                if not isinstance(ack,dict) or ack.get("durable") is not True:
                    raise TransportError("emit_failed","Graphics emitter requires durable=True")
                self._observations += 1
                if observation["metrics"]["fps"]["value"] is not None: self._valid_fps+=1
            return self._summary("complete", "event_limit")
        except BaseException as exc:
            primary=exc
            self._summary("cancelled" if isinstance(exc,asyncio.CancelledError) else "failed","error")
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            close = getattr(iterator, "aclose", None)
            if close is not None:
                try:
                    await self._cleanup_call(close())
                except BaseException as exc:
                    cleanup = TransportError("cleanup_failed", "Graphics iterator close failed or exceeded its deadline",
                                             evidence={"action": "iterator_close", "error_type": type(exc).__name__,
                                                       "remote_cleanup": "unknown"})
                    self.cleanup.append({"action":"iterator_close","status":"failed","error_type":type(exc).__name__})
                    if primary is None:
                        self._summary("failed","cleanup_failed")
                        raise cleanup from exc
                    _attach_cleanup(primary, cleanup)

    async def __aenter__(self):
        if self.graphics is not None or self._exit_started:
            raise RuntimeError("GraphicsSource is single-use")
        self.graphics = self.factory(self.dvt)
        self._deadline=time.monotonic()+self.max_duration_s
        try:
            await self._bounded(self.graphics.__aenter__(),"enter")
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
        if self.graphics is None:
            return
        record = {"action": "graphics_exit", "status": "local_call_returned"}
        try:
            await self._cleanup_call(self.graphics.__aexit__(exc_type, exc, tb))
        except BaseException as error:
            record.update(status="failed", error_type=type(error).__name__, error=str(error)[:1024])
            self.cleanup.append(record)
            if self.last_summary is not None:
                self.last_summary["cleanup"] = list(self.cleanup)
            raise TransportError("cleanup_failed", "Graphics stop failed or exceeded its deadline; remote cleanup unknown",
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
