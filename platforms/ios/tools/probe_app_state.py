"""Describe, or explicitly run one bounded application-state notification probe."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectios.app_state_probe import Limits, describe, run_with_parent_deadline


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--describe', action='store_true')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--allow-all-apps', action='store_true')
    parser.add_argument('--review')
    parser.add_argument('--app', dest='app_id')
    parser.add_argument('--pid', type=int)
    parser.add_argument('--device-id', help='Explicit UDID; trusted USB anchor required in both modes')
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--usb', action='store_true')
    transport.add_argument('--rsd-host')
    parser.add_argument('--rsd-port', type=int)
    parser.add_argument('--duration', type=float, default=20)
    parser.add_argument('--output')
    args = parser.parse_args(argv)
    if args.describe or not args.execute:
        print(json.dumps(describe(), ensure_ascii=False, indent=2))
        return 0
    if not (args.usb or args.rsd_host) or (args.usb and args.rsd_port is not None):
        parser.error('choose explicit USB or existing RSD host/port')
    try:
        config = {'execute': True, 'allow_all_apps': args.allow_all_apps, 'review': args.review,
                  'app_id': args.app_id, 'pid': args.pid, 'device_id': args.device_id, 'output': args.output,
                  'transport': {'kind': 'usb'} if args.usb else {'kind': 'rsd', 'host': args.rsd_host, 'port': args.rsd_port},
                  'limits': vars(Limits(duration_s=args.duration))}
        result = run_with_parent_deadline(config)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['status'] in ('completed', 'stopped') else 2


if __name__ == '__main__':
    raise SystemExit(main())
