"""One-shot network attribution evidence for a bound WeChat host process."""
import asyncio
from collections import Counter
from contextlib import suppress

from . import pcapd_sample
from .frame_trace_source import _StopRequested, bounded
from .network_state_sidecar import paired_usb
from .network_source import _counter_state
from .transport import TransportError

APP_ID = "com.tencent.xin"
FLAG = "wechat_network_attribution_enabled"
WINDOW_S = 2
CONNECT_S = 1.5
CLOSE_S = 1.0
SNAPSHOT_S = 1.0
STARTUP_RESERVE_S = 1
PACKET_LIMIT = 512
FRAME_LIMIT = 64 << 10
BYTE_LIMIT = 1 << 20
CANDIDATE_LIMIT = 8
FIELDS = ("net.rx.bytes", "net.tx.bytes")


def requested(config):
    return (config["app_id"] == APP_ID and config.get(FLAG) is True
            and config["continuous"]["sources"]["network"]["enabled"] is True)


def main_process_scope(pid, status="not_requested"):
    return {"format": "ios-wechat-network-attribution-v1", "status": status,
            "scope": "wechat_main_process_only", "coverage": "partial", "host_pid": pid,
            "queried_pids": [pid], "observed_members": [], "members_omitted": 0,
            "host_total_available": False, "miniapp_attribution": "unproven",
            "aggregation": "host_exclusivity_and_counter_overlap_unverified"}


def _valid_pid(pid):
    return type(pid) is int and 0 < pid < 2**31


def _instances(rows, pids, instance_key):
    candidates = {}
    seen = set()
    if not isinstance(rows, list) or len(rows) > 4096:
        return candidates
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = row.get("pid")
        if not _valid_pid(pid) or pid not in pids:
            continue
        if pid in seen:
            candidates.pop(pid, None)
        else:
            seen.add(pid)
            key = instance_key(row)
            if key:
                candidates[pid] = key
    return candidates


def _summarize(host, pairs, before, after, instance_key):
    matched = sorted(pid for pid, epid in pairs if epid == host and pid != host)
    pids = {host, *matched[:CANDIDATE_LIMIT]}
    initial = _instances(before, pids, instance_key)
    final = _instances(after, pids, instance_key)
    same_host = bool(initial.get(host) and final.get(host) == initial[host])
    conflicts = Counter()
    unlabelled = Counter()
    for (pid, epid), count in pairs.items():
        if epid != host:
            (conflicts if _valid_pid(epid) else unlabelled)[pid] += count
    members = []
    for pid in matched[:CANDIDATE_LIMIT]:
        key = initial.get(pid)
        stable = bool(key and final.get(pid) == key)
        if not same_host:
            reason = "host_instance_unconfirmed"
        elif not stable:
            reason = "member_instance_missing_or_changed"
        elif conflicts[pid]:
            reason = "other_effective_pid_observed"
        else:
            reason = "host_exclusivity_unproven"
        members.append({"pid": pid, "effective_pid": host, "matching_headers": pairs[pid, host],
                        "other_effective_pid_headers": conflicts[pid], "unlabelled_headers": unlabelled[pid],
                        "instance_key": key if stable else None,
                        "association": "observed_pid_epid_for_same_instance" if same_host and stable
                                       else "instance_unconfirmed",
                        "included_in_counters": False, "exclusion_reason": reason})
    return {"observed_members": members, "members_omitted": len(matched) - len(members),
            "host_headers": pairs[host, host], "host_instance_confirmed": same_host}


