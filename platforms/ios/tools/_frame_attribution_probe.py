"""Keep selected identity and object evidence for the standalone paired probe."""
import asyncio
from collections import Counter
import time

from perfcollectios.frame_trace_domains import LIFECYCLE
from perfcollectios.frame_trace_identity import target_stackshot_identity
from perfcollectios.frame_trace_messages import STACKSHOT

MAX_LIFECYCLE = 2048
MAX_STACKSHOTS = 2
ACTIVITY_BYTES = 16 << 20
ACTIVITY_MESSAGES = 512


class IdentityEvidence:
    def __init__(self, target_pid, system_pid=None):
        self.pids = {label: pid for label, pid in (('target', target_pid), ('system', system_pid)) if pid}
        self.lifecycle = []
        self.stackshots = []
        self.counts = Counter()

    def observe(self, event):
        rule = LIFECYCLE.get(event['eventid'])
        if rule is None:
            return
        self.counts[rule[0]] += 1
        if event['function_qualifier'] != 0:
            self.counts['qualified_lifecycle'] += 1
            return
        if len(self.lifecycle) >= MAX_LIFECYCLE:
            self.counts['lifecycle_omitted'] += 1
            return
        kind, tid_field, pid_field = rule
        subject = event['args'][0] if tid_field == 'args[0]' else event['tid']
        pid = None if pid_field is None else event['args'][int(pid_field[5])]
        self.lifecycle.append({'kind': kind, 'subject_tid': str(subject), 'pid_candidate': pid,
                               'raw_cpuid': event['raw_cpuid'], 'tick': str(event['native_ticks']),
                               'record_seq': event['record_seq']})

    def observe_message(self, block, ref):
        if not block.startswith(STACKSHOT):
            return
        self.counts['natural_stackshots'] += 1
        if len(self.stackshots) >= MAX_STACKSHOTS:
            self.counts['stackshots_omitted'] += 1
            return
        snapshot = {'chunk_seq': ref['seq'], 'chunk_sha256': ref['sha256'], 'roles': {}}
        self.stackshots.append(snapshot)
        for role, pid in self.pids.items():
            try:
                parsed = target_stackshot_identity(block, ref, target_pid=pid, max_threads=512)
            except Exception as exc:
                snapshot['roles'][role] = {'pid': pid, 'status': getattr(exc, 'code', type(exc).__name__)}
                continue
            task = parsed['target_task']
            snapshot['roles'][role] = {'pid': pid, 'status': 'observed' if task else 'missing',
                'task_unique_pid': str(task['ts_unique_pid']) if task else None,
                'threads': [str(row['tid']) for row in parsed['threads']]}

    def project(self, candidates):
        tids = {row['tid'] for row in candidates}
        snapshots = []
        for snapshot in self.stackshots:
            roles = {}
            for label, role in snapshot['roles'].items():
                roles[label] = {k: v for k, v in role.items() if k != 'threads'}
                if 'threads' in role:
                    roles[label].update(thread_count=len(role['threads']),
                                        candidate_tid_matches=sorted(tids.intersection(role['threads'])))
            snapshots.append({**snapshot, 'roles': roles})
        lifecycle = [row for row in self.lifecycle if row['subject_tid'] in tids or row['pid_candidate'] in self.pids.values()]
        return {'counts': dict(self.counts), 'natural_stackshots': snapshots,
                'lifecycle_rows': lifecycle, 'lifecycle_layout': 'candidate_rules_not_device_abi',
                'tid_match_scope': 'numeric_match_only_unverified_source_namespace'}


def _object_key_counts(candidates, activity_rows):
    candidate_pairs = Counter(tuple(row['raw_args'][:2]) for row in candidates if len(row.get('raw_args', ())) >= 2)
    inserts, samples = Counter(), Counter()
    for row in activity_rows:
        fields = row['fields']
        if row['event'] == 'ImageQueueInsert':
            inserts[(str(fields['sampleGeneration']), str(fields['surfaceID']))] += 1
        elif row['event'] == 'ImageQueueSample':
            samples[(str(fields['updateSeed']), str(fields['surfaceID']))] += 1
    return candidate_pairs, inserts, samples


