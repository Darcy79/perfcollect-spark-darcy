"""Process byte fields and interval rates from an owned Sysmon subscription."""
import math
from .transport import TransportError

# field, key, label, statistic. All belong to the bound process, not the device.
MEMORY_FIELDS=(
    ("memResidentSize","memory.resident_bytes","Process resident memory","gauge"),
    ("memVirtualSize","memory.virtual_bytes","Process virtual memory","gauge"),
    ("memCompressed","memory.compressed_bytes","Process compressed memory","gauge"),
    ("memAnon","memory.anonymous_bytes","Process anonymous memory","gauge"),
    ("memRPrvt","memory.resident_private_bytes","Process private resident memory","gauge"),
    ("memRShrd","memory.resident_shared_bytes","Process shared resident memory","gauge"),
    ("memPurgeable","memory.purgeable_bytes","Process purgeable memory","gauge"),
    ("memAnonPeak","memory.anonymous_peak_bytes","Process anonymous memory peak","source_peak"),
    ("wiredSize","memory.wired_bytes","Process wired memory","gauge"),
)
IO_FIELDS=(
    ("diskBytesRead","io.process_disk_read_bytes","Process disk read bytes (native counter)","source_counter"),
    ("diskBytesWritten","io.process_disk_written_bytes","Process disk written bytes (native counter)","source_counter"),
)
ALL_FIELDS=MEMORY_FIELDS+IO_FIELDS

MEMORY_NATIVE_FIELDS=frozenset(field for field,_,_,_ in MEMORY_FIELDS)

def valid_bytes(value): return type(value) is int and 0<=value<2**64

def invalid_memory_sentinel(field,value):
    return field in MEMORY_NATIVE_FIELDS and type(value) is int and 2**63<=value<2**64

def process_observation(decoded,native_window):
    fields={}
    for field,_,_,_ in ALL_FIELDS:
        value=decoded.get(field)
        if field not in decoded: status,reason="unsupported","Native process schema has no "+field
        elif value is None: status,reason="temporarily_unavailable","Native process field is null: "+field
        elif invalid_memory_sentinel(field,value): status,reason="invalid_native_value","Native memory high bit is set; signed-wrap/sentinel value unavailable: "+field
        elif not valid_bytes(value): status,reason="invalid_native_value","Native byte field is not an unsigned integer: "+field
        else: status,reason="available","SDK-defined bytes; native semantics and accuracy unverified"
        scalar=value if value is None or type(value) in (int,float,bool,str) else None
        if type(scalar) is float and not math.isfinite(scalar): scalar={"$type":"nonfinite_float","value":str(scalar)}
        if type(scalar) is str and len(scalar)>256: scalar=None
        if type(scalar) is int and not -(2**64)<=scalar<2**64: scalar=None
        fields[field]={"native_value":scalar,"status":status,"reason":reason,
            "native_python_type":type(value).__name__,"original_value_storage":"complete_native_packet_reference"}
    return {"format":"native-process-byte-fields-v1","fields":fields,"native_window":native_window}

def selected_fields(include_memory,include_io):
    return (MEMORY_FIELDS if include_memory else ())+ (IO_FIELDS if include_io else ())

def process_metrics(observation,*,include_memory,include_io,synthetic,source_version,timing):
    if not (include_memory or include_io): return {}
    if observation is not None and (not isinstance(observation,dict) or observation.get("format")!="native-process-byte-fields-v1" or not isinstance(observation.get("fields"),dict)):
        raise TransportError("protocol_error","Invalid process byte-field observation")
    results={}
    for field,key,label,statistic in selected_fields(include_memory,include_io):
        item=observation["fields"].get(field) if observation else None
        if item is None:
            item={"status":"unknown","native_value":None,"reason":"Worker has no optional field observation: "+field}
        if not isinstance(item,dict): raise TransportError("protocol_error","Invalid process field description")
        status=item.get("status"); value=item.get("native_value")
        if status=="available" and invalid_memory_sentinel(field,value):
            item={**item,"status":"invalid_native_value","reason":"Native memory high bit is set; signed-wrap/sentinel value unavailable: "+field}
            status=item["status"]
        availability={"available":"supported","unsupported":"unsupported","temporarily_unavailable":"temporarily_unavailable",
                      "invalid_native_value":"unknown","unknown":"unknown"}.get(status)
        if availability is None or not isinstance(item.get("reason"),str) or not item["reason"]:
            raise TransportError("protocol_error","Invalid process field state")
        if status=="available" and not valid_bytes(value): raise TransportError("protocol_error","Invalid available byte value")
        available=status=="available"
        results[key]={"value":value if available else None,"display_name":label,"unit":"bytes","scope":"process",
            "source":"synthetic_fixture" if synthetic else "pymobiledevice3.sysmontap."+field,"source_version":source_version,
            "statistic":statistic,"window":{"value":None,"unit":"s","reason":"Native window/reset boundary unverified; no rate derived"},
            "availability":availability,"semantic_status":"synthetic_only" if synthetic else "source_defined_unverified",
            "quality":("synthetic" if synthetic else "unverified") if available else "missing","reason":item["reason"],
            "sampling":timing,"native_field":field,"native_observation":item,
            "native_window":observation.get("native_window") if observation else None,
            "attribution":"bound target process only; not device totals",
            "counter_reset_boundary":"unknown" if statistic=="source_counter" else None}
    return results


