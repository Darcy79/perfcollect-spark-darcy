"""Bounded reader for the pinned pcapd service, retaining packet metadata only."""
import asyncio
from collections import Counter
import hashlib
from importlib.metadata import version
from pathlib import Path
import plistlib
import struct
import time

CELLULAR = 0xFF
PCAPD_SHA256 = '9e5bb81c63a2d281a7b57271244fac586d1c83d755b1c4c5156e45c7441bdbe6'
# pcapd version 2 fixed fields. Skip interface and process names. The PID
# fields use little endian; lengths, timestamp, and the framing prefix use big endian.
HEADER_BYTES = 95
INTERFACE_FAMILIES = (b'pdp_ip', b'anpi', b'utun', b'ipsec', b'en', b'lo', b'bridge')
DIAGNOSTIC_COMMS = frozenset((b'remoted', b'DTServiceHub', b'debugserver', b'lockdownd', b'pcapd'))


def packet_fields(raw):
    if type(raw) is not bytes or len(raw) < HEADER_BYTES:
        raise ValueError('pcapd packet header is missing')
    header_len, version, packet_len, interface_type = struct.unpack_from('>IBIB', raw)
    if version != 2 or not HEADER_BYTES <= header_len <= len(raw) or len(raw) - header_len != packet_len:
        raise ValueError('Unsupported pcapd packet shape')
    pid = struct.unpack_from('<I', raw, 41)[0]
    epid = struct.unpack_from('<I', raw, 66)[0]
    seconds, micros = struct.unpack_from('>II', raw, 87)
    native_us = seconds * 1_000_000 + micros if seconds > 0 and micros < 1_000_000 else None
    return interface_type, packet_len, pid, epid, native_us


def empty_sample(target_pid, *, window_s, packet_limit, frame_byte_limit, framed_byte_limit):
    return {'window_s': window_s, 'packet_limit': packet_limit, 'frame_byte_limit': frame_byte_limit,
            'framed_byte_limit': framed_byte_limit, 'frames_decoded': 0, 'invalid_frames': 0,
            'completed_read_bytes': 0, 'requested_read_bytes': 0, 'end_reason': 'not_started',
            'target_pid': target_pid, 'target_semantics': 'packet_pid_field_match_only' if target_pid else None,
            'by_interface_type': []}


