"""Bounded offline reader for the observed nested kdebug V3 metadata layout."""
from dataclasses import dataclass
import hashlib
import json
import plistlib
import struct

SCHEMA = "perfcollectios-frame-v3-metadata-v1"
ENVELOPE = struct.Struct("<IIQ")
V3_HEADER = struct.Struct("<IIQIIQQIIII")
ROOT_TAG = (0x55AA0300, 1)
CPU_TAG = (0x00008C00, 0x00080001)
TAIL_TAG = (0x00008C01, 0)
CONFIG_TAG = (0x00008006, 0x00040001)


class V3MetadataError(Exception):
    def __init__(self, code, message, evidence=None):
        super().__init__(message)
        self.code = code
        self.evidence = evidence or {}

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.code, "error": str(self), "evidence": self.evidence,
                "scope": "observed_metadata_layout_only", "generic_v3_event_support": False}


@dataclass(frozen=True)
class V3MetadataLimits:
    input_bytes: int = 128 * 1024
    tag_records: int = 64
    tag_depth: int = 8
    plist_bytes: int = 128 * 1024
    plist_objects: int = 4096
    plist_depth: int = 24
    container_items: int = 4096
    reference_total: int = 16384
    string_bytes: int = 65536
    key_bytes: int = 256
    output_bytes: int = 1024 * 1024

    def __post_init__(self):
        defaults = {"input_bytes": 131072, "tag_records": 64, "tag_depth": 8,
                    "plist_bytes": 131072, "plist_objects": 4096, "plist_depth": 24,
                    "container_items": 4096, "reference_total": 16384,
                    "string_bytes": 65536, "key_bytes": 256, "output_bytes": 1048576}
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(name + " must be a positive integer")
            if value > defaults[name]:
                raise ValueError(name + " exceeds the observed-layout hard limit")


def _fail(code, message, **evidence):
    raise V3MetadataError(code, message, evidence)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _validate_ref(raw_ref, blob):
    if type(blob) is not bytes:
        _fail("malformed", "blob must be bytes")
    if not isinstance(raw_ref, dict):
        _fail("malformed", "raw_ref must be a dictionary")
    required = {"file", "offset", "length", "sha256", "chunk_seq", "chunk_sha256"}
    if not required <= set(raw_ref):
        _fail("malformed", "raw_ref is missing required fields", missing=sorted(required - set(raw_ref)))
    if type(raw_ref["file"]) is not str or not 0 < len(raw_ref["file"]) <= 4096:
        _fail("malformed", "raw_ref.file must be a bounded string")
    for name in ("offset", "length", "chunk_seq"):
        if type(raw_ref[name]) is not int or raw_ref[name] < 0 or raw_ref[name] > 2**63 - 1:
            _fail("malformed", "raw_ref integer outside nonnegative int64 range", field=name)
    for name in ("sha256", "chunk_sha256"):
        value = raw_ref[name]
        if type(value) is not str or len(value) != 64 \
                or any(char not in "0123456789abcdef" for char in value):
            _fail("malformed", "raw_ref hash must be lowercase SHA256", field=name)
    if raw_ref["length"] != len(blob):
        _fail("malformed", "raw_ref length differs from blob", expected=raw_ref["length"], actual=len(blob))
    if _sha(blob) != raw_ref["sha256"]:
        _fail("malformed", "raw_ref SHA256 differs from blob")


def _physical(raw_ref, local, length, blob):
    data = blob[local:local + length]
    offset = raw_ref["offset"] + local
    if len(data) != length or offset > 2**63 - 1:
        _fail("malformed", "Physical reference is truncated or exceeds int64", local_offset=local)
    return {"file": raw_ref["file"], "offset": offset,
            "length": length, "sha256": _sha(data), "local_offset": local,
            "chunk_seq": raw_ref["chunk_seq"]}


def _field_ref(raw_ref, local, length, blob, field):
    return {"physical_ref": _physical(raw_ref, local, length, blob), "field": field}


def _extended_length(data, pos, end, length, limits):
    if pos >= end or data[pos] >> 4 != 1 or data[pos] & 15 > 3:
        _fail("unsupported", "Unsupported binary plist length integer")
    size = 1 << (data[pos] & 15)
    pos += 1
    if pos + size > end:
        _fail("malformed", "Truncated binary plist length integer")
    return int.from_bytes(data[pos:pos + size], "big"), pos + size


