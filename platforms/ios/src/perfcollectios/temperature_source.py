"""Read-only, unit-gated battery temperature observations."""
import asyncio
import datetime
import inspect
import json
import math
import sys
import time

from .native_packets import encode_native, type_name
from .transport import TransportError

OBSERVATION_FORMAT = "perfcollectios-temperature-observation-v1"
EVIDENCE_FORMAT = "perfcollectios-temperature-evidence-v1"
SOURCE_VERSION = "pymobiledevice3/11.32.0"
RECOVERY_BACKOFF_S = (2, 4, 8)
IOPM_TEMPERATURE_CONTRACT = "ios_iopm_power_source_root_temperature_centidegrees_v1"
METADATA_KEYS = {
    "temperatureunit", "temperatureunits", "nativeunit", "unit", "units",
    "sensor", "sensorname", "location", "description", "ioregistryentryname",
}
UNIT_CONVERSIONS = {
    "c": (1.0, 0.0, "native_value"),
    "degc": (1.0, 0.0, "native_value"),
    "celsius": (1.0, 0.0, "native_value"),
    "degreecelsius": (1.0, 0.0, "native_value"),
    "degreescelsius": (1.0, 0.0, "native_value"),
    "k": (1.0, -273.15, "native_value - 273.15"),
    "kelvin": (1.0, -273.15, "native_value - 273.15"),
    "millicelsius": (0.001, 0.0, "native_value * 0.001"),
    "millidegreecelsius": (0.001, 0.0, "native_value * 0.001"),
    "millidegreescelsius": (0.001, 0.0, "native_value * 0.001"),
}
_MISSING = object()
# This is an exact field contract, not a substring or an IORegistry-container inference.
# Real device field availability, units and accuracy remain unverified.
BATTERY_TEMPERATURE_FIELDS = frozenset({"BatteryTemperature"})


def _default_factory(lockdown):
    from pymobiledevice3.services.diagnostics import DiagnosticsService
    return DiagnosticsService(lockdown)