class ProcessActivity:
    """Keep one adjacent baseline per disk counter for the selected instance."""

    def __init__(self):
        self.previous = {}

    @staticmethod
    def _metric(value, field, label, unit, statistic, status, reason):
        return {"value": value, "display_name": label, "unit": unit, "scope": "process",
                "source": "pymobiledevice3.sysmontap." + field,
                "source_version": "pymobiledevice3/11.32.0", "statistic": statistic,
                "availability": status, "semantic_status": "source_defined_unverified",
                "quality": "unverified" if value is not None else "missing", "reason": reason}

    def observe(self, decoded, cpu, entry, instance, interval_ms, *, missing=False):
        age = cpu["process_age_ns"]
        window = cpu["native_window"]
        start, end = window["start"], window["end"]
        pid = decoded["pid"]
        identity = (pid, tuple(sorted(instance.items()))) if instance and any(instance.values()) else None
        clock_valid = age is not None and start is not None and end is not None and start < end
        metrics = {}
        prior = None

        threads = decoded.get("threadCount")
        valid = type(threads) is int and 0 <= threads < 2**32
        status = "supported" if valid else self._missing_status(decoded, "threadCount")
        metrics["process.thread_count"] = self._metric(
            threads if valid else None, "threadCount", "Process thread count", "count", "gauge", status,
            "Native process thread count at observation" if valid else "Native thread count unavailable")
        for field, _, _, _ in IO_FIELDS:
            value = decoded.get(field)
            before = self.previous.pop(field, None)
            rate, detail = None, {}
            if not valid_bytes(value) or value == 2**64-1:
                status = self._missing_status(decoded, field)
                reason = "Native cumulative disk counter unavailable"
            elif identity is None or not clock_valid:
                status, reason = "temporarily_unavailable", "Verified process instance or device sampling clock unavailable"
            else:
                self.previous[field] = (identity, age, end, value, entry["native_ref"])
                status, reason = "temporarily_unavailable", "No adjacent cumulative disk baseline"
                if before is not None and not missing:
                    before_identity, before_age, before_end, before_value, before_ref = before
                    dt_ns = age - before_age
                    if identity != before_identity:
                        reason = "Selected process instance changed"
                    elif start not in (before_end, before_end+1) or not 0 < dt_ns <= 2*interval_ms*1_000_000:
                        reason = "Device Sysmon sampling window is discontinuous"
                    elif value < before_value:
                        reason = "Native cumulative disk counter regressed"
                    else:
                        delta = value - before_value
                        candidate = delta * 1_000_000_000 / dt_ns
                        if candidate < 2**64:
                            rate, prior = candidate, before_ref
                            status, reason = "supported", "Native disk byte delta divided by device process-age delta"
                            detail = {
                                "measurement_window": {"value": dt_ns / 1e9, "unit": "s",
                                                       "clock_domain": "device.sysmon.procAge"},
                                "counter_delta": {"begin_bytes": before_value, "end_bytes": value, "delta_bytes": delta,
                                                  "begin_proc_age_ns": before_age, "end_proc_age_ns": age,
                                                  "begin_ref": before_ref, "end_ref": entry["native_ref"]},
                            }
                        else:
                            status, reason = "unknown", "Derived disk rate exceeds metric numeric bounds"
            direction = "read" if field == "diskBytesRead" else "write"
            metrics[f"io.process_disk_{direction}_bytes_per_second"] = {
                **self._metric(rate, field, f"Process disk {direction} rate", "bytes/s",
                               "source_interval_average", status, reason),
                "native_window": window, **detail}
        return metrics, prior

    @staticmethod
    def _missing_status(decoded, field):
        if field not in decoded:
            return "unsupported"
        return "temporarily_unavailable" if decoded[field] is None else "unknown"