def _plist_descriptors(data, limits):
    if len(data) > limits.plist_bytes:
        _fail("budget_exceeded", "Binary plist byte budget exceeded", bytes=len(data))
    if len(data) < 40 or not data.startswith(b"bplist00"):
        _fail("malformed", "Expected a complete bplist00 payload")
    trailer = data[-32:]
    offset_size, ref_size = trailer[6], trailer[7]
    count, top, offset_table = struct.unpack(">QQQ", trailer[8:])
    if not 1 <= offset_size <= 8 or not 1 <= ref_size <= 8 or count < 1:
        _fail("malformed", "Invalid plist trailer widths or object count")
    if count > limits.plist_objects:
        _fail("budget_exceeded", "Binary plist object budget exceeded", objects=count)
    if top >= count or not 8 <= offset_table <= len(data) - 32 \
            or offset_table + count * offset_size != len(data) - 32:
        _fail("malformed", "Binary plist offset table/trailer inconsistent")
    descriptors, offsets, total_refs = [], set(), 0
    for index in range(count):
        entry = offset_table + index * offset_size
        start = int.from_bytes(data[entry:entry + offset_size], "big")
        if not 8 <= start < offset_table or start in offsets:
            _fail("malformed", "Invalid or duplicate binary plist object offset", object_index=index)
        offsets.add(start)
        pos = start + 1
        if pos > offset_table:
            _fail("malformed", "Truncated binary plist object marker")
        token = data[start]
        kind, length = token >> 4, token & 15
        if kind in (4, 5, 6, 10, 13) and length == 15:
            length, pos = _extended_length(data, pos, offset_table, length, limits)
        refs = []
        if kind in (10, 13):
            if length > limits.container_items:
                _fail("budget_exceeded", "Binary plist container budget exceeded", items=length)
            total_refs += length * (2 if kind == 13 else 1)
            if total_refs > limits.reference_total:
                _fail("budget_exceeded", "Binary plist reference budget exceeded")
            size = length * ref_size * (2 if kind == 13 else 1)
            if pos + size > offset_table:
                _fail("malformed", "Binary plist references exceed object region")
            for ref_pos in range(pos, pos + size, ref_size):
                ref = int.from_bytes(data[ref_pos:ref_pos + ref_size], "big")
                if ref >= count:
                    _fail("malformed", "Binary plist reference outside object table", reference=ref)
                refs.append(ref)
        elif kind in (4, 5, 6):
            multiplier = 2 if kind == 6 else 1
            maximum = limits.string_bytes if kind in (5, 6) else limits.plist_bytes
            if length * multiplier > maximum:
                _fail("budget_exceeded", "Binary plist data/string budget exceeded", kind=kind)
            size = length * multiplier
        elif kind in (1, 2, 3):
            if length > 3:
                _fail("unsupported", "Overwide binary plist scalar", marker=token)
            size = 1 << length
        elif kind == 8:
            size = length + 1
            if size > 8:
                _fail("unsupported", "Overwide binary plist UID")
        elif kind == 0 and length in (0, 8, 9, 15):
            size = 0
        else:
            _fail("unsupported", "Unknown binary plist object type", marker=token)
        if pos + size > offset_table:
            _fail("malformed", "Binary plist object exceeds object region", object_index=index)
        descriptors.append({"kind": kind, "start": start, "data": pos, "size": size, "refs": refs})
    return descriptors, top


def _preflight_graph(descriptors, top, limits):
    indegree = [0] * len(descriptors)
    for descriptor in descriptors:
        for child in descriptor["refs"]:
            indegree[child] += 1
    order = [index for index, degree in enumerate(indegree) if degree == 0]
    depths = [0] * len(descriptors)
    cursor = 0
    while cursor < len(order):
        index = order[cursor]
        cursor += 1
        if depths[index] > limits.plist_depth:
            _fail("budget_exceeded", "Binary plist object depth budget exceeded")
        for child in descriptors[index]["refs"]:
            depths[child] = max(depths[child], depths[index] + 1)
            indegree[child] -= 1
            if indegree[child] == 0:
                order.append(child)
    if len(order) != len(descriptors):
        _fail("malformed", "Cyclic binary plist object graph")
    if descriptors[top]["kind"] != 13:
        _fail("unsupported", "Observed metadata plist root must be a dictionary")


def _key_from_descriptor(data, descriptor):
    raw = data[descriptor["data"]:descriptor["data"] + descriptor["size"]]
    try:
        if descriptor["kind"] == 5:
            return raw.decode("ascii")
        if descriptor["kind"] == 6:
            return raw.decode("utf-16-be")
    except UnicodeError:
        _fail("malformed", "Invalid binary plist dictionary key encoding")
    _fail("unsupported", "Observed metadata plist dictionary keys must be strings")


