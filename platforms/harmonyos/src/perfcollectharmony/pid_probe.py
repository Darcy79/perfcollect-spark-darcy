"""Plan/evaluate a candidate PID probe offline; never executes or publishes."""
import hashlib
import re

from .core import parse_complete_chunk
from .hdc import build_pid_probe_command, build_pid_inspection_commands
from .hosted_target import host_process_snapshot
from .sampling import SamplingError


def validate_pid_help(help_response):
    """Require complete help advertising the core PID sampling flags."""
    if not help_response.ok or not help_response.output_complete or help_response.output_limited:
        raise ValueError('complete successful observed help required')
    if not all(re.search(r'^\s*' + re.escape(flag) + r'\s+', help_response.stdout, re.M)
               for flag in ('-PID', '-N', '-c', '-r')):
        raise ValueError('candidate flags absent from observed help; no invented PID route')


def pid_probe_plan(apps, host_package, pid, help_response, *, rounds=1, hidumper_help_response=None):
    command = build_pid_probe_command(pid, rounds)
    snapshot = host_process_snapshot(apps, host_package)
    if snapshot['status'] != 'observed':
        raise ValueError(snapshot['reason'])
    row = next((r for r in snapshot['related_processes'] if r['pid'] == pid), None)
    if row is None:
        raise ValueError('explicit PID must exist in complete host process evidence')
    validate_pid_help(help_response)
    alternatives = []
    if hidumper_help_response is not None:
        if (not hidumper_help_response.ok or not hidumper_help_response.output_complete or
                hidumper_help_response.output_limited or not all(
                re.search(r'^\s*' + re.escape(flag) + r'\s+\[pid\]', hidumper_help_response.stdout, re.M)
                for flag in ('--cpuusage', '--mem'))):
            raise ValueError('complete observed hidumper help with PID selectors required')
        alternatives = [{'command': candidate, 'capability': 'help_clues_only', 'actual_output_format': 'unverified',
            'production_enabled': False, 'gate': 'exact PID/name evidence and unit/window validation before mapping'}
            for candidate in build_pid_inspection_commands(pid)]
    return {'format': 'harmony-pid-probe-plan-v1', 'execution': 'plan_only', 'command': command,
        'selected_process': row, 'host_package': host_package,
        'process_evidence_sha256': snapshot['process_evidence_sha256'],
        'help_returned_text_sha256': hashlib.sha256(help_response.stdout.encode()).hexdigest(),
        'requires_fresh_device_process_revalidation': True, 'requires_explicit_device_authorization': True,
        'actual_pid_targeting': 'unverified', 'mini_program_attribution': 'unknown',
        'fps_route': 'excluded; PID selection does not establish package/layer frame ownership',
        'production_enabled': False, 'automatic_fallback': False,
        'alternative_probes': alternatives,
        'gate': 'complete command/rounds; exact PID/name each round; strict source time; preserve raw; zero production samples',
        'next_comparison': 'N=1 then N=5 only after exact PID targeting passes; measure command/arrival/cleanup separately'}


def evaluate_pid_probe(response, *, pid, process_name, rounds=1):
    expected_command = build_pid_probe_command(pid, rounds)
    result = {'format': 'harmony-pid-probe-evaluation-v1', 'status': 'rejected',
        'production_enabled': False, 'production_sample_count': 0, 'mini_program_attribution': 'unknown',
        'returned_stdout_sha256': hashlib.sha256(response.stdout.encode()).hexdigest(),
        'requested_pid': pid, 'requested_process_name': process_name, 'reason': None}
    if not response.argv or response.argv[-1] != expected_command:
        return {**result, 'reason': 'command_does_not_match_explicit_pid_probe'}
    try:
        rows = parse_complete_chunk(response, rounds)
    except SamplingError as exc:
        return {**result, 'reason': 'incomplete_or_invalid_batch', 'detail': str(exc)}
    previous = None
    for row in rows:
        if row.get('ProcId') != str(pid) or row.get('ProcAppName') != process_name:
            return {**result, 'reason': 'reported_pid_or_name_mismatch; no ChildProc substitution'}
        stamp = row.get('timestamp', '')
        if not stamp.isdecimal() or int(stamp) <= 0 or (previous is not None and int(stamp) <= previous):
            return {**result, 'reason': 'invalid_or_nonincreasing_source_time'}
        previous = int(stamp)
    return {**result, 'status': 'identity_consistent_probe_evidence_only', 'reason': None,
        'returned_rounds': len(rows), 'source_timestamps_ms': [int(r['timestamp']) for r in rows],
        'reported_fields': [{key: r.get(key) for key in ('ProcCpuUsage', 'ProcUCpuUsage', 'ProcSCpuUsage', 'pss')}
                            for r in rows],
        'field_policy': 'missing/NA remains missing; values are source reports, not accuracy certification',
        'limits': 'No process-instance continuity, mini-program ownership, source frequency or live publication proof.'}
