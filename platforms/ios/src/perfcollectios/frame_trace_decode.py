"""Incremental, bounded kdebug v2 decoding without device or network access."""
from dataclasses import dataclass
import hashlib
import struct

from pykdebugparser.kevent import from_kd_buf

RAW_VERSION2 = b"\x00\x02\xaa\x55"
RAW_VERSION3 = b"\x00\x03\xaa\x55"
TRACE_LOST_EVENTS = 0x07020008
V2_ALIGNMENT = 0x1000
RECORD_SIZE = 64
V2_HEADER_SIZE = 284
THREADMAP_SIZE = 32
V2_FIXED = struct.Struct("<IQIIQ")
THREADMAP = struct.Struct("<QI20s")
FRAME_KEYWORDS = ("ca", "render", "display", "hitch", "frame")


class TraceDecodeError(Exception):
    def __init__(self, code, message, evidence=None):
        super().__init__(message)
        self.code = code
        self.evidence = evidence or {}

    def as_dict(self):
        return {"code": self.code, "message": str(self), "evidence": self.evidence}


@dataclass(frozen=True)
class DecodeLimits:
    total_bytes: int = 64 * 1024**2
    feed_bytes: int = 8 * 1024**2
    pending_bytes: int = 8 * 1024**2
    events: int = 1_100_000
    threadmap_entries: int = 65_536
    candidate_ids: int = 4096
    distribution_keys: int = 4096
    samples_per_candidate: int = 4
    work_bytes: int = 64 * 1024
    list_events: int = 4096

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(name + " must be a positive integer")


def _code_map(trace_codes):
    result = {}
    duplicates = set()
    entries = trace_codes.get("entries", []) if isinstance(trace_codes, dict) else []
    if not isinstance(entries, list):
        raise TraceDecodeError("integrity_error", "trace-codes entries must be a list")
    for entry in entries:
        if not isinstance(entry, dict) or type(entry.get("debugid_hex")) is not str \
                or type(entry.get("name")) is not str:
            continue
        try:
            debugid = int(entry["debugid_hex"], 16)
        except ValueError:
            continue
        if not 0 <= debugid <= 0xFFFFFFFF:
            continue
        if debugid in result and result[debugid] != entry["name"]:
            duplicates.add(debugid)
        else:
            result[debugid] = entry["name"]
    return result, duplicates


def extract_timebase(time_config):
    if not isinstance(time_config, dict):
        return None
    numer, denom = time_config.get("numer"), time_config.get("denom")
    if type(numer) is not int or type(denom) is not int or numer <= 0 or denom <= 0:
        return None
    return numer, denom


def ticks_to_nanoseconds(ticks, timebase):
    """Return an exact rational; never route uint64 ticks through float."""
    if type(ticks) is not int or ticks < 0:
        raise ValueError("ticks must be a nonnegative integer")
    if timebase is None:
        return {"status": "unavailable", "native_ticks": ticks, "nanoseconds": None,
                "reason": "missing_or_invalid_timebase"}
    numer, denom = timebase
    numerator = ticks * numer
    quotient, remainder = divmod(numerator, denom)
    return {"status": "exact_integer" if remainder == 0 else "exact_rational",
            "native_ticks": ticks, "nanoseconds": quotient if remainder == 0 else None,
            "rational_nanoseconds": {"numerator": numerator, "denominator": denom},
            "timebase_semantics": "unverified"}


def _keywords(name):
    if name is None:
        return []
    folded = name.casefold()
    return [word for word in FRAME_KEYWORDS if word in folded]