def _validate_dictionary_keys(data, descriptors, limits):
    for descriptor in descriptors:
        if descriptor["kind"] != 13:
            continue
        keys = set()
        for ref in descriptor["refs"][:len(descriptor["refs"]) // 2]:
            key = _key_from_descriptor(data, descriptors[ref])
            if len(key.encode("utf-8")) > limits.key_bytes:
                _fail("budget_exceeded", "Binary plist key byte budget exceeded")
            if key in keys:
                _fail("malformed", "Duplicate binary plist dictionary key", key_sha256=_sha(key.encode("utf-8")))
            keys.add(key)


def _loads_bounded(data, limits):
    descriptors, top = _plist_descriptors(data, limits)
    _preflight_graph(descriptors, top, limits)
    _validate_dictionary_keys(data, descriptors, limits)
    try:
        value = plistlib.loads(data)
    except (ValueError, TypeError, OverflowError, RecursionError, IndexError, struct.error) as exc:
        _fail("malformed", "Cannot decode bounded binary plist", error_type=type(exc).__name__)
    nodes, active, complete = 0, set(), set()
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > limits.plist_objects or depth > limits.plist_depth:
            _fail("budget_exceeded", "Decoded plist graph budget exceeded")
        if isinstance(item, str) and len(item.encode("utf-8")) > limits.string_bytes:
            _fail("budget_exceeded", "Decoded plist string budget exceeded")
        if isinstance(item, (bytes, bytearray)) and len(item) > limits.plist_bytes:
            _fail("budget_exceeded", "Decoded plist data budget exceeded")
        if isinstance(item, (list, dict)):
            identity = id(item)
            if identity in active:
                _fail("malformed", "Decoded plist graph contains a cycle")
            if identity in complete:
                continue
            if len(item) > limits.container_items:
                _fail("budget_exceeded", "Decoded plist container budget exceeded")
            if isinstance(item, dict) and any(type(key) is not str for key in item):
                _fail("unsupported", "Decoded plist dictionary key is not a string")
            active.add(identity)
            children = list(item.values()) if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
            complete.add(identity)
            active.remove(identity)
    if not isinstance(value, dict):
        _fail("unsupported", "Observed metadata plist root must decode to a dictionary")
    return value


def _envelope(blob, offset, expected, raw_ref, parent, end_limit):
    if offset + ENVELOPE.size > end_limit:
        _fail("malformed", "Truncated V3 envelope header", local_offset=offset)
    tag, subtag, body = ENVELOPE.unpack_from(blob, offset)
    if (tag, subtag) != expected:
        _fail("unsupported", "Unknown V3 tag/subtag for observed metadata layout",
              local_offset=offset, tag_hex=f"0x{tag:08x}", subtag_hex=f"0x{subtag:08x}")
    end = offset + ENVELOPE.size + body
    if end < offset or end > end_limit or end > len(blob):
        _fail("malformed", "V3 envelope body exceeds parent or input",
              local_offset=offset, body_length=body, parent_end=end_limit)
    return {"tag": tag, "subtag": subtag, "local_offset": offset, "body_offset": offset + 16,
            "body_length": body, "end": end, "parent_local_offset": parent}


def _padding(blob, end, next_offset, raw_ref):
    length = next_offset - end
    if not 0 <= length <= 7 or next_offset % 8 or any(blob[end:next_offset]):
        _fail("malformed", "Invalid nonzero or unaligned V3 inter-envelope padding",
              local_offset=end, padding=length)
    return length, None if not length else _physical(raw_ref, end, length, blob)


def _tag_output(blob, row, raw_ref, padding=0, padding_ref=None, children=None):
    length = row["end"] - row["local_offset"]
    return {"tag_hex": f"0x{row['tag']:08x}", "subtag_hex": f"0x{row['subtag']:08x}",
            "local_offset": row["local_offset"], "header_length": 16,
            "body_length": row["body_length"], "padding": padding,
            "parent_local_offset": row["parent_local_offset"],
            "child_local_offsets": children or [],
            "physical_ref": _physical(raw_ref, row["local_offset"], length, blob),
            "padding_physical_ref": padding_ref}


def _int_field(mapping, key, raw_ref, body_local, body_length, blob, *, minimum=0):
    value = mapping.get(key)
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        _fail("malformed", "Required metadata integer is missing or outside int64", field=key)
    return {"value": value, "type": "int",
            "source_ref": _field_ref(raw_ref, body_local, body_length, blob, "plist_key:" + key)}


def _selected_field(mapping, key, expected, raw_ref, body_local, body_length, blob, *, required=True):
    value = mapping.get(key)
    if value is None and not required:
        return {"value": None, "status": "unknown", "reason": "field_missing",
                "source_ref": _field_ref(raw_ref, body_local, body_length, blob, "plist_key:" + key)}
    if type(value) is not expected:
        _fail("malformed", "Metadata field has an unexpected type", field=key,
              expected=expected.__name__, actual=type(value).__name__)
    return {"value": value, "type": type(value).__name__,
            "source_ref": _field_ref(raw_ref, body_local, body_length, blob, "plist_key:" + key)}


def _field_types(mapping):
    return {key: type(value).__name__ for key, value in sorted(mapping.items())}


def parse_v3_metadata(blob: bytes, *, raw_ref: dict, limits=None) -> dict:
    """Parse only the two-real-sample nested V3 metadata shape; never scans for magic."""
    limits = limits or V3MetadataLimits()
    if type(blob) is not bytes:
        _fail("malformed", "blob must be bytes")
    if len(blob) > limits.input_bytes:
        _fail("budget_exceeded", "V3 metadata input budget exceeded", bytes=len(blob))
    _validate_ref(raw_ref, blob)
    if len(blob) < V3_HEADER.size + ENVELOPE.size:
        _fail("malformed", "V3 metadata input is truncated")
    root = _envelope(blob, 0, ROOT_TAG, raw_ref, None, len(blob))
    values = V3_HEADER.unpack_from(blob, 0)
    _, _, _, numer, denom, timestamp, wall_secs, wall_usecs, tz_minutes, tz_dst, flags = values
    if numer == 0 or denom == 0:
        _fail("malformed", "V3 timebase numerator/denominator must be nonzero")
    cursor = V3_HEADER.size
    cpu = _envelope(blob, cursor, CPU_TAG, raw_ref, 0, root["end"])
    cpu_padding, cpu_padding_ref = _padding(blob, cpu["end"], (cpu["end"] + 7) // 8 * 8, raw_ref)
    cursor = cpu["end"] + cpu_padding
    tail = _envelope(blob, cursor, TAIL_TAG, raw_ref, 0, root["end"])
    if tail["body_length"] != 16:
        _fail("unsupported", "Unsupported 0x8c01 payload length; only the observed 16-byte shape is supported",
              local_offset=tail["local_offset"], body_length=tail["body_length"],
              physical_ref=_physical(raw_ref, tail["local_offset"], tail["end"] - tail["local_offset"], blob))
    if tail["end"] != root["end"]:
        _fail("malformed", "V3 root has unknown children, trailing bytes, or bad final padding",
              child_end=tail["end"], root_end=root["end"])
    if root["end"] >= len(blob):
        _fail("malformed", "V3 metadata configuration envelope is missing")
    config = _envelope(blob, root["end"], CONFIG_TAG, raw_ref, None, len(blob))
    if config["end"] != len(blob):
        _fail("malformed", "V3 configuration has trailing data or inappropriate final alignment",
              config_end=config["end"], blob_bytes=len(blob))
    cpu_data = blob[cpu["body_offset"]:cpu["end"]]
    config_data = blob[config["body_offset"]:config["end"]]
    cpu_value = _loads_bounded(cpu_data, limits)
    config_value = _loads_bounded(config_data, limits)
    cpu_ref = (raw_ref, cpu["body_offset"], cpu["body_length"], blob)
    config_ref = (raw_ref, config["body_offset"], config["body_length"], blob)
    count_fields = {key: _int_field(cpu_value, key, *cpu_ref)
                    for key in ("max_cpus", "physical_cpus", "active_cpus", "max_dies", "max_clusters")}
    physical = count_fields["physical_cpus"]["value"]
    if not 1 <= physical <= count_fields["max_cpus"]["value"] <= 4096 \
            or not 0 <= count_fields["active_cpus"]["value"] <= physical:
        _fail("malformed", "Conflicting CPU count declarations")
    cpu_lists = {}
    for key in ("kind_by_cpu", "die_by_cpu", "cluster_by_cpu"):
        value = cpu_value.get(key)
        if not isinstance(value, list) or len(value) != physical \
                or any(type(item) is not int or not -(2**63) <= item <= 2**63 - 1 for item in value):
            _fail("malformed", "CPU list length/type conflicts with physical_cpus", field=key)
        cpu_lists[key] = {"value": value, "count": len(value),
                          "source_ref": _field_ref(*cpu_ref, "plist_key:" + key)}
    boot = cpu_value.get("boot_uuid")
    if boot is None:
        boot_identity = {"status": "unknown", "value_sha256": None, "reason": "boot_uuid_missing",
                         "source_ref": _field_ref(*cpu_ref, "plist_key:boot_uuid")}
    else:
        if type(boot) is not str:
            _fail("malformed", "boot_uuid must be a string when present")
        boot_identity = {"status": "present_hashed", "value_sha256": _sha(boot.encode("utf-8")),
                         "value": None, "source_ref": _field_ref(*cpu_ref, "plist_key:boot_uuid")}
    config_fields = {key: _selected_field(config_value, key, bool, *config_ref)
                     for key in ("kdebug_coprocessor_tracing", "kdebug_continuous_time",
                                 "kdebug_wrapping")}
    config_fields.update({key: _int_field(config_value, key, *config_ref)
                          for key in ("kdebug_procfilt_mode", "owner_pid")})
    config_fields["owner_pid"]["semantic_scope"] = "trace_owner_only_not_event_pid"
    typefilter = config_value.get("kdebug_typefilter")
    if type(typefilter) is not bytes:
        _fail("malformed", "kdebug_typefilter must be bytes")
    tags = [_tag_output(blob, root, raw_ref, children=[cpu["local_offset"], tail["local_offset"]]),
            _tag_output(blob, cpu, raw_ref, cpu_padding, cpu_padding_ref),
            _tag_output(blob, tail, raw_ref),
            _tag_output(blob, config, raw_ref)]
    if len(tags) > limits.tag_records or 2 > limits.tag_depth:
        _fail("budget_exceeded", "V3 tag record/depth budget exceeded")
    result = {
        "schema": SCHEMA, "status": "metadata_parsed", "scope": "observed_metadata_layout_only",
        "generic_v3_event_support": False, "events_decoded": 0,
        "event_payloads_present": False,
        "event_payload_basis": "Only the observed root/CPU/opaque-tail/config envelopes exist; no event envelope was observed. This is not generic V3 event coverage.",
        "raw_ref": {key: raw_ref[key] for key in
                    ("file", "offset", "length", "sha256", "chunk_seq", "chunk_sha256")},
        "tags": tags,
        "timebase": {"numer": numer, "denom": denom, "timestamp": timestamp,
                     "walltime_secs": wall_secs, "walltime_usecs": wall_usecs,
                     "timezone_minuteswest_raw": tz_minutes, "timezone_dst_raw": tz_dst, "flags": flags,
                     "unit_status": "raw_header_fields_observed_not_independently_calibrated",
                     "source_ref": _field_ref(raw_ref, 16, 40, blob, "v3_header_time_and_flags")},
        "cpu_metadata": {"declared_counts": count_fields, "cpu_lists": cpu_lists,
                         "field_types": _field_types(cpu_value),
                         "source_ref": _field_ref(*cpu_ref, "cpu_metadata_plist"),
                         "cpuid20_identity": "unknown_not_inferred_from_cpu_metadata"},
        "trace_configuration": {"fields": config_fields,
                                "kdebug_typefilter": {"bytes": len(typefilter), "sha256": _sha(typefilter),
                                "value": None, "source_ref": _field_ref(*config_ref, "plist_key:kdebug_typefilter")},
                                "field_types": _field_types(config_value),
                                "source_ref": _field_ref(*config_ref, "trace_configuration_plist")},
        "boot_identity": boot_identity,
        "complete_for_observed_layout": True,
        "unknown_tags": [],
        "warnings": ["Tag semantics are limited to the two observed real blobs and auditable local layout definitions.",
                     "The 16-byte 0x8c01 payload is retained only by envelope SHA; its business meaning is unknown.",
                     "CPU metadata, trace configuration, boot identity, event CPU domain and process identity are separate domains."],
        "limitations": ["No generic V3 event, threadmap, stackshot, compression, unknown-tag, or App attribution support.",
                        "events_decoded=0 describes this metadata-only blob, not a complete decoded V3 event stream."]
    }
    if len(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")) > limits.output_bytes:
        _fail("budget_exceeded", "V3 metadata output budget exceeded")
    return result
