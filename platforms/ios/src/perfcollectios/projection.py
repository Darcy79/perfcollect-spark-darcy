"""Minimal device/app metadata contract; never infers locale from label characters."""

def device_info(serial, values, connection_type):
    fields = {}
    for name, key in (("product_type", "ProductType"), ("os_version", "ProductVersion"), ("os_build", "BuildVersion")):
        native = values.get(key)
        valid = isinstance(native, str) and bool(native.strip())
        fields[name] = {"value": native if valid else None, "source": "lockdown." + key,
                        "availability": "supported" if valid else "unknown",
                        "reason": None if valid else ("field_not_returned_or_empty" if native is None or
                                                     (isinstance(native, str) and not native.strip()) else "unexpected_field_type")}
    return {"contract_version": "ios-device-info-v1", "device_id": serial, "platform": "ios",
            "transport": connection_type.lower(), "paired": True, "fields": fields,
            "model": fields["product_type"]["value"], "os_version": fields["os_version"]["value"],
            "os_build": fields["os_build"]["value"], "device_id_source": "lockdown.UniqueDeviceID",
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

