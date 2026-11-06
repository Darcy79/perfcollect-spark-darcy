"""Bounded SDK-decoded tap packets, retained before container iteration.

This is not DTX wire capture. Container schemas below are explicit supported
contracts, tested with synthetic inputs; device structure still needs evidence.
"""
import base64
import hashlib
import json
import math
import time
from .transport import TransportError
from .capacity import capacity

MAX_NATIVE_BYTES = 512 * 1024
MAX_HEARTBEATS = 256
HEARTBEAT_SUMMARY_RESERVE = 2048  # included within, never added to MAX_NATIVE_BYTES
SECRET_KEYS = {"pairrecord", "pairingrecord", "hostprivatekey", "rootprivatekey", "escrowbag",
               "hostcertificate", "rootcertificate", "devicecertificate"}


def type_name(value):
    return type(value).__module__ + "." + type(value).__qualname__


def is_heartbeat(packet):
    return (type(packet) is dict and set(packet)=={"k","heart"} and
            type(packet["k"]) is int and packet["k"]==8 and
            type(packet["heart"]) is int and 0 <= packet["heart"] < 2**64)


def control_classification(packet):
    """Only device-observed exact shapes; metadata does not add a second record."""
    if is_heartbeat(packet):
        return {"schema":"observed_k8_heart", "clock_unit":"unknown", "performance_sample":False}
    if type(packet) is dict and set(packet)=={"k"} and type(packet["k"]) is int and packet["k"]==1024:
        return {"schema":"observed_k1024_uninterpreted_notice", "meaning":"unknown", "performance_sample":False}
    if type(packet) in (list,tuple) and not packet:
        return {"schema":"empty_batch", "performance_sample":False}
    return None


def encode_native(value, *, sequence_types=(list,tuple), max_nodes=20000):
    """Lossless tagged containers/bytes; explicitly mark redacted/unknown values."""
    nodes = 0
    omissions = []
    def encode(item, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes or depth > 32:
            raise TransportError("budget_exceeded", "Native packet node/depth budget exceeded")
        if item is None or type(item) in (str, int, bool): return item
        if type(item) is float:
            return item if math.isfinite(item) else {"$type":"nonfinite_float", "value":str(item)}
        if type(item) is bytes:
            return {"$type":"bytes", "base64":base64.b64encode(item).decode("ascii")}
        if type(item) in sequence_types:
            if len(item) > max_nodes:
                raise TransportError("budget_exceeded", "Native packet sequence exceeds node budget")
            values = list.__iter__(item) if isinstance(item,list) else tuple.__iter__(item)
            result = [encode(v, depth+1) for v in values]
            if type(item) is list: return result
            if type(item) is tuple: return {"$type":"tuple", "items":result}
            return {"$type":"list_subclass", "python_type":type_name(item), "items":result}
        if type(item) is dict:
            if len(item) > max_nodes:
                raise TransportError("budget_exceeded", "Native packet mapping exceeds node budget")
            pairs = []
            for key, val in item.items():
                encoded_key = encode(key, depth+1)
                if type(key) is str and key.lower() in SECRET_KEYS:
                    omissions.append("secret_key_redacted")
                    encoded_val = {"$type":"redacted"}
                else:
                    encoded_val = encode(val, depth+1)
                pairs.append([encoded_key, encoded_val])
            return {"$type":"dict", "items":pairs}
        omissions.append("unsupported_type:" + type_name(item))
        return {"$type":"unsupported", "python_type":type_name(item)}
    encoded = encode(value)
    return encoded, omissions


class NativePackets:
    def __init__(self, profile="minimal", *, heartbeat_limit=MAX_HEARTBEATS):
        if type(heartbeat_limit) is not int or not 1<=heartbeat_limit<=8192:
            raise ValueError("Heartbeat limit must be bounded at 8192")
        self.heartbeat_limit=heartbeat_limit
        self.capacity = capacity(profile)
        self.records = []
        self.bytes = 0
        self.phase = "tap_start"
        self.last_packet = None
        self.sequence_types = (list,tuple)
        self.sdk_packets_seen = 0
        self.heartbeat_summary = None

    def _summarize_heartbeat(self, packet):
        # Summary retention is explicit, not lossless raw-packet retention. Only
        # this reviewed two-field schema may use it; unknown notices stay raw.
        item = {"sdk_packet_index":self.sdk_packets_seen-1, "phase":self.phase,
                "host_monotonic_ns":time.monotonic_ns(), "packet":dict(packet)}
        raw = json.dumps(item,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":")).encode()
        previous = self.heartbeat_summary
        count = previous["count"]+1 if previous else 1
        chain = previous["chain_sha256"] if previous else "0"*64
        summary = {"schema":"observed_k8_heart", "retention":"summary_only", "raw_history_retained":False,
                   "clock_unit":"unknown", "performance_sample":False,
                   "count":count, "limit":self.heartbeat_limit, "limit_exceeded":count>self.heartbeat_limit,
                   "first":previous["first"] if previous else item, "last":item,
                   "chain_sha256":hashlib.sha256(bytes.fromhex(chain)+raw).hexdigest(),
                   "chain_contract":"sha256(previous_digest_bytes + sorted_compact_utf8_item); initial digest=32 zero bytes"}
        if len(json.dumps(summary,ensure_ascii=False,separators=(",",":")).encode()) > HEARTBEAT_SUMMARY_RESERVE:
            raise TransportError("budget_exceeded", "Heartbeat summary byte reserve exceeded")
        self.heartbeat_summary = summary
        self.last_packet = None  # summarized packets have no full-record sequence
        if count > self.heartbeat_limit:
            raise TransportError("budget_exceeded", "Independent heartbeat count budget exceeded; no sample admitted")

    def record(self, kind, value):
        if kind == "sdk_packet":
            self.sdk_packets_seen += 1
            if is_heartbeat(value):
                self._summarize_heartbeat(value)
                return None
        entry = {"seq":len(self.records), "kind":kind, "phase":self.phase,
                 "host_monotonic_ns":time.monotonic_ns(), "python_type":type_name(value)}
        if kind == "sdk_packet":
            entry["sdk_packet_index"] = self.sdk_packets_seen-1
            classification = control_classification(value)
            if classification is not None: entry["classification"] = classification
        try:
            encoded, omissions = encode_native(value,sequence_types=self.sequence_types,max_nodes=self.capacity.nodes)
            entry.update(value=encoded, complete=not omissions, omissions=omissions)
            # Bound serialization as well as retained evidence; no unbounded repr().
            size = 0
            digest = hashlib.sha256()
            for part in json.JSONEncoder(ensure_ascii=False,allow_nan=False,separators=(",",":")).iterencode(entry):
                raw = part.encode("utf-8")
                size += len(raw)
                digest.update(raw)
                if size > self.capacity.native - HEARTBEAT_SUMMARY_RESERVE - self.bytes or len(self.records) >= 64:
                    raise TransportError("budget_exceeded", "Native packet evidence byte/count budget exceeded")
        except TransportError as exc:
            # Never accept a sample after dropping evidence to fit. Retain an explicit
            # failure descriptor (no partial payload masquerading as complete).
            entry.pop("value",None)
            entry.update(complete=False, omissions=[exc.code], payload_omitted=True, reason=str(exc))
            if len(self.records) < 65: self.records.append(entry)
            raise
        self.bytes += size
        entry["encoded_record_sha256"] = digest.hexdigest()
        self.records.append(entry)
        if kind == "sdk_packet": self.last_packet = entry["seq"]
        if omissions:
            raise TransportError("protocol_error", "Native packet evidence contains redacted or unsupported values; no sample admitted")
        return entry["seq"]

    def snapshot(self):
        summary=dict(self.heartbeat_summary) if self.heartbeat_summary else None
        summary_bytes=len(json.dumps(summary,ensure_ascii=False,separators=(",",":")).encode()) if summary else 0
        return {"format":"sdk-decoded-tagged-packets-v2", "records":list(self.records),
                "encoded_bytes":self.bytes+summary_bytes, "scope":"SDK decoded packets, not DTX wire bytes",
                "sdk_packets_seen":self.sdk_packets_seen, "heartbeat_summary":summary,
                "retention":"full non-heartbeat packets; exact observed heartbeats summarized with count/first/last/hash chain",
                "limits":{"full_records":64,"heartbeat_count":self.heartbeat_limit,"combined_encoded_bytes":self.capacity.native,
                          "heartbeat_summary_reserved_bytes":HEARTBEAT_SUMMARY_RESERVE},
                "container_support":"explicit synthetic-tested schemas; actual device shape must be read from records"}