class KdebugV2Decoder:
    """iter_feed consumes one event at a time; feed retains a bounded list API."""

    def __init__(self, *, trace_codes=None, time_config=None, limits=None):
        self.limits = limits or DecodeLimits()
        self.timebase = extract_timebase(time_config)
        self._codes, self._duplicate_codes = _code_map(trace_codes)
        self._buffer = bytearray()
        self._buffer_offset = 0
        self._received = 0
        self._events_offset = None
        self._finished = False
        self._record_seq = 0
        self._threadmap = {}
        self._threadmap_conflicts = set()
        self._threadmap_entries = 0
        self._header = None
        self._feeding = False
        self._poisoned = False

    @property
    def partial_record_bytes(self):
        return len(self._buffer) if self._events_offset is not None and self._buffer_offset >= self._events_offset else 0

    @property
    def decoded_events(self):
        return self._record_seq

    def _fail(self, code, message, **evidence):
        raise TraceDecodeError(code, message, evidence)

    def _parse_prefix(self):
        if self._events_offset is not None:
            return
        if len(self._buffer) < 4:
            return
        magic = bytes(self._buffer[:4])
        if magic == RAW_VERSION3:
            self._fail("unsupported", "kdebug v3 requires its stackshot/tag/block state machine",
                       magic_hex=magic.hex(), supported_versions=[2])
        if magic != RAW_VERSION2:
            self._fail("unsupported", "Unknown kdebug magic or unsupported byte order",
                       magic_hex=magic.hex(), supported_versions=[2])
        if len(self._buffer) >= 8 and struct.unpack_from("<I", self._buffer, 4)[0] > self.limits.threadmap_entries:
            self._fail("budget_exceeded", "Threadmap entry budget exceeded",
                       entries=struct.unpack_from("<I", self._buffer, 4)[0],
                       limit=self.limits.threadmap_entries)
        fixed_end = 4 + V2_HEADER_SIZE
        if len(self._buffer) < fixed_end:
            return
        threads, tod_secs, tod_usecs, flags, tick_frequency = V2_FIXED.unpack_from(self._buffer, 4)
        if not flags & 1:
            self._fail("unsupported", "Non-LP64 kdebug v2 header is not supported", flags=flags)
        if threads > self.limits.threadmap_entries:
            self._fail("budget_exceeded", "Threadmap entry budget exceeded",
                       entries=threads, limit=self.limits.threadmap_entries)
        map_start = fixed_end
        map_end = map_start + threads * THREADMAP_SIZE
        events_offset = (map_end + V2_ALIGNMENT - 1) // V2_ALIGNMENT * V2_ALIGNMENT
        if events_offset > self.limits.total_bytes:
            self._fail("budget_exceeded", "Aligned kdebug prefix exceeds total input budget",
                       events_offset=events_offset)
        if len(self._buffer) < map_end:
            return
        for index in range(threads):
            offset = map_start + index * THREADMAP_SIZE
            tid, raw_pid, raw_name = THREADMAP.unpack_from(self._buffer, offset)
            name = raw_name.split(b"\0", 1)[0].decode("utf-8", errors="backslashreplace")
            pid = 0 if raw_pid == 1 and name == "kernel_task" else raw_pid
            if tid in self._threadmap and self._threadmap[tid] != (pid, name):
                self._threadmap_conflicts.add(tid)
            self._threadmap[tid] = (pid, name)
            self._threadmap_entries += 1
        self._header = {"version": 2, "byte_order": "little", "number_of_threads": threads,
                        "tod_secs": tod_secs, "tod_usecs": tod_usecs, "flags": flags,
                        "tick_frequency": tick_frequency, "events_offset": events_offset}
        self._events_offset = events_offset

    def _identity(self, tid):
        if tid in self._threadmap_conflicts:
            return {"pid": None, "name": None, "source": "kdebug_v2_threadmap",
                    "reason": "conflicting_duplicate_threadmap_entry"}
        mapped = self._threadmap.get(tid)
        if mapped is None:
            return {"pid": None, "name": None, "source": None,
                    "reason": "threadmap_entry_missing"}
        pid, name = mapped
        return {"pid": pid, "name": name, "source": "kdebug_v2_threadmap", "reason": None}

    def _decode_record(self, raw, offset):
        event = from_kd_buf(raw)
        identity = self._identity(event.tid)
        name = self._codes.get(event.debugid)
        name_source = "trace-codes.debugid"
        if name is None and event.debugid != event.eventid:
            name = self._codes.get(event.eventid)
            name_source = "trace-codes.eventid_fallback"
        if event.debugid in self._duplicate_codes or event.eventid in self._duplicate_codes:
            name = None
        matched = _keywords(name)
        return {
            "record_seq": self._record_seq,
            "raw": {"offset": offset, "length": RECORD_SIZE, "format": "kdebug_v2_kd_buf",
                    "offset_space": "logical_kdebug_v2", "sha256": hashlib.sha256(raw).hexdigest()},
            "debugid": event.debugid,
            "debugid_hex": f"0x{event.debugid:08x}",
            "eventid": event.eventid,
            "eventid_hex": f"0x{event.eventid:08x}",
            "function_qualifier": event.func_qualifier,
            "function": ("none", "start", "end", "all")[event.func_qualifier],
            "native_ticks": event.timestamp,
            "clock": {"name": "kdebug_native_ticks", "unit": "native_ticks",
                      "timebase": ({"numer": self.timebase[0], "denom": self.timebase[1]}
                                   if self.timebase else None),
                      "status": "available_unverified" if self.timebase else "unknown"},
            "native_time": ticks_to_nanoseconds(event.timestamp, self.timebase),
            "tid": event.tid,
            "raw_tid": event.tid,
            "pid": identity["pid"],
            "process": identity,
            "cpuid": struct.unpack_from("<I", raw, 52)[0],
            "raw_cpuid": struct.unpack_from("<I", raw, 52)[0],
            "args": list(event.values),
            "raw_args": list(event.values),
            "args_hex": [f"0x{value:016x}" for value in event.values],
            "candidate_name": name,
            "candidate_name_source": name_source if name is not None else None,
            "candidate_name_reason": None if name is not None else "unknown_or_ambiguous_trace_code",
            "candidate": {"matched": bool(matched), "keywords": matched,
                          "stage": None, "status": "unverified",
                          "reason": "Name matching is a review lead, not frame semantics"},
            "loss_notification": event.eventid == TRACE_LOST_EVENTS,
            "host_received_monotonic_ns": None,
            "host_time_reason": "offline_chunk_reference_not_attached",
        }

    def _iter_record_block(self, complete):
        for position in range(0, complete, RECORD_SIZE):
            raw = bytes(self._buffer[position:position+RECORD_SIZE])
            event = self._decode_record(raw, self._buffer_offset+position)
            self._record_seq += 1
            yield event

    def iter_feed(self, data):
        """Fully consume or close this iterator before the next feed. No whole-feed event list."""
        return self._iter_feed(data, self._iter_record_block)

    def _iter_feed(self, data, consume_block):
        if self._finished or self._feeding or self._poisoned:
            self._fail("integrity_error", "Cannot feed a finished decoder")
        if type(data) is not bytes:
            self._fail("integrity_error", "feed requires bytes; no text or object coercion")
        if len(data) > self.limits.feed_bytes:
            self._fail("budget_exceeded", "Single feed budget exceeded",
                       incoming_bytes=len(data), limit=self.limits.feed_bytes)
        if self._received + len(data) > self.limits.total_bytes:
            self._fail("budget_exceeded", "Total input budget exceeded",
                       received_bytes=self._received, incoming_bytes=len(data),
                       limit=self.limits.total_bytes)
        self._feeding = True
        self._received += len(data)

        def records():
            exhausted = False
            try:
                view = memoryview(data)
                for start in range(0, len(data), self.limits.work_bytes):
                    self._buffer.extend(view[start:start+self.limits.work_bytes])
                    self._parse_prefix()
                    if self._events_offset is None:
                        if len(self._buffer) > self.limits.pending_bytes:
                            self._fail("budget_exceeded", "Incomplete prefix budget exceeded", pending_bytes=len(self._buffer))
                        continue
                    prefix_remaining = self._events_offset - self._buffer_offset
                    if prefix_remaining > 0:
                        if len(self._buffer) < prefix_remaining:
                            if len(self._buffer) > self.limits.pending_bytes:
                                self._fail("budget_exceeded", "Incomplete aligned prefix budget exceeded", pending_bytes=len(self._buffer))
                            continue
                        del self._buffer[:prefix_remaining]
                        self._buffer_offset = self._events_offset
                    complete = len(self._buffer) // RECORD_SIZE * RECORD_SIZE
                    allowed = min(complete, (self.limits.events - self._record_seq) * RECORD_SIZE)
                    if allowed:
                        yield from consume_block(allowed)
                    if allowed < complete:
                        self._fail("budget_exceeded", "Decoded event budget exceeded",
                                   events=self._record_seq, limit=self.limits.events)
                    if complete:
                        del self._buffer[:complete]
                        self._buffer_offset += complete
                    if len(self._buffer) > self.limits.pending_bytes:
                        self._fail("budget_exceeded", "Incomplete record buffer budget exceeded", pending_bytes=len(self._buffer))
                exhausted = True
            finally:
                self._feeding = False
                if not exhausted:
                    self._poisoned = True
        return records()

    def feed(self, data):
        """Compatibility list API, capped at list_events. Use iter_feed for large feeds."""
        iterator = self.iter_feed(data)
        result = []
        try:
            for event in iterator:
                if len(result) >= self.limits.list_events:
                    self._fail("budget_exceeded", "List-return event budget exceeded; use iter_feed",
                               limit=self.limits.list_events)
                result.append(event)
        finally:
            iterator.close()
        return result

    def finish(self):
        if self._feeding or self._poisoned:
            self._fail("integrity_error", "Feed iterator was not fully consumed or previously failed")
        if self._finished:
            self._fail("integrity_error", "finish may only be called once")
        self._finished = True
        if self._events_offset is None or self._buffer_offset < self._events_offset:
            self._fail("truncated", "Trace ends inside kdebug header, threadmap, or alignment",
                       received_bytes=self._received, buffered_bytes=len(self._buffer))
        if self._buffer:
            self._fail("truncated", "Trace ends with a partial 64-byte kdebug record",
                       raw_offset=self._buffer_offset, trailing_bytes=len(self._buffer))
        return {"status": "complete", "format": self._header, "received_bytes": self._received,
                "decoded_events": self._record_seq, "record_size": RECORD_SIZE,
                "threadmap_entries": self._threadmap_entries,
                "threadmap_conflicts": sorted(self._threadmap_conflicts),
                "duplicate_trace_code_ids": sorted(self._duplicate_codes),
                "pending_bytes": 0}


