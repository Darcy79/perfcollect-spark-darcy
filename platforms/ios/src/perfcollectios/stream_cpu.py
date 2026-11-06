"""Source-defined process CPU: one core=100; no inferred timebase or calibration."""
import math
from .transport import TransportError

CPU_KEY="cpu.process_percent_of_core"
SCALE="percent_of_one_core"

def valid_cpu(value):
    try: return type(value) in (int,float) and math.isfinite(value) and value>=0
    except OverflowError: return False

def cpu_observation(decoded,native,*,first_snapshot):
    present="cpuUsage" in decoded; value=decoded.get("cpuUsage")
    if not present: status,reason="unsupported","Native process schema has no cpuUsage"
    elif value is None: status,reason=("warming_up","First native CPU snapshot is uninitialized") if first_snapshot else ("temporarily_unavailable","Native CPU value is null after warmup")
    elif not valid_cpu(value): status,reason="invalid_native_value","Native CPU value is negative, non-finite, or non-numeric"
    elif first_snapshot: status,reason="warming_up","First CPU snapshot is not used, per pinned SDK warmup contract"
    else: status,reason="available","Native percent of one core; accuracy and exact averaging window unverified"
    # Preserve all original values in the independently hashed packet. Never
    # copy arbitrary containers/large strings into the small projection frame.
    scalar=value if value is None or type(value) in (bool,int,float,str) else None
    if type(scalar) is float and not math.isfinite(scalar): scalar={"$type":"nonfinite_float","value":str(scalar)}
    if type(scalar) is str and len(scalar)>256: scalar=None
    if type(scalar) is int and not valid_cpu(scalar) and not -(2**64)<=scalar<2**64: scalar=None
    def counter(key,source=decoded):
        number=source.get(key)
        return number if type(number) is int and 0<=number<2**64 else None
    return {"field":"cpuUsage","native_value":scalar,"status":status,"reason":reason,"scale":SCALE,
        "native_python_type":type(value).__name__,"original_value_storage":"complete_native_packet_reference",
        "cpu_total_user_ns":counter("cpuTotalUser"),"cpu_total_system_ns":counter("cpuTotalSystem"),
        "process_age_ns":counter("procAge"),"native_window":{"clock_domain":"device.mach_absolute_time",
            "start":counter("StartMachAbsTime",native),"end":counter("EndMachAbsTime",native),"unit":"ticks",
            "timebase":None,"cpu_window_equivalence":"unverified"}}

def cpu_metric(observation,*,synthetic,source_version,timing):
    if observation is None:
        observation={"status":"unknown","reason":"Worker predates optional CPU observation; CPU unavailable",
                     "scale":SCALE,"native_value":None,"native_window":None}
    if not isinstance(observation,dict) or observation.get("scale")!=SCALE:
        raise TransportError("protocol_error","Invalid optional CPU observation scale")
    status=observation.get("status"); value=observation.get("native_value")
    availability={"available":"supported","warming_up":"temporarily_unavailable",
        "temporarily_unavailable":"temporarily_unavailable","unsupported":"unsupported",
        "invalid_native_value":"unknown","unknown":"unknown"}.get(status)
    if availability is None or not isinstance(observation.get("reason"),str) or not observation["reason"]:
        raise TransportError("protocol_error","Invalid optional CPU observation status")
    if status=="available" and not valid_cpu(value):
        raise TransportError("protocol_error","Available CPU observation has invalid value")
    present=status=="available"
    return {"value":value if present else None,"display_name":"Process CPU (one core = 100%)","unit":"%","scope":"process",
        "source":"synthetic_fixture" if synthetic else "pymobiledevice3.sysmontap.cpuUsage","source_version":source_version,
        "statistic":"source_interval_average","window":{"value":None,"unit":"s","reason":"Exact native CPU averaging window and timebase unverified"},
        "availability":availability,"semantic_status":"synthetic_only" if synthetic else "source_defined_unverified",
        "quality":("synthetic" if synthetic else "unverified") if present else "missing","reason":observation["reason"],
        "sampling":timing,"scale":SCALE,"native_observation":observation}
