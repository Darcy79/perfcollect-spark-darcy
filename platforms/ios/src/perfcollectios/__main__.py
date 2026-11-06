"""Developer diagnostics and explicit stdout replay; user UI lives in the public app."""
import argparse
import json
import signal
import sys
import threading

from .core import CaptureRequest, CaptureFailure, IOSAdapter, describe
from .environment import inventory, diagnose_environment
from .synthetic import SyntheticTransport, DEVICE, APP


def main(argv=None):
    parser = argparse.ArgumentParser(description="iOS developer diagnostics/offline replay; use the unified public launcher for capture and UI")
    parser.add_argument("action", choices=("describe", "inventory", "environment", "discover", "preflight", "apps", "demo"))
    parser.add_argument("--require-distribution", action="append", default=[], help="Additional metadata dependency gate for environment")
    parser.add_argument("--synthetic-fixture", help="Explicit synthetic input; never real SDK raw")
    parser.add_argument("--session-id", help="Required for demo; supplied by caller/platform")
    parser.add_argument("--device-id", default=DEVICE)
    parser.add_argument("--app-id", default=APP)
    parser.add_argument("--max-batches", type=int, default=100)
    args = parser.parse_args(argv)
    stop = threading.Event()
    adapter = IOSAdapter(SyntheticTransport(args.synthetic_fixture) if args.synthetic_fixture else None)
    if args.action == "demo" and (not args.session_id or not args.synthetic_fixture):
        parser.error("demo requires --session-id and --synthetic-fixture; real capture is unavailable")

    def output(value):
        print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)

    if args.action == "describe":
        output(describe())
    elif args.action == "inventory":
        output(inventory())
    elif args.action == "environment":
        result = diagnose_environment(additional_requirements=args.require_distribution)
        output(result)
        return 0 if result["ok"] else 2
    elif args.action == "discover":
        output(adapter.discover(stop))
    elif args.action == "preflight":
        output(adapter.preflight(args.device_id, args.app_id, stop))
    elif args.action == "apps":
        output(adapter.apps(args.device_id, stop))
    else:
        def emit(event):
            output(event)
            return {"accepted": True}  # stdout admission only; not durable platform storage
        old = signal.signal(signal.SIGINT, lambda *_: stop.set())
        try:
            adapter.collect(CaptureRequest(args.session_id, args.device_id, args.app_id,
                                           max_batches=args.max_batches), emit, stop)
        except CaptureFailure as exc:
            print(json.dumps(exc.summary, ensure_ascii=False), file=sys.stderr)
            return 1
        finally:
            signal.signal(signal.SIGINT, old)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