class OnlineCandidateSummary:
    """Bounded online aggregation for every event ID, including unknown IDs."""

    def __init__(self, limits=None, *, timebase=None):
        self.limits = limits or DecodeLimits()
        self.timebase = timebase
        self._groups = {}
        self._overflow = 0
        self.total_events = 0
        self.lost_notifications = 0

    def observe(self, event):
        self.total_events += 1
        if event["loss_notification"]:
            self.lost_notifications += 1
        key = event["eventid"]
        group = self._groups.get(key)
        if group is None:
            if len(self._groups) >= self.limits.candidate_ids:
                self._overflow += 1
                return
            group = {"eventid": key, "eventid_hex": event["eventid_hex"],
                     "debugids": {}, "count": 0, "functions": {},
                     "pids": {}, "tids": {}, "first_ticks": event["native_ticks"],
                     "last_ticks": event["native_ticks"], "unknown_attribution": 0,
                     "loss_notifications": 0, "samples": [],
                     "name": event["candidate_name"], "name_source": event["candidate_name_source"],
                     "candidate_match": event["candidate"]["matched"],
                     "keywords": event["candidate"]["keywords"], "stage": None,
                     "semantic_status": "unverified"}
            self._groups[key] = group
        group["count"] += 1
        for mapping, value in ((group["debugids"], event["debugid_hex"]),
                               (group["functions"], event["function"]),
                               (group["pids"], "unknown" if event["pid"] is None else str(event["pid"])),
                               (group["tids"], str(event["tid"]))):
            if value in mapping:
                mapping[value] += 1
            elif len(mapping) < self.limits.distribution_keys:
                mapping[value] = 1
        group["last_ticks"] = event["native_ticks"]
        if event["loss_notification"]:
            group["loss_notifications"] += 1
        if event.get("attribution", {}).get("category") in (None, "unknown"):
            group["unknown_attribution"] += 1
        if len(group["samples"]) < self.limits.samples_per_candidate:
            group["samples"].append({"record_seq": event["record_seq"], "raw": event["raw"],
                                     "debugid_hex": event["debugid_hex"],
                                     "native_ticks": event["native_ticks"], "tid": event["tid"],
                                     "pid": event["pid"], "args": event["args"]})

    def finish(self):
        groups = sorted(self._groups.values(), key=lambda row: row["eventid"])
        for group in groups:
            group["clock"] = {"name": "kdebug_native_ticks", "unit": "native_ticks",
                              "status": "available_unverified" if self.timebase else "unknown"}
            group["first_native_time"] = ticks_to_nanoseconds(group["first_ticks"], self.timebase)
            group["last_native_time"] = ticks_to_nanoseconds(group["last_ticks"], self.timebase)
        return {"total_events": self.total_events, "candidate_ids": len(groups),
                "overflowed_candidate_events": self._overflow,
                "keyword_matched_ids": sum(bool(row["candidate_match"]) for row in groups),
                "keyword_unmatched_or_unknown_ids": sum(not row["candidate_match"] for row in groups),
                "lost_notifications": self.lost_notifications,
                "no_keyword_match_means_no_frame_events": False, "candidates": groups}
