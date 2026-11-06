"""Explicit offline C replay of one Activity source for <=4 discovered PIDs."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--candidates', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not any((args.source, args.candidates, args.output)):
        print(json.dumps({'device_commands': False, 'mode': 'describe', 'max_candidates': 4,
                          'requires': ['--source', '--candidates', '--output']}))
        return 0
    if not all((args.source, args.candidates, args.output)):parser.error('All three paths required')
    if args.candidates.stat().st_size > 64 * 1024:raise ValueError('Candidate file exceeds 64KiB')
    value = json.loads(args.candidates.read_bytes())
    from perfcollectios.app_sync_diagnostic import replay_candidates, json_bytes
    rows = replay_candidates(args.source, value['candidates'])
    report = {'device_commands': False, 'source': str(args.source.resolve()), 'PID_replays': rows,
              'status': 'completed' if all(r['decode_status'] == 'completed' for r in rows) else 'failed',
              'mode': 'offline_native_C', 'new_device_capture': False, 'output_bytes_limit': 4 * 1024**2}
    raw = json_bytes(report, 4 * 1024**2)
    with args.output.open('xb') as stream:stream.write(raw)
    print(json.dumps({'status': report['status'], 'pids': [r['pid'] for r in rows], 'output': str(args.output)}))
    return 0 if report['status'] == 'completed' else 1


if __name__ == '__main__':raise SystemExit(main())
