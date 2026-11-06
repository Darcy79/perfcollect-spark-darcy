"""Replay saved ActivityTrace DATA offline and emit a bounded target graphics ledger."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectios.activity_frame_evidence import analyze


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, help='Existing evidence directory; read-only')
    parser.add_argument('--pid', required=True, type=int, help='Observed PID field to select; not an instance proof')
    parser.add_argument('--output', required=True, help='Exclusive new derived-output directory')
    args = parser.parse_args(argv)
    report = analyze(args.source, args.pid, args.output)
    print(json.dumps({'schema': report['schema'], 'status': report['status'],
                      'capture_status': report['capture_status'], 'derivation_status': report['derivation_status'],
                      'input_contract': report['input_contract'], 'error': report['error'],
                      'stop_reason': report['stop_reason'], 'stop_position': report['stop_position'],
                      'scan': report['scan'], 'counts': report['counts'], 'physical_prefixes': report['physical_prefixes'],
                      'source_files_unchanged': report['source_files_unchanged'],
                      'app_fps': report['attribution']['app_fps']}, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'completed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