async def _scan(client, stop_event):
    sample = pcapd_sample.empty_sample(None, window_s=WINDOW_S, packet_limit=PACKET_LIMIT,
                                       frame_byte_limit=FRAME_LIMIT, framed_byte_limit=BYTE_LIMIT)
    pairs = Counter()
    unsettled = []
    service = connection = None
    status = "observed"
    cancelled = False

    def observe(pid, epid):
        if _valid_pid(pid):
            pairs[pid, epid] += 1

    try:
        service = pcapd_sample.preflight()(client)
        await bounded(service.connect(), CONNECT_S, stage="wechat_network_pcapd_open",
                      unsettled=unsettled, stop_event=stop_event)
        connection = service.service
        await bounded(pcapd_sample.collect(connection, sample, observe_pid_epid=observe),
                      WINDOW_S + .25, stage="wechat_network_pcapd_read", unsettled=unsettled, stop_event=stop_event)
    except _StopRequested:
        status = "stopped"
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception as exc:
        status = "probe_failed"
        sample["failure_type"] = type(exc).__name__
    finally:
        if service is not None:
            writer = getattr(connection, "writer", None)
            transport = getattr(writer, "transport", None)
            socket = getattr(connection, "socket", None)
            try:
                await bounded(service.close(), CLOSE_S, stage="wechat_network_pcapd_close", unsettled=unsettled)
            except (Exception, asyncio.CancelledError) as exc:
                if transport is not None:
                    with suppress(Exception):
                        transport.abort()
                if socket is not None:
                    with suppress(Exception):
                        socket.close()
                status = "probe_close_unconfirmed"
                if isinstance(exc, asyncio.CancelledError) and not cancelled:
                    raise
    if unsettled:
        status = "probe_close_unconfirmed"
    selected = ("window_s", "packet_limit", "frame_byte_limit", "framed_byte_limit", "frames_decoded",
                "invalid_frames", "requested_read_bytes", "completed_read_bytes", "end_reason", "failure_type")
    return status, pairs, {key: sample[key] for key in selected if key in sample}


async def prepare(config, pid, *, client, stop_event, before, snapshot, instance_key, accepted, startup_remaining):
    report = main_process_scope(pid)
    if not requested(config):
        return report
    transport = config["transport"]
    if transport["kind"] != "usb" or not paired_usb(client, transport["serial"]):
        return {**report, "status": "metadata_unavailable_for_transport"}
    if config.get("synthetic") is True or not accepted:
        return {**report, "status": "explicit_owned_target_binding_required"}
    if stop_event is not None and stop_event.is_set():
        return {**report, "status": "stopped"}
    if startup_remaining < CONNECT_S + WINDOW_S + CLOSE_S + SNAPSHOT_S + STARTUP_RESERVE_S + .5:
        return {**report, "status": "startup_budget_unavailable"}
    status, pairs, probe = await _scan(client, stop_event)
    report.update(status=status, probe=probe)
    if status != "observed":
        return report
    if not any(epid == pid and member != pid for member, epid in pairs):
        return {**report, "status": "no_helper_association_observed", "host_headers": pairs[pid, pid]}
    unsettled = []
    try:
        after = await bounded(snapshot(), SNAPSHOT_S, stage="wechat_network_instance_recheck",
                              unsettled=unsettled, stop_event=stop_event)
    except _StopRequested:
        return {**report, "status": "stopped"}
    except Exception as exc:
        report["snapshot_failure_type"] = type(exc).__name__
        after = []
    if unsettled:
        raise TransportError("cleanup_failed", "WeChat network instance recheck did not settle")
    report.update(_summarize(pid, pairs, before, after, instance_key))
    report["status"] = ("associated_helpers_unmerged" if report["host_instance_confirmed"]
                        else "instance_recheck_unconfirmed")
    return report


class MainProcessDeltas:
    """Diagnostic deltas within adjacent validated samples of one host instance."""
    def __init__(self):
        self.previous = {}

    def clear(self):
        self.previous.clear()

    def update(self, record, instance, entry, *, warmup):
        result = {}
        for field in FIELDS:
            value = _counter_state(record, field)[0]
            before = self.previous.get(field)
            stamp, seq = entry["observed_host_perf_ns"], entry["source_seq"]
            delta = None
            if before is not None and (seq <= before[1] or stamp <= before[2]):
                status = "duplicate_or_out_of_order"
            elif warmup or instance is None or value is None:
                self.previous.pop(field, None)
                status = "warmup" if warmup else "missing"
            else:
                self.previous[field] = (instance, seq, stamp, value)
                if before is None:
                    status = "initial"
                elif before[0] != instance:
                    status = "instance_changed"
                elif before[1] + 1 != seq:
                    status = "discontinuous"
                elif value < before[3]:
                    status = "counter_reset"
                else:
                    status = "continuous"
                    delta = value - before[3]
            result[field] = {"status": status, "delta_bytes": delta}
            if status == "continuous":
                result[field].update(begin_host_perf_ns=before[2], end_host_perf_ns=entry["observed_host_perf_ns"])
        return result