async def collect(service, result, *, stop_at_cellular=False, profile_background=False,
                  candidate_packet_limit=None, observe_pid_epid=None):
    rows = {}
    interface_families = Counter()
    interface_types = Counter()
    diagnostic_name_hits = 0
    diagnostic_skipped = diagnostic_skipped_bytes = candidates = 0
    reading = 'prefix'
    result['start_host_perf_ns'] = time.perf_counter_ns()

    async def read(size):
        result['requested_read_bytes'] += size
        data = await service.recvall(size)
        if len(data) != size:
            raise EOFError('Short pcapd service read')
        result['completed_read_bytes'] += size
        return data

    try:
        deadline = asyncio.get_running_loop().time() + result['window_s']
        async with asyncio.timeout_at(deadline):
            for _ in range(result['packet_limit']):
                reading = 'prefix'
                if asyncio.get_running_loop().time() >= deadline:
                    result['end_reason'] = 'window_elapsed'
                    break
                if result['requested_read_bytes'] + 4 > result['framed_byte_limit']:
                    result['end_reason'] = 'framed_byte_budget'
                    break
                size = struct.unpack('>I', await read(4))[0]
                if not 0 < size <= result['frame_byte_limit']:
                    result['end_reason'] = 'frame_size_rejected'
                    result['rejected_frame_length'] = size
                    break
                if result['requested_read_bytes'] + size > result['framed_byte_limit']:
                    result['end_reason'] = 'framed_byte_budget'
                    result['rejected_frame_length'] = size
                    break
                reading = 'body'
                body = await read(size)
                stamp = time.perf_counter_ns()
                try:
                    raw = plistlib.loads(body)
                    fields = packet_fields(raw)
                    if observe_pid_epid is not None and fields[1] > 0:
                        name = raw[25:41].partition(b'\0')[0]
                        if name == b'en0' or (name.startswith(b'pdp_ip') and name[6:].isdigit()):
                            observe_pid_epid(fields[2], fields[3])
                    diagnostic = False
                    if profile_background or candidate_packet_limit is not None:
                        diagnostic = (raw[45:62].partition(b'\0')[0] in DIAGNOSTIC_COMMS or
                                      raw[70:87].partition(b'\0')[0] in DIAGNOSTIC_COMMS)
                    if profile_background:
                        interface_types[fields[0]] += 1
                        name = raw[25:41].partition(b'\0')[0]
                        family = next((prefix.decode('ascii') for prefix in INTERFACE_FAMILIES
                                       if name.startswith(prefix) and name[len(prefix):].isdigit()), 'other')
                        interface_families[family] += 1
                        diagnostic_name_hits += int(diagnostic)
                except (ValueError, OverflowError, plistlib.InvalidFileException):
                    result['invalid_frames'] += 1
                    result['end_reason'] = 'unsupported_frame'
                    break
                finally:
                    del body
                    raw = None
                interface_type, packet_len, pid, epid, native_us = fields
                result['frames_decoded'] += 1
                if candidate_packet_limit is not None:
                    if diagnostic:
                        diagnostic_skipped += 1
                        diagnostic_skipped_bytes += size + 4
                        continue
                    candidates += 1
                if packet_len == 0:
                    if candidates == candidate_packet_limit:
                        result['end_reason'] = 'packet_budget'
                        break
                    continue
                row = rows.setdefault(interface_type, {'interface_type': interface_type, 'packets': 0,
                    'first_host_perf_ns': stamp, 'first_device_epoch_us': None, 'last_device_epoch_us': None,
                    'target_pid_matches': 0, 'target_epid_matches': 0, 'target_either_matches': 0})
                row['packets'] += 1
                row['last_host_perf_ns'] = stamp
                if native_us is not None:
                    if row['first_device_epoch_us'] is None:
                        row['first_device_epoch_us'] = native_us
                    row['last_device_epoch_us'] = native_us
                target = result['target_pid']
                if target is not None:
                    row['target_pid_matches'] += pid == target
                    row['target_epid_matches'] += epid == target
                    row['target_either_matches'] += pid == target or epid == target
                if stop_at_cellular and interface_type == CELLULAR:
                    result['end_reason'] = 'cellular_observed'
                    break
                if candidates == candidate_packet_limit:
                    result['end_reason'] = 'packet_budget'
                    break
            else:
                result['end_reason'] = 'scan_packet_budget' if candidate_packet_limit is not None else 'packet_budget'
    except TimeoutError:
        result['end_reason'] = 'window_elapsed' if reading == 'prefix' else 'window_elapsed_mid_frame'
    except Exception as exc:
        result.update(end_reason='read_failed', read_error_type=type(exc).__name__)
    finally:
        result['end_host_perf_ns'] = time.perf_counter_ns()
        result['by_interface_type'] = [rows[key] for key in sorted(rows)]
        cellular = rows.get(CELLULAR)
        result['cellular_traffic'] = 'observed' if cellular else 'unknown'
        result['target_cellular_traffic'] = ('observed_pid_field_match' if cellular and cellular['target_either_matches']
                                             else 'unknown' if result['target_pid'] else None)
        if candidate_packet_limit is not None:
            result.update(candidate_packet_limit=candidate_packet_limit, candidate_frames=candidates,
                          diagnostic_frames_skipped=diagnostic_skipped,
                          diagnostic_framed_bytes=diagnostic_skipped_bytes)
        if profile_background:
            result['interface_family_counts'] = dict(interface_families)
            result['decoded_interface_types'] = interface_types
            result['diagnostic_comm_header_hits'] = diagnostic_name_hits


def preflight():
    from pymobiledevice3.services import pcapd

    if version('pymobiledevice3') != '11.32.0':
        raise ValueError('pcapd probe requires pymobiledevice3 11.32.0')
    with Path(pcapd.__file__).open('rb') as source:
        digest = hashlib.sha256(source.read(32 * 1024 + 1)).hexdigest()
    if digest != PCAPD_SHA256:
        raise ValueError('pcapd source differs from the reviewed SDK')
    return pcapd.PcapdService
