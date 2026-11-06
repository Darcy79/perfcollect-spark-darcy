"""Describe or explicitly run the bounded all-process ActivityTrace feasibility probe."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectios.activity_frame_probe import Limits, describe, run_with_parent_deadline


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--describe', action='store_true', help='Default: capability summary without SDK import or device calls')
    result.add_argument('--execute', action='store_true', help='Explicitly authorize one capture worker')
    result.add_argument('--allow-all-process', action='store_true', help='Acknowledge sensitive all-device-process request scope')
    result.add_argument('--review', help='Public review reference authorizing this exact scope')
    result.add_argument('--app', dest='app_id', help='Target bundle identifier; used only to compare the row PID field')
    result.add_argument('--pid', type=int, help='Previously identified target PID; not a process-instance proof')
    result.add_argument('--output', help='Exclusive new output directory')
    result.add_argument('--duration', type=float, default=10, help='Capture seconds, maximum 10')
    result.add_argument('--derivation-backend', choices=('python','native-frames-v1'),default='python',help='Explicit diagnostic native selected-frame derivation; default legacy Python remains unchanged')
    result.add_argument('--usb-serial', help='Explicit USB device serial; pairing is never initiated')
    result.add_argument('--rsd-host', help='Existing reachable RSD host; no tunnel is created')
    result.add_argument('--rsd-port', type=int, help='Existing reachable RSD port')
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    if not args.execute:
        print(json.dumps(describe(), ensure_ascii=False, indent=2))
        return 0
    if bool(args.usb_serial) == bool(args.rsd_host or args.rsd_port):
        parser().error('choose exactly one explicit transport: --usb-serial or --rsd-host plus --rsd-port')
    if not all((args.allow_all_process, args.review, args.app_id, args.pid, args.output)):
        parser().error('capture requires --allow-all-process --review --app --pid --output')
    if args.usb_serial:
        transport = {'kind': 'usb', 'serial': args.usb_serial}
    else:
        if not args.rsd_host or not args.rsd_port:
            parser().error('RSD requires both host and port')
        transport = {'kind': 'rsd', 'host': args.rsd_host, 'port': args.rsd_port}
    limits = vars(Limits(duration_s=args.duration))
    config = {'execute': True, 'allow_all_process': True, 'review': args.review,
              'app_id': args.app_id, 'pid': args.pid, 'output': args.output,
              'transport': transport, 'limits': limits}
    if args.derivation_backend!='python':config['derivation_backend']=args.derivation_backend
    result = run_with_parent_deadline(config)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('status') in ('completed', 'source_closed') else 2


if __name__ == '__main__':
    raise SystemExit(main())
