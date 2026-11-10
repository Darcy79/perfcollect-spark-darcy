"""Minimal device/app metadata contract; never infers locale from label characters."""

import asyncio
import time
from .device_network import unknown_network

SCREEN_DOMAIN = "com.apple.mobile.iTunes"
SCREEN_KEYS = ("ScreenWidth", "ScreenHeight")


def sysmon_cpu_count_field(context):
    """Project an already recorded device-count observation, with its original timestamp."""
    context = context or {}
    count = context.get("cpu_count")
    stamp = context.get("observed_host_perf_ns")
    native_ref = context.get("native_ref")
    valid = (type(count) is int and 0 < count <= 4096 and type(stamp) is int
             and stamp >= 0 and isinstance(native_ref, dict) and bool(native_ref))
    enabled = context.get("enabled_cpus")
    return {
        "value": count if valid else None,
        "source": "pymobiledevice3.sysmontap.CPUCount" if valid else None,
        "availability": "supported" if valid else "unknown",
        "reason": None if valid else "no_attributable_sysmon_cpu_count_observation",
        "semantics": "device_reported_total_capacity_core_count",
        "observed_at": {"value": stamp, "unit": "ns", "clock_domain": "host.perf_counter"} if valid else None,
        "native_ref": native_ref if valid else None,
        "enabled_cpus_observed": enabled if valid and type(enabled) is int and 0 <= enabled <= count else None,
    }


async def prepare_screen(client, device):
    """Optional last RPC phase on the existing paired Lockdown connection."""
    if device["screen_resolution"] is not None or not callable(getattr(client, "get_value", None)):
        return
    screen = device["fields"]["screen_resolution"]
    source = "lockdown.com.apple.mobile.iTunes.ScreenWidth+ScreenHeight"
    try:
        async with asyncio.timeout(1.5):
            width, height = [await client.get_value(domain=SCREEN_DOMAIN, key=key) for key in SCREEN_KEYS]
    except TimeoutError:
        screen.update(source=source, reason="screen_domain_query_timeout")
        return
    except Exception:
        screen.update(source=source, reason="screen_domain_query_unavailable")
        return
    screen.update(_screen_field(width, height, source),
                  observed_at={"value": time.perf_counter_ns(), "unit": "ns", "clock_domain": "host.perf_counter"})
    device["screen_resolution"] = screen["value"]


def _screen_field(width, height, source):
    valid = all(type(n) is int and 0 < n <= 65535 for n in (width, height))
    return {
        "value": f"{width}×{height}" if valid else None,
        "source": source, "availability": "supported" if valid else "unknown",
        "reason": None if valid else "screen_dimensions_not_returned_or_invalid",
    }


def device_info(serial, values, connection_type):
    fields = {}
    for name, key in (("product_type", "ProductType"), ("os_version", "ProductVersion"), ("os_build", "BuildVersion")):
        native = values.get(key)
        valid = isinstance(native, str) and bool(native.strip())
        fields[name] = {"value": native if valid else None, "source": "lockdown." + key,
                        "availability": "supported" if valid else "unknown",
                        "reason": None if valid else ("field_not_returned_or_empty" if native is None or
                                                     (isinstance(native, str) and not native.strip()) else "unexpected_field_type")}
    chip = values.get("HardwarePlatform")
    chip_valid = type(chip) is str and bool(chip.strip()) and len(chip)<=256
    fields["cpu_hardware"] = {
        "value": chip.strip() if chip_valid else None,
        "source": "lockdown.HardwarePlatform",
        "availability": "supported" if chip_valid else "unknown",
        "reason": None if chip_valid else "field_not_returned_or_invalid",
    }
    # Existing Lockdown identity values have no established physical-RAM field.
    # Disk capacity and available storage must never become a RAM observation.
    fields["ram_total_bytes"] = {
        "value": None, "source": None, "availability": "unknown",
        "reason": "physical_memory_not_observed_in_existing_lockdown_snapshot",
    }
    screen = values.get("com.apple.mobile.iTunes")
    if type(screen) is dict:
        screen_source = "lockdown.com.apple.mobile.iTunes.ScreenWidth+ScreenHeight"
    else:
        screen = values
        screen_source = "lockdown.ScreenWidth+ScreenHeight"
    fields["screen_resolution"] = _screen_field(screen.get("ScreenWidth"), screen.get("ScreenHeight"), screen_source)
    fields["cpu_count"] = sysmon_cpu_count_field(None)
    fields["network_status"] = unknown_network()
    return {"contract_version": "ios-device-info-v1", "device_id": serial, "platform": "ios",
            "transport": connection_type.lower(), "paired": True, "fields": fields,
            "model": fields["product_type"]["value"], "os_version": fields["os_version"]["value"],
            "os_build": fields["os_build"]["value"],
            "ram_total_bytes": fields["ram_total_bytes"]["value"],
            "cpu_hardware": fields["cpu_hardware"]["value"], "cpu_count": fields["cpu_count"]["value"],
            "screen_resolution": fields["screen_resolution"]["value"],
            "network_status": fields["network_status"]["value"], "device_id_source": "lockdown.UniqueDeviceID",
            "device_id_stability": "reported UDID; persistence/reconnect behavior unverified"}


def app_info(bundle, info, execution):
    source = "bundle_identifier"
    label = bundle
    for key in ("CFBundleDisplayName", "CFBundleName"):
        candidate = info.get(key)
        if isinstance(candidate, str) and candidate.strip():
            label, source = candidate, key
            break
    return {"app_id": bundle, "pkg": bundle, "label": label, "label_source": source,
            "display_name": info.get("CFBundleDisplayName"), "bundle_name": info.get("CFBundleName"),
            "label_language": "unknown", "label_language_reason": "Lookup does not tag the language of these fields; no Chinese guarantee",
            "label_missing_reason": "SDK returned no nonempty name" if source == "bundle_identifier" else None,
            "version": info.get("CFBundleVersion"), "version_missing_reason": None if info.get("CFBundleVersion") else "CFBundleVersion not returned or empty",
            "foreground": None, "process_id": None, "scope": "visible_user_installed", "execution": execution}