def install_packet_hook(tap_module):
    original = tap_module.TapMessageChannel.receive_plist
    if getattr(original, "_perfcollect_packet_hook", False): return
    async def receive(channel):
        packet = await original(channel)
        recorder = getattr(channel._service, "_perfcollect_native_packets", None)
        if recorder is not None: recorder.record("sdk_packet", packet)
        return packet
    receive._perfcollect_packet_hook = True
    tap_module.TapMessageChannel.receive_plist = receive


async def iter_packet_rows(tap, recorder):
    count = 0
    while True:
        packet = await tap.channel.receive_plist()  # hook saves before any iteration
        if is_heartbeat(packet):
            continue  # hook charged the independent bounded heartbeat summary
        count += 1
        if count > getattr(recorder,"max_nonheartbeat_packets",64):
            raise TransportError("budget_exceeded", "Bounded non-heartbeat tap packet count exceeded")
        # Unknown-meaning k1024 notices and empty batches remain fully retained
        # and count against the original record/non-heartbeat packet bounds.
        if control_classification(packet) is not None:
            continue
        if type(packet) is dict:
            items = [packet]
        elif type(packet) in recorder.sequence_types:
            items = packet
        else:
            raise TransportError("protocol_error", "Unknown sysmontap packet container",
                                 evidence={"packet_type":type_name(packet), "packet_record":recorder.last_packet})
        if len(items) > 64:
            raise TransportError("budget_exceeded", "Native tap packet has more than 64 items")
        # Registered empty SDK arrays are retained by the hook and yield no row.
        # Validate the entire batch first; a valid first item cannot hide a later
        # malformed item when only one sample was requested.
        for index, item in enumerate(items):
            recorder.record("item", {"packet_record":recorder.last_packet, "index":index,
                                     "item_type":type_name(item)})
            if type(item) is not dict:
                raise TransportError("protocol_error", "Native tap batch item is not a mapping",
                                     evidence={"item_type":type_name(item), "item_index":index,
                                               "packet_record":recorder.last_packet})
            if "Processes" in item:
                if not isinstance(item["Processes"],dict):
                    raise TransportError("protocol_error", "Native Processes is not a mapping")
            elif "System" in item and isinstance(item["System"],(list,tuple)):
                continue
            else:
                raise TransportError("protocol_error", "Unknown native control/row schema; not skipped",
                                     evidence={"item_index":index,"packet_record":recorder.last_packet})
        for index,item in enumerate(items):
            recorder.current_item_index=index
            yield item
