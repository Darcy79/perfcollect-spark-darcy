"""Project explicitly scoped WeChat queue rates from a bounded Activity receipt."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path

MAX_INPUT_BYTES = 4 << 20
MAX_ROWS = 4096
NS_PER_SECOND = 1_000_000_000
SAMPLE_RATE = 'fps.wechat_host_queue_sample'
UPDATE_RATE = 'fps.wechat_host_linked_system_update'


def index_rows(rows, key):
    result = defaultdict(list)
    for row in rows:
        result[key(row)].append(row)
    return result


def tick(row):
    value = int(row['native_tick'])
    if not 0 <= value < 2**64:
        raise ValueError('Activity tick outside uint64')
    return value


def queue_key(row, generation_field):
    return (row['scope_hex'], row['identifier_hex'], row['time_mapping_seq'],
            row['fields'][generation_field], row['fields']['surfaceID'])


def seed_key(row, seed):
    return row['pid'], row['scope_hex'], row['time_mapping_seq'], seed


def row_ref(row):
    return [row['source_seq'], row['native_row'], row['source_payload_sha256']]


def rate(value, reason=None):
    return {'value': value, 'unit': 'fps', 'availability': 'observed' if value is not None else 'unknown',
            'quality': 'observed_prefix' if value is not None else 'missing', 'reason': reason}


def window(samples, boundary, begin, end, mapping, updates):
    numerator, denominator = mapping['ns_numerator'], mapping['ns_denominator']
    linked = [updates.get(seed_key(row, row['fields']['updateSeed'])) for row in (*samples, boundary)]
    observed_updates = sum(row is not None for row in linked[:-1])
    update_rate = None
    reason = 'incomplete_unique_frameupdate_coverage'
    if all(row is not None for row in linked):
        update_ticks = [tick(row) for row in linked]
        if all(a < b for a, b in zip(update_ticks, update_ticks[1:])):
            elapsed = (update_ticks[-1] - update_ticks[0]) * numerator
            update_rate = len(samples) * NS_PER_SECOND * denominator / elapsed
            reason = None
        else:
            reason = 'non_increasing_frameupdate_ticks'
    return {'begin_sample_tick': str(begin), 'end_sample_tick_exclusive': str(end),
            'sample_rows': len(samples), 'linked_update_rows': observed_updates,
            'sample_first_ref': row_ref(samples[0]), 'sample_boundary_ref': row_ref(boundary),
            'update_first_ref': row_ref(linked[0]) if linked[0] else None,
            'update_boundary_ref': row_ref(linked[-1]) if linked[-1] else None,
            'metrics': {SAMPLE_RATE: rate(len(samples) * NS_PER_SECOND * denominator / ((end - begin) * numerator)),
                        UPDATE_RATE: rate(update_rate, reason)}}


def project_queue_rates(receipt, host_pid, system_pid):
    if (receipt.get('format') != 'perfcollectios-activity-emitter-counts-v1'
            or receipt.get('status') != 'complete'
            or receipt.get('activity_stop_integrity') != 'local_cancel_reply_and_queues_drained'
            or receipt.get('unsettled_sdk_call') is not False or receipt.get('source_error_seen')
            or receipt.get('omitted_candidate_rows') != 0
            or receipt.get('vm', {}).get('error_code') != 0 or receipt.get('vm', {}).get('carry_bytes') != 0):
        raise ValueError('Activity receipt failed local coverage checks')
    after = receipt['queue_identity_after']
    if (host_pid == system_pid or after['all_match'] is not True
            or any(after['matches_by_pid'].get(str(pid)) is not True for pid in (host_pid, system_pid))):
        raise ValueError('Host and system process instances must match after collection')
    roles = {row['pid']: row for row in receipt['process_snapshot']['candidates']}
    if any(roles.get(pid, {}).get('name') != name for pid, name in ((host_pid, 'WeChat'), (system_pid, 'backboardd'))):
        raise ValueError('Unexpected queue role names')
    evidence = receipt['queue_evidence']
    rows = evidence['evidence_rows']
    if (len(rows) > MAX_ROWS or evidence['native_detail_rows_omitted'] != 0
            or evidence['typed_row_counts'].get('evidence_byte_limit')):
        raise ValueError('Activity detail prefix exceeded its budget')
    mappings = {item['source_seq']: item for item in evidence['time_mappings']}
    if len(mappings) != len(evidence['time_mappings']) or not 1 <= len(mappings) <= 8:
        raise ValueError('Invalid Activity time mappings')
    for mapping in mappings.values():
        if any(type(mapping[key]) is not int or not 0 < mapping[key] < 2**32
               for key in ('ns_numerator', 'ns_denominator')):
            raise ValueError('Invalid Activity tick scale')

    inserts = [row for row in rows if row['event'] == 'ImageQueueInsert' and row['pid'] == host_pid]
    samples = [row for row in rows if row['event'] == 'ImageQueueSample' and row['pid'] == system_pid]
    left = index_rows(inserts, lambda row: queue_key(row, 'sampleGeneration'))
    right = index_rows(samples, lambda row: queue_key(row, 'queueGeneration'))
    matches = {key for key in left.keys() & right.keys()
               if len(left[key]) == len(right[key]) == 1 and tick(left[key][0]) < tick(right[key][0])}

    sample_seeds = index_rows(samples, lambda row: seed_key(row, row['fields']['updateSeed']))
    frame_updates = [row for row in rows if row['event'] == 'FrameUpdate' and row['pid'] == system_pid
                     and len(bytes.fromhex(row['identifier_hex'])) == 8]
    frame_seeds = index_rows(frame_updates, lambda row: seed_key(
        row, int.from_bytes(bytes.fromhex(row['identifier_hex'])[4:], 'little')))
    updates = {key: group[0] for key, group in frame_seeds.items()
               if len(group) == len(sample_seeds.get(key, ())) == 1}

    queues = []
    for (scope, identifier, epoch), group in index_rows(
            samples, lambda row: queue_key(row, 'queueGeneration')[:3]).items():
        if epoch not in mappings:
            continue
        mapping = mappings[epoch]
        numerator, denominator = mapping['ns_numerator'], mapping['ns_denominator']
        width = (NS_PER_SECOND * denominator + numerator - 1) // numerator
        windows, pending = [], []
        begin = None
        for row in group:
            current_tick = tick(row)
            key = queue_key(row, 'queueGeneration')
            if key not in matches:
                pending.clear()
                begin = None
                continue
            if pending:
                previous = pending[-1]
                continuous = (current_tick > tick(previous)
                              and row['fields']['queueGeneration'] == previous['fields']['queueGeneration'] + 1)
                if not continuous or current_tick >= begin + 2 * width:
                    pending.clear()
                    begin = None
                elif current_tick >= begin + width:
                    windows.append(window(pending, row, begin, begin + width, mapping, updates))
                    pending.clear()
                    begin += width
            if begin is None:
                begin = current_tick
            pending.append(row)
        queues.append({'scope_hex': scope, 'queue_id_hex': identifier, 'time_mapping_seq': epoch,
                       'timebase_ns_per_tick': [numerator, denominator], 'windows': windows})
    return {'format': 'perfcollectios-wechat-queue-rate-reference-v1', 'host_pid': host_pid, 'system_pid': system_pid,
            'scope': 'wechat_host_queue', 'presentation_verified': False, 'miniapp_attribution_verified': False,
            'stop_discarded_messages': receipt['stop_discarded_messages'], 'host_insert_rows': len(inserts),
            'system_sample_rows': len(samples), 'unique_host_sample_pairs': len(matches),
            'typed_frameupdate_rows': len(frame_updates), 'unique_sample_update_pairs': len(updates),
            'descriptors': {
                SAMPLE_RATE: {'source': 'Activity.CAImageQueue.ImageQueueSample', 'scope': 'wechat_host_queue',
                              'stage': 'system_queue_sample', 'statistic': 'unique_samples_per_native_window_second'},
                UPDATE_RATE: {'source': 'Activity.IOMFBServer.FrameUpdate', 'scope': 'wechat_host_linked_system_update',
                              'stage': 'system_update', 'statistic': 'paired_updates_per_native_elapsed_second'},
            }, 'queues': queues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('receipt', type=Path)
    parser.add_argument('--host-pid', type=int, required=True)
    parser.add_argument('--system-pid', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with args.receipt.open('rb') as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('Activity receipt exceeds the replay budget')
    result = project_queue_rates(json.loads(raw), args.host_pid, args.system_pid)
    result['source_sha256'] = hashlib.sha256(raw).hexdigest()
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