def compare_object_keys(candidates, activity_rows, *, coverage_blockers=(), observed_prefix=None):
    """Look for exact equality in the overlap, but check reuse across the accepted prefix."""
    overlap = _object_key_counts(candidates, activity_rows)
    prefix = overlap if observed_prefix is None else _object_key_counts(*observed_prefix)

    def compare(left_index, right_index):
        left, right = overlap[left_index], overlap[right_index]
        all_left, all_right = prefix[left_index], prefix[right_index]
        shared = left.keys() & right.keys()
        unique = sum(all_left[key] == all_right[key] == 1 for key in shared)
        overlap_unique = sum(left[key] == right[key] == 1 for key in shared)
        if not left or not right:
            disposition = 'missing_input'
        elif not shared:
            disposition = ('inconclusive_incomplete_coverage' if coverage_blockers
                           else 'no_exact_overlap_in_observed_prefix')
        else:
            disposition = 'candidate_equality' if unique else 'ambiguous_equality'
        return {'left_distinct': len(left), 'right_distinct': len(right), 'exact_pairs': len(shared),
                'unique_both': unique, 'ambiguous': len(shared) - unique, 'disposition': disposition,
                'overlap_unique_both': overlap_unique,
                'hypothesis_eliminated': False,
                'examples': [list(key) for key in sorted(shared)[:8]]}

    return {'candidate_arg0_arg1_to_target_insert_generation_surface': compare(0, 1),
            'candidate_arg0_arg1_to_system_sample_seed_surface': compare(0, 2),
            'target_insert_to_system_sample_generation_seed_surface': compare(1, 2),
            'uniqueness_scope': 'all_accepted_typed_rows_in_capture_prefix',
            'verified_object_edges': 0, 'clock_identity_verified': False}


def audit_activity_clocks(rows, time_mappings, kdebug_timebase):
    """Compare rate ratios and order within raw Activity groups, without bridging epochs."""
    mappings = {item['source_seq']: item for item in time_mappings}
    referenced, missing = Counter(), Counter()
    groups = {}
    regressions = Counter()
    for row in rows:
        event = row['event']
        epoch = row.get('time_mapping_seq')
        if epoch not in mappings:
            missing[event] += 1
            continue
        referenced[epoch] += 1
        # FrameUpdate's identifier can be per occurrence; use emitter and scope for order.
        group = (event, row['pid'], row['scope_hex'], epoch)
        if event != 'FrameUpdate':
            group += (row['identifier_hex'], row['fields'].get('queueGeneration'))
        tick = int(row['native_tick'])
        if tick < groups.get(group, tick):
            regressions[event] += 1
        groups[group] = tick

    ratios = []
    for seq, count in sorted(referenced.items()):
        mapping = mappings[seq]
        numerator, denominator = mapping['ns_numerator'], mapping['ns_denominator']
        same = None
        if kdebug_timebase is not None:
            same = numerator * kdebug_timebase[1] == denominator * kdebug_timebase[0]
        ratios.append({'time_mapping_seq': seq, 'rows': count, 'same_ns_per_tick_as_kdebug': same})
    return {'referenced_activity_mappings': ratios, 'missing_mapping_rows_by_event': dict(missing),
            'activity_tick_regressions_by_event': dict(regressions),
            'activity_order_groups': len(groups), 'common_device_epoch_verified': False}


def audit_paired_capture(result):
    candidate = result.get('candidate', {})
    activity = result['activity_witness']
    counts = activity['observation_counts']
    blockers = []
    if result.get('unsettled_stages'):
        blockers.append('probe_calls_unsettled')
    if result.get('messages', {}).get('unsupported_embedded_streams'):
        blockers.append('kdebug_embedded_streams_unparsed')
    if result.get('kdebug_transport_fault'):
        blockers.append('kdebug_transport_fault')
    if result['end_reason'] != 'duration_limit' or result.get('error'):
        blockers.append('kdebug_read_incomplete')
    if result['tail_integrity'] != 'confirmed_drained' or candidate.get('loss_coverage') != 'confirmed':
        blockers.append('kdebug_tail_or_loss_unverified')
    if result.get('decoder', {}).get('status') != 'complete' or candidate.get('counts', {}).get('loss_notifications'):
        blockers.append('kdebug_decode_or_loss')
    if activity['reason'] != 'duration_limit' or activity.get('reader_unsettled'):
        blockers.append('activity_read_incomplete')
    if (activity.get('stop_integrity') != 'local_cancel_reply_and_queues_drained'
            or activity.get('stop_discarded_messages') != 0 or activity.get('source_error_seen') is not False):
        blockers.append('activity_tail_incomplete')
    vm = activity.get('decoder', {}).get('vm', {})
    if (vm.get('carry_bytes') != 0 or vm.get('error_code') != 0 or activity.get('detail_rows_omitted') != 0
            or counts.get('evidence_byte_limit') or counts.get('unknown_formats_omitted')
            or activity['unknown_formats']
            or any(value and '.' in key and not key.endswith('.exact_profile_fields') for key, value in counts.items())):
        blockers.append('activity_decode_or_projection_incomplete')
    if any(result.get(role, {}).get('instance_matches_after') is not True for role in ('target', 'system')):
        blockers.append('process_instance_unverified')

    boundaries = (result.get('kdebug_started_host_perf_ns'), activity.get('first_read_host_perf_ns'),
                  result.get('kdebug_reads_ended_host_perf_ns'), activity.get('end_host_perf_ns'))
    candidates, rows = [], []
    if all(type(value) is int for value in boundaries) and max(boundaries[:2]) < min(boundaries[2:]):
        begin, end = max(boundaries[:2]), min(boundaries[2:])

        def screen(records, field):
            if any(type(row.get(field)) is not int for row in records):
                blockers.append(f'missing_{field}')
            return [row for row in records if type(row.get(field)) is int and begin <= row[field] <= end]

        candidates = screen(candidate.get('events', []), 'host_received_perf_ns')
        rows = screen(activity['rows'], 'host_observed_perf_ns')
    else:
        blockers.append('host_receipt_overlap_unverified')
    clocks = audit_activity_clocks(rows, activity.get('time_mappings', []), candidate.get('timebase_ns_per_tick'))
    return {**compare_object_keys(candidates, rows, coverage_blockers=blockers,
                                  observed_prefix=(candidate.get('events', []), activity['rows'])),
            'clock_witness': clocks,
            'coverage_blockers': blockers, 'candidate_rows_in_host_overlap': len(candidates),
            'activity_rows_in_host_overlap': len(rows), 'overlap_basis': 'host_receipt_screening_only'}


