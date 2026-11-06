"""One bounded read-only snapshot of user-owned Testing output; no monitoring."""
import argparse
import csv
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.testing_stream import TestingLogParser, frame_identity


def snapshot(source, output, budget):
    with source.open('rb') as stream:
        before = os.fstat(stream.fileno()); start = time.monotonic_ns()
        data = stream.read(min(before.st_size, budget)); end = time.monotonic_ns()
        after = os.fstat(stream.fileno())
    if len(data) < min(before.st_size, budget) or after.st_size < before.st_size:
        raise ValueError('source truncated during snapshot; no stable prefix evidence')
    with output.open('xb') as stream: stream.write(data)
    return data, {'source': str(source.resolve()), 'source_size_at_open': before.st_size,
        'source_size_after_read': after.st_size, 'snapshot_bytes': len(data),
        'snapshot_sha256': hashlib.sha256(data).hexdigest(), 'source_full_file_sha256': None,
        'hash_scope': 'exact immutable prefix snapshot only; source may continue growing',
        'budget_limited': before.st_size > budget, 'started_host_monotonic_ns': start,
        'ended_host_monotonic_ns': end}


def main(argv=None):
    parser = argparse.ArgumentParser(description='只读定长快照Testing已有输出，不执行HDC或持续监控')
    parser.add_argument('--task-dir', required=True, type=Path)
    parser.add_argument('--expected-pid', required=True, type=int)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv); output = args.out.resolve(); source = args.task_dir.resolve()
    if args.expected_pid <= 0: raise ValueError('positive explicitly selected PID required')
    if not output.is_relative_to(ROOT / 'docs-local') or output == ROOT / 'docs-local' or output.is_relative_to(source):
        raise ValueError('new output directory under this repository docs-local required')
    output.mkdir(parents=True, exist_ok=False)
    raw, sp_meta = snapshot(source / 'sp.log', output / 'sp.snapshot.log', 8*1024*1024)
    decoder = TestingLogParser(); counts = {}; pids = set(); fps = set(); stamps = []; walls = []; levels = {}
    first_frames = []; frame_file = output / 'frames.preview.jsonl'
    with frame_file.open('x', encoding='utf-8') as stream:
        for offset in range(0, len(raw), 4096):
            for frame in decoder.feed(raw[offset:offset+4096]):
                gate = frame_identity(frame, args.expected_pid); frame['identity_gate'] = gate
                counts[gate['status']] = counts.get(gate['status'], 0) + 1
                pids.add(frame['fields'].get('ProcId')); fps.add(frame['fields'].get('fps'))
                stamps.append(frame['source_timestamp_ms']); walls.append(frame['log_wall_end'])
                for value in frame['line_levels'].values(): levels[value] = levels.get(value, 0) + 1
                if len(first_frames) < 3: first_frames.append(frame)
                stream.write(json.dumps(frame, ensure_ascii=False, sort_keys=True) + '\n')
    closure = decoder.close()
    csv_raw, csv_meta = snapshot(source / 'cpu_memory_foreground.csv', output / 'cpu-memory.snapshot.csv', 1024*1024)
    # A growing CSV's unfinished final line is not a complete row.
    tail = csv_raw.rfind(b'\n'); complete_csv = csv_raw[:tail+1]
    rows = list(csv.DictReader(io.StringIO(complete_csv.decode('utf-8-sig'))))
    if rows and set(rows[0]) != {'Timestamp', 'Kpi', 'Value'}: raise ValueError('unknown CSV schema')
    keys = sorted({r['Kpi'] for r in rows}); zero = sum(r['Timestamp'] == '0' for r in rows)
    gaps = [b-a for a,b in zip(stamps, stamps[1:])]
    wall_gaps = [(datetime.fromisoformat(b)-datetime.fromisoformat(a)).total_seconds() for a,b in zip(walls,walls[1:])]
    summary = {'format': 'harmony-testing-log-snapshot-v1', 'sp_snapshot': sp_meta, 'csv_snapshot': csv_meta,
        **closure, 'identity_gate_counts': counts, 'expected_pid': args.expected_pid, 'reported_pids': sorted(pids, key=str),
        'reported_fps_texts': sorted(fps, key=str), 'line_level_counts': levels,
        'source_timing': {'first_timestamp': stamps[0] if stamps else None, 'last_timestamp': stamps[-1] if stamps else None,
            'gap_min_ms': min(gaps) if gaps else None, 'gap_median_ms': statistics.median(gaps) if gaps else None,
            'gap_max_ms': max(gaps) if gaps else None, 'clock_mapping': 'unverified', 'per_metric_probe_rate_hz': None},
        'log_wall_time': {'precision': 'whole second', 'origin_and_device_clock_mapping': 'unverified',
            'gap_min_s': min(wall_gaps) if wall_gaps else None, 'gap_median_s': statistics.median(wall_gaps) if wall_gaps else None,
            'gap_max_s': max(wall_gaps) if wall_gaps else None, 'actual_arrival_times_observed': False},
        'csv': {'complete_rows': len(rows), 'kpis': keys, 'timestamp_zero_rows': zero,
            'unfinished_tail_bytes': len(csv_raw)-len(complete_csv), 'pid_in_schema': False, 'units_in_schema': False},
        'production_sample_count': 0, 'mini_program_attribution': 'unknown', 'power_enabled': False,
        'limits': ['Transformed Testing log, not original daemon stdout or exact launch command.',
            'PID 18142 in earlier task does not prove its identity/instance in this task.',
            'Snapshot/log timestamps do not measure byte arrival, per-metric acquisition or UI latency.']}
    with (output / 'summary.json').open('x', encoding='utf-8') as stream: json.dump(summary, stream, ensure_ascii=False, indent=2)
    # Portable exact first two complete Testing frames, no source credentials/config copied.
    boundary = 0
    if first_frames:
        end_marker = ('=====SMARTPERF OUTPUT ' + str(first_frames[min(1,len(first_frames)-1)]['frame_id']) + ' END=====').encode()
        index = raw.index(end_marker); boundary = raw.index(b'\n', index)+1
    fixture = {'source_snapshot_sha256': sp_meta['snapshot_sha256'], 'format': 'deveco-testing-log',
        'execution': 'real_task_output_snapshot', 'text': raw[:boundary].decode('utf-8'),
        'text_sha256': hashlib.sha256(raw[:boundary]).hexdigest(), 'complete_frames': min(2,len(first_frames)),
        'production_sample_count': 0,
        'process_identity_and_mini_program_attribution': 'unverified'}
    with (output / 'first-two-frames.fixture.json').open('x', encoding='utf-8') as stream:
        json.dump(fixture, stream, ensure_ascii=False, indent=2)
    print('[PASS] read-only Testing snapshot;', decoder.frames, 'complete frames;', counts, '; production samples=0')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
