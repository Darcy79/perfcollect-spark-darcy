"""Read saved public report evidence; never queries or modifies a device."""
import argparse
from dataclasses import fields as dataclass_fields
import hashlib
import json
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.core import parse_complete_chunk
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.target_response import inspect_first_target
from perfcollectharmony.sampling import SamplingError


def analyze(records):
    info = next(r['payload'] for r in records if r.get('event') == 'session_info')
    first = next(r['payload'] for r in records if r.get('payload', {}).get('stage') == 'first_response')
    request = info['capture_request']; raw = first['result']
    known = {field.name for field in dataclass_fields(CommandResult)}
    response = CommandResult(**{k: tuple(v) if k == 'argv' else v for k, v in raw.items() if k in known})
    parse_error = None
    try:
        rounds = parse_complete_chunk(response, request['chunk_rounds'])
    except SamplingError as exc:
        rounds = None; parse_error = str(exc)
    target = inspect_first_target(rounds, request['package']) if rounds is not None else None
    stamps = [int(row['timestamp']) for row in rounds] if rounds and all(row.get('timestamp', '').isdecimal() for row in rounds) else []
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    start = response.started_host_monotonic_ns; end = response.received_host_monotonic_ns
    apps = info.get('host_selection_evidence') or {}
    process = (apps.get('evidence') or {}).get('processes') or {}
    package = request['package']
    matching = [line for line in process.get('stdout', '').splitlines()
        if len(line.split()) == 8 and (line.split()[-1] == package or line.split()[-1].startswith(package + ':'))]
    terminal = next((r['payload'] for r in reversed(records) if r.get('event') == 'session_end'), {})
    return {'format': 'harmony-target-failure-audit-v1', 'capture_request': request,
        'original_terminal': terminal, 'response_target': target,
        'recommended_failure_code': 'target_' + target['status'] if target and target['status'] in ('mismatch', 'unresolved') else None,
        'transport': {'returncode': response.returncode, 'timed_out': response.timed_out,
            'output_complete': response.output_complete, 'output_limited': response.output_limited,
            'stderr': response.stderr, 'returned_stdout_utf8_bytes': len(response.stdout.encode()),
            'returned_stdout_utf8_sha256': hashlib.sha256(response.stdout.encode()).hexdigest()},
        'complete_rounds': len(rounds) if rounds is not None else None, 'parse_error': parse_error,
        'observed_processes': sorted({(row.get('ProcId'), row.get('ProcAppName')) for row in rounds}) if rounds else [],
        'reported_child_pid_fields': sorted({row.get('ChildProcId') for row in rounds if row.get('ChildProcId')}) if rounds else [],
        'pre_capture_ps_matching_lines': matching,
        'selected_host_binding': (info.get('hosted_target') or {}).get('host_binding'),
        'requested_process_after_batch': 'not_independently_observed',
        'source_timing': {'clock_domain': 'SP_daemon_timestamp_epoch_unverified', 'timestamps_ms': stamps,
            'gaps_ms': gaps, 'median_gap_ms': statistics.median(gaps) if gaps else None,
            'span_ms': stamps[-1] - stamps[0] if stamps else None, 'per_metric_probe_rate_hz': None},
        'host_command_duration_ms': (end-start)/1e6 if type(start) is int and type(end) is int and end >= start else None,
        'incremental_delivery_observed': False,
        'limits': ['No process disappearance or SP selection algorithm proved.',
            'Raw ChildProc fields do not establish mini-program identity or replace the selected process.',
            'Source spacing does not establish host publication rate or device flush timing.']}


def main(argv=None):
    parser = argparse.ArgumentParser(description='只读分析已保存的SP目标不匹配与批次时钟')
    parser.add_argument('report', type=Path); parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    output = args.out.resolve()
    if not output.is_relative_to(ROOT / 'docs-local') or output == ROOT / 'docs-local':
        raise ValueError('output must be a new directory under this repository docs-local')
    records = []
    with args.report.open('rb') as stream:
        for _ in range(10000):
            line = stream.readline(8 * 1024 * 1024 + 2)
            if not line: break
            if len(line) > 8 * 1024 * 1024 + 1 or not line.endswith(b'\n'):
                raise ValueError('incomplete or oversized report line')
            row = json.loads(line)
            if row.get('event') in ('session_info', 'session_end') or row.get('payload', {}).get('stage') == 'first_response':
                records.append(row)
        else:
            raise ValueError('report audit event limit exceeded')
    summary = analyze(records)
    summary.update({'source_report': str(args.report.resolve()),
                    'source_report_sha256': _file_hash(args.report)})
    output.mkdir(parents=True, exist_ok=False)
    first = next(r['payload'] for r in records if r.get('payload', {}).get('stage') == 'first_response')
    info = next(r['payload'] for r in records if r.get('event') == 'session_info')
    for name, value in (('summary.json', summary), ('response.json', first['result']),
                        ('selection.json', info.get('host_selection_evidence'))):
        with (output / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
    print('[PASS] read-only evidence audit;', summary['complete_rounds'], 'returned rounds;', summary['recommended_failure_code'])
    return 0


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''): digest.update(block)
    return digest.hexdigest()


if __name__ == '__main__':
    raise SystemExit(main())