class ActivityWitness:
    def __init__(self, dvt, target, system):
        from perfcollectios.continuous_sources import TapSource
        from perfcollectios.frame_queue_evidence import QueueEvidence
        from tools.probe_frame_emitters import AuditDecoder

        self.adapter = TapSource(dvt, 'app_frames', read_gate_wait_s=.25)
        self.evidence = QueueEvidence()
        self.decoder = AuditDecoder(target, [target, system])
        try:
            self.decoder.enable_queue_evidence(target, system, self.evidence.accept)
        except BaseException:
            self.decoder.close()
            raise
        self.receipt = {'bytes': 0, 'messages': 0, 'reason': 'not_started'}
        self.reader_unsettled = False

    async def collect(self, deadline, stop):
        from perfcollectios import activity_frame_probe as probe
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping

        self.receipt['first_read_host_perf_ns'] = time.perf_counter_ns()
        try:
            window = asyncio.timeout_at(deadline)
            async with window:
                for seq in range(1, ACTIVITY_MESSAGES + 1):
                    if stop.is_set():
                        self.receipt['reason'] = 'stop_requested'
                        break
                    kind, payload, observed = await self.adapter.read()
                    if self.reader_unsettled:
                        self.receipt['reason'] = 'activity_reader_unsettled'
                        break
                    self.receipt['messages'] = seq
                    if kind == 'data':
                        self.receipt['bytes'] += len(payload)
                        if self.receipt['bytes'] > ACTIVITY_BYTES:
                            self.receipt['reason'] = 'activity_byte_limit'
                            break
                        if payload.startswith(b'bplist'):
                            values = _parse_time_mapping(payload)
                            if values is not None:
                                self.evidence.mapping(seq, probe._time_mapping_from_raw(values))
                        else:
                            self.evidence.payload(seq, payload)
                            begin = len(self.evidence.rows)
                            self.decoder.feed(payload, seq)
                            for row in self.evidence.rows[begin:]:
                                row['host_observed_perf_ns'] = observed
                    elif kind == 'plist':
                        self.evidence.mapping(seq, probe._time_mapping_from_decoded(payload))
                else:
                    self.receipt['reason'] = 'activity_message_limit'
        except TimeoutError:
            self.receipt['reason'] = 'duration_limit' if window.expired() else 'activity_read_timeout'
        except asyncio.CancelledError:
            self.receipt['reason'] = 'activity_reader_cancelled'
            raise
        except Exception as exc:
            self.receipt.update(reason='activity_read_failed', error_type=type(exc).__name__)
        finally:
            self.receipt['end_host_perf_ns'] = time.perf_counter_ns()

    async def close(self):
        from tools.probe_frame_emitters import drain_activity

        try:
            closing = asyncio.create_task(self.adapter.stop_receiving())
            try:
                if self.adapter.session is not None and not self.reader_unsettled:
                    discarded, ended = await drain_activity(self.adapter, closing)
                    self.receipt.update(stop_discarded_messages=discarded, stop_queue_ended=ended)
                await closing
            finally:
                if not closing.done():
                    closing.cancel()
                await asyncio.wait((closing,), timeout=.05)
                if closing.done() and not closing.cancelled():
                    closing.exception()
                termination = self.adapter.cleanup() or {}
                self.receipt['stop_integrity'] = (termination.get('integrity') or {}).get('status')
                self.receipt['source_error_seen'] = bool(termination.get('source_error'))
        finally:
            try:
                self.receipt['decoder'] = self.decoder.summary()
                self.receipt['detail_rows_omitted'] = self.decoder.counts.detail_omitted
            finally:
                self.decoder.close()

    def project(self):
        return {**self.receipt, 'reader_unsettled': self.reader_unsettled,
                'time_mappings': self.evidence.mappings,
                'observation_counts': dict(self.evidence.counts), 'rows': self.evidence.rows,
                'unknown_formats': list(self.evidence.unknown_formats.values())}
