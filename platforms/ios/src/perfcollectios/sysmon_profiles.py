"""Explicit finite SDK comparisons/windows; no automatic configuration fallback."""
from .transport import TransportError
from .capacity import BOUNDED_PROFILE, WINDOW_PROFILE, WINDOW_MAX_BATCHES

STANDARD_PROFILES = ("sdk_standard", "sdk_standard_paced", BOUNDED_PROFILE, WINDOW_PROFILE)
PACED_PROFILES = ("sdk_standard_paced", BOUNDED_PROFILE, WINDOW_PROFILE)
PROFILES = ("minimal", *STANDARD_PROFILES)


def validate_profile(profile, *, batch_size=1, native_cpu_probe=False):
    if profile not in PROFILES:
        raise ValueError("Unknown sysmon_profile")
    if profile in STANDARD_PROFILES and (batch_size != 1 or native_cpu_probe):
        raise ValueError("SDK standard comparison requires batch_size=1 and native_cpu_probe=False")


def validate_probe_profile(profile, stage, max_batches, native_cpu_probe=False):
    validate_profile(profile,native_cpu_probe=native_cpu_probe)
    if profile in STANDARD_PROFILES:
        limit=WINDOW_MAX_BATCHES if profile==WINDOW_PROFILE else 1
        if stage!="capture" or type(max_batches) is not int or not 1<=max_batches<=limit:
            raise ValueError(f"Selected sysmon profile requires capture stage and max_batches=1..{limit}")


def schema_names(value, label):
    if (not isinstance(value, list) or len(value) > 256 or
            any(not isinstance(a, str) or not a or len(a) > 128 for a in value) or
            len(value) != len(set(value))):
        raise TransportError("protocol_error", "Invalid bounded sysmon " + label + " schema")
    return list(value)


def standard_tap_schema(tap, advertised, interval_ms, *, update_rate_ms=1):
    config = getattr(tap, "_config", None)
    if not isinstance(config, dict):
        raise TransportError("protocol_error", "SDK standard tap config unavailable")
    process = schema_names(config.get("procAttrs"), "process")
    system = schema_names(config.get("sysAttrs"), "system")
    if process != advertised:
        raise TransportError("source_semantics_unknown", "SDK factory process schema changed since preflight; no sample admitted")
    if (config.get("sampleInterval") != interval_ms * 1_000_000 or config.get("ur") != update_rate_ms or
            config.get("bm") != 0 or config.get("cpuUsage") is not True or config.get("physFootprint") is not True):
        raise TransportError("protocol_error", "SDK standard factory config differs from pinned constructor")
    return process, system
