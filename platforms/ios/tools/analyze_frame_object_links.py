"""Audit bounded client/system image-queue observations without certifying App FPS."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectios.frame_object_links import analyze


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, help='Existing confirmed evidence directory; read-only')
    parser.add_argument('--pid', required=True, type=int, help='Observed client PID field, not an instance proof')
    parser.add_argument('--output', required=True, help='Exclusive new output directory outside the input')
    args = parser.parse_args(argv)
    report = analyze(args.source, args.pid, args.output)
    print(json.dumps({'schema': report['schema'], 'status': report['status'],
                      'capture_status': report['capture_status'], 'derivation_status': report['derivation_status'],
                      'stop_reason': report['stop_reason'], 'stop_position': report['stop_position'],
                      'scan': report['scan'], 'counts': report['counts'], 'omitted': report['omitted'],
                      'ledgers': report['ledgers'], 'report_detail_status': report['report_detail_status'],
                      'report_file_status': report['report_file_status'],
                      'association_level': report['association_level'],
                      'source_files_unchanged': report['source_files_unchanged'],
                      'app_fps': report['app_fps']}, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'completed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