def _encode_temperature_native(value, *, max_nodes=4096):
    nodes = 0
    omissions = []

    def encode(item, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes or depth > 24:
            raise TransportError("budget_exceeded", "Temperature evidence node/depth budget exceeded")
        if type(item) is datetime.datetime:
            aware = item.tzinfo is not None and item.utcoffset() is not None
            return {
                "$type": "datetime",
                "python_type": type_name(item),
                "isoformat": item.isoformat(),
                "timezone_status": "offset_aware" if aware else "naive_not_assumed_utc",
                "utc_isoformat": item.astimezone(datetime.timezone.utc).isoformat() if aware else None,
            }
        if type(item) is dict:
            if len(item) > max_nodes:
                raise TransportError("budget_exceeded", "Temperature evidence mapping exceeds node budget")
            return {"$type": "dict", "items": [[encode(key, depth + 1), encode(val, depth + 1)]
                                               for key, val in item.items()]}
        if type(item) in (list, tuple):
            if len(item) > max_nodes:
                raise TransportError("budget_exceeded", "Temperature evidence sequence exceeds node budget")
            values = list.__iter__(item) if isinstance(item, list) else tuple.__iter__(item)
            result = [encode(v, depth + 1) for v in values]
            if type(item) is list:
                return result
            if type(item) is tuple:
                return {"$type": "tuple", "items": result}
            return {"$type": "list_subclass", "python_type": type_name(item), "items": result}
        encoded, scalar_omissions = encode_native(item, max_nodes=max_nodes)
        omissions.extend(scalar_omissions)
        return encoded

    return encode(value), omissions


def _encoded_size(value, limit, stage):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False,
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise TransportError("protocol_error", "Temperature " + stage + " is not strict UTF-8 JSON") from exc
    if len(encoded) > limit:
        raise TransportError("budget_exceeded", "Temperature " + stage + " exceeds the single-response limit",
                             evidence={"stage": stage, "response_bytes": len(encoded),
                                       "response_byte_limit": limit})
    return encoded


def _normalized_unit(value):
    if type(value) is not str:
        return None
    return "".join(character for character in value.lower() if character.isalnum())


def _select_response(raw):
    selected = []
    candidates = []
    omissions = []
    nodes = 0
    returned_fields = 0

    def add(path, value):
        nonlocal omissions
        encoded, field_omissions = _encode_temperature_native(value)
        omissions.extend(field_omissions)
        selected.append({"path": list(path), "native_python_type": type_name(value), "value": encoded})

    def walk(item, path):
        nonlocal nodes, returned_fields
        nodes += 1
        if nodes > 4096 or len(path) > 24:
            raise TransportError("budget_exceeded", "Diagnostics response traversal budget exceeded")
        if type(item) is dict:
            returned_fields += len(item)
            temperature_keys = [key for key in item if type(key) is str and "temperature" in key.lower()
                                and key.lower() not in METADATA_KEYS
                                and not key.lower().endswith(("temperatureunit", "temperatureunits"))]
            for key, value in item.items():
                field_path = path + [key]
                if key in temperature_keys or (temperature_keys and type(key) is str
                                               and (key.lower() in METADATA_KEYS
                                                    or key.lower().endswith(("temperatureunit", "temperatureunits")))):
                    add(field_path, value)
                if key in temperature_keys:
                    unit_path = _MISSING
                    unit_value = _MISSING
                    for unit_key in (key + "Unit", key + "Units", "TemperatureUnit", "TemperatureUnits",
                                     "NativeUnit", "Unit", "Units"):
                        if unit_key in item:
                            unit_path = field_path[:-1] + [unit_key]
                            unit_value = item[unit_key]
                            break
                    sensor = {key: item[key] for key in item
                              if type(key) is str and key.lower() in {"sensor", "sensorname", "location",
                                                                     "ioregistryentryname"}}
                    candidates.append({"path": field_path, "value": value,
                                       "unit_path": unit_path, "unit_value": unit_value,
                                       "sensor": sensor,
                                       "battery_field": key in BATTERY_TEMPERATURE_FIELDS})
                if type(value) in (dict, list, tuple):
                    walk(value, field_path)
        elif type(item) in (list, tuple):
            returned_fields += len(item)
            for index, value in enumerate(item):
                walk(value, path + [index])

    walk(raw, [])
    return selected, candidates, omissions, returned_fields


def _validate_duration(name, value, upper):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
        raise ValueError(name + " must be finite and in (0, " + str(upper) + "]")


def _attach_cleanup(primary, cleanup):
    evidence = {"temperature_cleanup": cleanup.evidence}
    if isinstance(primary, TransportError):
        primary.evidence = {**(primary.evidence or {}), **evidence}
    else:
        primary.temperature_cleanup_evidence = evidence


class TemperatureSource:
    """Own one Diagnostics service at a time; provider lifetime belongs to the caller."""

    def __init__(self, lockdown, evidence_sink, *, factory=None,
                 provenance="device_capture", source_version=SOURCE_VERSION,
                 clock=time.monotonic_ns, interval_s=10, max_points=5,
                 max_response_bytes=128 * 1024, max_evidence_bytes=512 * 1024,
                 max_duration_s=60, stage_timeout_s=4, stop_timeout_s=2,
                 use_iopm_temperature_contract=False, reconnect_provider=None):
        if not callable(evidence_sink):
            raise TypeError("evidence_sink must be callable")
        if not isinstance(provenance, str) or not provenance:
            raise ValueError("provenance must be a non-empty string")
        if not isinstance(source_version, str) or not source_version:
            raise ValueError("source_version must be a non-empty string")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if type(use_iopm_temperature_contract) is not bool:
            raise TypeError("Temperature contract option must be boolean")
        _validate_duration("interval_s", interval_s, 60)
        if type(max_points) is not int or not 1 <= max_points <= 4320:
            raise ValueError("max_points must be an integer in 1..4320")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= 1024 * 1024:
            raise ValueError("max_response_bytes must be an integer in 1024..1048576")
        if type(max_evidence_bytes) is not int \
                or not max_response_bytes <= max_evidence_bytes <= 16 * 1024 * 1024:
            raise ValueError("max_evidence_bytes must be between max_response_bytes and 16777216")
        _validate_duration("max_duration_s", max_duration_s, 13 * 3600)
        _validate_duration("stage_timeout_s", stage_timeout_s, 60)
        _validate_duration("stop_timeout_s", stop_timeout_s, 30)
        if reconnect_provider is not None and not callable(reconnect_provider):
            raise TypeError("Temperature provider reconnect must be callable")
        self.lockdown = lockdown
        self.reconnect_provider = reconnect_provider
        self.recovery = {"transient_failures": 0, "channel_reopens": 0,
                         "provider_reopens": 0, "recovered_reads": 0}
        self.evidence_sink = evidence_sink
        self.factory = factory or _default_factory
        self.provenance = provenance
        self.source_version = source_version
        self.use_iopm_temperature_contract = use_iopm_temperature_contract
        self.clock = clock
        self.interval_s = interval_s
        self.max_points = max_points
        self.max_response_bytes = max_response_bytes
        self.max_evidence_bytes = max_evidence_bytes
        self.max_duration_s = max_duration_s
        self.stage_timeout_s = stage_timeout_s
        self.stop_timeout_s = stop_timeout_s
        self.diagnostics = None
        self.cleanup = []
        self.last_summary = None
        self._deadline = None
        self._stop_event = None
        self._exit_started = False
        self._responses = 0
        self._points = 0
        self._candidate_fields = 0
        self._displayable_points = 0
        self._evidence_bytes = 0

    def _now(self):
        value = self.clock()
        if type(value) is not int or value < 0:
            raise TransportError("protocol_error", "Injected clock must return non-negative integer nanoseconds")
        return value

    def _summary(self, status, trigger):
        summary = {
            "status": status,
            "termination_trigger": trigger,
            "responses": self._responses,
            "points": self._points,
            "candidate_fields": self._candidate_fields,
            "displayable_points": self._displayable_points,
            "evidence_bytes": self._evidence_bytes,
            "point_limit": self.max_points,
            "evidence_byte_limit": self.max_evidence_bytes,
            "duration_limit_s": self.max_duration_s,
            "cleanup": list(self.cleanup),
        }
        if self.recovery["transient_failures"]:
            summary["recovery"] = dict(self.recovery)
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
            self._record_cleanup({"action": "cancel_tasks", "status": "failed",
                                  "unsettled_tasks": len(unfinished)})
            cleanup = TransportError("cleanup_failed", "Temperature task did not settle after cancellation",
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
                if isinstance(self._stop_event, asyncio.Event):
                    await self._stop_event.wait()
                    return
                while not self._stop_event.is_set():
                    await asyncio.sleep(.01)
            watcher = asyncio.create_task(watch_stop())
        waiting = (pending, watcher) if watcher is not None else (pending,)
        remaining = max(0, self._deadline - time.monotonic())
        if stage != "interval":
            remaining = min(self.stage_timeout_s, remaining)
        try:
            done, _ = await asyncio.wait(waiting, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if pending in done:
                return pending.result()
            if watcher in done and self._stop_event.is_set():
                raise asyncio.CancelledError()
            raise TransportError("timeout", "Temperature stage exceeded its bounded deadline: " + stage,
                                 evidence={"stage": stage, "termination_category": "stage_or_duration_limit"})
        finally:
            await self._cancel_tasks(pending, watcher)

    async def _cleanup_call(self, awaitable):
        pending = asyncio.ensure_future(awaitable)
        try:
            # Closing owns a fresh bounded allowance even after acquisition expires.
            # Cancellation settlement below has its own stop_timeout_s allowance.
            done, _ = await asyncio.wait((pending,), timeout=self.stop_timeout_s)
            if pending not in done:
                raise TimeoutError("Temperature cleanup deadline exceeded")
            return pending.result()
        finally:
            await self._cancel_tasks(pending)

    async def _call(self, callback, value, stage):
        result = callback(value)
        if inspect.isawaitable(result):
            result = await self._bounded(result, stage)
        if time.monotonic() >= self._deadline:
            raise TransportError("timeout", "Synchronous temperature callback exceeded the total deadline",
                                 evidence={"stage": stage, "termination_category": "callback_timeout"})
        return result

    async def _record(self, raw, selected, omissions, returned_fields):
        response_seq = self._responses
        observed = self._now()
        record = {
            "format": EVIDENCE_FORMAT,
            "response_seq": response_seq,
            "host_observed_monotonic_ns": observed,
            "provenance": self.provenance,
            "request": {"service": "DiagnosticsService", "method": "get_battery",
                        "ioregistry": {"ioclass": "IOPMPowerSource"}, "read_only": True},
            "response_type": type_name(raw),
            "returned_field_count": returned_fields,
            "selected_fields": selected,
            "selection": "Temperature-named fields and same-level unit/sensor metadata only; unrelated fields omitted",
            "encoding": "temperature-native-tagging-v1",
            "encoding_omissions": omissions,
            "evidence_scope": "Bounded necessary fields from SDK-decoded response; not a complete device dump",
        }
        encoded = _encoded_size(record, self.max_response_bytes, "evidence")
        if self._evidence_bytes + len(encoded) > self.max_evidence_bytes:
            raise TransportError("budget_exceeded", "Temperature total evidence byte budget exceeded",
                                 evidence={"response_seq": response_seq, "response_bytes": len(encoded),
                                           "evidence_bytes": self._evidence_bytes,
                                           "evidence_byte_limit": self.max_evidence_bytes})
        try:
            ack = await self._call(self.evidence_sink, record, "evidence_sink")
            if not isinstance(ack, dict) or ack.get("durable") is not True \
                    or not isinstance(ack.get("reference"), dict) or not ack["reference"]:
                raise TransportError("evidence_failed",
                                     "Temperature evidence sink requires durable=True and a nonempty reference")
            reference = ack["reference"]
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if isinstance(exc, TransportError):
                exc.evidence = {**(exc.evidence or {}), "response_seq": response_seq, "stage": "evidence_sink"}
                raise
            raise TransportError("evidence_failed", "Temperature evidence receiver failed",
                                 evidence={"response_seq": response_seq,
                                           "error_type": type(exc).__name__}) from exc
        self._evidence_bytes += len(encoded)
        if omissions:
            raise TransportError("protocol_error",
                                 "Temperature evidence contains unsupported values; projection blocked")
        return response_seq, observed, reference

    def _candidate_diagnostic(self, candidate):
        value = candidate["value"]
        unit = candidate["unit_value"]
        native_unit = unit if type(unit) is str else None
        try:
            valid_number = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid_number = False
        conversion = UNIT_CONVERSIONS.get(_normalized_unit(unit))
        exact_iopm_path = self.use_iopm_temperature_contract and candidate["path"] == ["Temperature"]
        battery_field = candidate["battery_field"] or exact_iopm_path
        protocol_unit = exact_iopm_path and unit is _MISSING and type(value) is int
        if protocol_unit:
            conversion = (0.01, 0.0, "native_value / 100")
            native_unit = "centi_celsius"
        display_value = None
        formula = None
        if valid_number and conversion is not None:
            scale, offset, formula = conversion
            try:
                converted = value * scale + offset
                if math.isfinite(converted):
                    display_value = converted
            except OverflowError:
                pass
        if value is None:
            availability = "temporarily_unavailable"
            reason = "Temperature field is null; not replaced with zero"
        elif not valid_number:
            availability = "unknown"
            reason = "Temperature field is bool, non-numeric or non-finite; no Celsius value produced"
        elif conversion is None:
            availability = "unverified"
            reason = "Temperature-like name alone does not prove its native unit"
        elif display_value is None:
            availability = "unknown"
            reason = "Explicit-unit conversion produced a non-finite value"
        else:
            availability = "supported"
            reason = ("IOPMPowerSource root Temperature is interpreted by the selected iOS protocol contract"
                      if protocol_unit else "Same-level response unit metadata explicitly defines the conversion")
        if not battery_field:
            display_value = None
            formula = None
            availability = "unknown_sensor"
            reason = "Field does not explicitly identify a battery sensor; IORegistry container is insufficient"
        return {
            "field_path": candidate["path"],
            "native_value": _encode_temperature_native(value)[0],
            "native_python_type": type_name(value),
            "native_unit": native_unit,
            "native_unit_status": "protocol_contract" if protocol_unit else ("explicit" if conversion is not None else "unknown"),
            "unit_contract": IOPM_TEMPERATURE_CONTRACT if protocol_unit else None,
            "unit_evidence_path": None if candidate["unit_path"] is _MISSING else candidate["unit_path"],
            "unit_evidence_value": None if unit is _MISSING else _encode_temperature_native(unit)[0],
            "sensor": _encode_temperature_native(candidate["sensor"])[0],
            "sensor_object": "IOPMPowerSource",
            "sensor_kind": "battery_power_source" if battery_field else "unknown_sensor",
            "sensor_evidence_path": candidate["path"] if battery_field else None,
            "sensor_semantic_status": "field_named_accuracy_unverified" if battery_field
                                      else "unknown_sensor",
            "availability": availability,
            "display_value_c": display_value,
            "conversion_formula": formula,
            "reason": reason,
        }

    def _observation(self, candidates, response_seq, observed, reference, raw):
        diagnostics = [self._candidate_diagnostic(candidate) for candidate in candidates]
        displayable = [item for item in diagnostics if item["display_value_c"] is not None]
        metrics = {}
        exact_iopm = (self.use_iopm_temperature_contract and len(displayable) == 1
                      and displayable[0]["field_path"] == ["Temperature"]
                      and sum(item["sensor_kind"] == "battery_power_source" for item in diagnostics) == 1)
        if len(displayable) == 1 and (len(diagnostics) == 1 or exact_iopm):
            item = displayable[0]
            metrics["temperature.battery_c"] = {
                "key": "temperature.battery_c",
                "value": item["display_value_c"],
                "native_value": item["native_value"],
                "native_unit": item["native_unit"],
                "display_unit": "c",
                "unit": "c",
                "scope": "device",
                "sensor": "battery_power_source/IOPMPowerSource",
                "source": "synthetic_fixture" if self.provenance == "synthetic"
                          else "pymobiledevice3.diagnostics.get_battery",
                "source_version": self.source_version,
                "statistic": "point_in_time_gauge",
                "availability": "supported",
                "quality": "synthetic" if self.provenance == "synthetic" else "unverified",
                "semantic_status": "synthetic_only" if self.provenance == "synthetic"
                                   else ("source_unit_contract_accuracy_unverified" if item["unit_contract"]
                                         else "source_unit_explicit_accuracy_unverified"),
                "conversion_formula": item["conversion_formula"],
                "unit_contract": item["unit_contract"],
                "unit_evidence_path": item["unit_evidence_path"],
                "window": {"value": None, "unit": "s",
                           "reason": "Read snapshot; native measurement window is not reported"},
                "field_path": item["field_path"],
                "reason": "Battery/power-source temperature only; not SoC, surface or process temperature",
            }
            availability = "supported"
            reason = item["reason"]
        elif len(displayable) > 1 or len(diagnostics) > 1:
            availability = "ambiguous"
            reason = "Multiple temperature candidates require explicit sensor selection; no arbitrary value chosen"
        elif diagnostics:
            availability = diagnostics[0]["availability"]
            reason = diagnostics[0]["reason"]
        else:
            availability = "temporarily_unavailable" if raw is None else "unsupported"
            reason = "Diagnostics response contains no selected temperature field"
        self._candidate_fields += len(candidates)
        return {
            "format": OBSERVATION_FORMAT,
            "response_seq": response_seq,
            "point_seq": self._points,
            "provenance": self.provenance,
            "host_observed_monotonic_ns": observed,
            "raw_evidence_ref": reference,
            "source": {"service": "DiagnosticsService", "method": "get_battery",
                       "sensor_object": "IOPMPowerSource"},
            "availability": availability,
            "reason": reason,
            "metrics": metrics,
            "diagnostics": diagnostics,
        }

    async def _emit(self, observation):
        _encoded_size(observation, self.max_response_bytes, "observation")
        try:
            ack = await self._call(self._emitter, observation, "emit")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if isinstance(exc, TransportError):
                exc.evidence = {**(exc.evidence or {}), "response_seq": observation["response_seq"],
                                "stage": "emit"}
                raise
            raise TransportError("emit_failed", "Temperature observation emitter failed",
                                 evidence={"response_seq": observation["response_seq"],
                                           "error_type": type(exc).__name__}) from exc
        if not isinstance(ack, dict) or ack.get("durable") is not True:
            raise TransportError("emit_failed", "Temperature emitter requires durable=True",
                                 evidence={"response_seq": observation["response_seq"]})
        self._points += 1
        if observation["metrics"]:
            self._displayable_points += 1

    def _record_cleanup(self, record):
        self.cleanup.append(record)
        del self.cleanup[:-16]
        if self.last_summary is not None:
            self.last_summary["cleanup"] = list(self.cleanup)

    def _retryable(self, error):
        if self.reconnect_provider is None or time.monotonic() >= self._deadline:
            return False
        if isinstance(error, TransportError):
            return error.code == "timeout" and not (error.evidence or {}).get("temperature_cleanup")
        return (not getattr(error, "temperature_cleanup_evidence", None) and
                (isinstance(error, (TimeoutError, ConnectionError)) or
                 any(cls.__name__ in {"ConnectionTerminatedError", "NotConnectedError"}
                     for cls in type(error).__mro__)))

    async def _open_diagnostics(self):
        self.diagnostics = self.factory(self.lockdown)
        await self._bounded(self.diagnostics.__aenter__(), "enter")

    async def _read_battery(self):
        try:
            return await self._bounded(self.diagnostics.get_battery(), "read")
        except Exception as exc:
            if not self._retryable(exc):
                raise
            failure = exc
        self.recovery["transient_failures"] += 1
        # Reopen the channel first. Rebuild the owned provider only if the
        # replacement channel fails too, with a bounded retry streak.
        for attempt, backoff in enumerate(RECOVERY_BACKOFF_S):
            if self._stop_event.is_set():
                raise asyncio.CancelledError()
            await self._close_diagnostics(type(failure), failure, failure.__traceback__)
            delay = max(self.interval_s, backoff)
            await self._bounded(asyncio.sleep(delay), "interval")
            if self._stop_event.is_set():
                raise asyncio.CancelledError()
            try:
                if attempt:
                    remaining = max(0, self._deadline - time.monotonic())
                    self.lockdown = await self.reconnect_provider(remaining)
                    if self._stop_event.is_set():
                        raise asyncio.CancelledError()
                    self.recovery["provider_reopens"] += 1
                await self._open_diagnostics()
                self.recovery["channel_reopens"] += 1
                if self._stop_event.is_set():
                    raise asyncio.CancelledError()
                raw = await self._bounded(self.diagnostics.get_battery(), "read")
            except Exception as exc:
                if not self._retryable(exc):
                    raise
                self.recovery["transient_failures"] += 1
                failure = exc
            else:
                self.recovery["recovered_reads"] += 1
                return raw
        raise failure

    async def run(self, emit, stop_event):
        """Read immediately, persist selected evidence, then ACK each observation before continuing."""
        if self.diagnostics is None or self._exit_started:
            raise RuntimeError("TemperatureSource.run must be called inside its active async context")
        if not callable(emit) or not callable(getattr(stop_event, "is_set", None)):
            raise TypeError("emit must be callable and stop_event must provide is_set()")
        self._emitter = emit
        self._stop_event = stop_event
        primary = None
        try:
            while self._points < self.max_points:
                if stop_event.is_set():
                    return self._summary("cancelled", "stop_requested")
                if self._points:
                    await self._bounded(asyncio.sleep(self.interval_s), "interval")
                raw = await self._read_battery()
                selected, candidates, omissions, returned_fields = _select_response(raw)
                response_seq, observed, reference = await self._record(
                    raw, selected, omissions, returned_fields)
                self._responses += 1
                observation = self._observation(candidates, response_seq, observed, reference, raw)
                await self._emit(observation)
            return self._summary("complete", "point_limit")
        except asyncio.CancelledError:
            if stop_event.is_set():
                return self._summary("cancelled", "stop_requested")
            self._summary("cancelled", "external_cancellation")
            raise
        except BaseException as exc:
            primary = exc
            self._summary("failed", "error")
            raise

    async def __aenter__(self):
        if self.diagnostics is not None or self._exit_started:
            raise RuntimeError("TemperatureSource is single-use")
        self._deadline = time.monotonic() + self.max_duration_s
        try:
            await self._open_diagnostics()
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
        await self._close_diagnostics(exc_type, exc, tb)

    async def _close_diagnostics(self, exc_type, exc, tb):
        diagnostics, self.diagnostics = self.diagnostics, None
        if diagnostics is None:
            return
        record = {"action": "diagnostics_exit", "status": "local_call_returned"}
        try:
            await self._cleanup_call(diagnostics.__aexit__(exc_type, exc, tb))
        except BaseException as error:
            record.update(status="failed", error_type=type(error).__name__, error=str(error)[:1024])
            self._record_cleanup(record)
            raise TransportError("cleanup_failed",
                                 "Diagnostics close failed or exceeded its deadline",
                                 evidence={"cleanup": list(self.cleanup), "remote_cleanup": "unknown"}) from error
        self._record_cleanup(record)

    async def __aexit__(self, exc_type, exc, tb):
        try:
            await self._close(exc_type, exc, tb)
        except TransportError as cleanup:
            if exc is not None:
                _attach_cleanup(exc, cleanup)
                return False
            raise
        return False
