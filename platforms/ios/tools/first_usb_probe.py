"""Default plan/check-only. Device operations require the explicit --execute switch."""
import argparse
import json
from pathlib import Path
import signal
import sys
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.first_probe import plan, execute_probe, STAGES
from perfcollectios import diagnose_environment
from perfcollectios.sysmon_profiles import PROFILES, validate_probe_profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--check-only", action="store_true")
    parser.add_argument("--stage", choices=STAGES, default="all")
    parser.add_argument("--device-id"); parser.add_argument("--app-id")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--max-batches", type=int, default=3)
    parser.add_argument("--interval-ms", type=int, default=1000)
    parser.add_argument("--overall-timeout-s", type=float, default=180)
    parser.add_argument("--native-cpu", action="store_true", help="Optional raw CPU evidence; not a normalized CPU metric")
    parser.add_argument("--sysmon-profile", choices=PROFILES, default="minimal",
                        help="Explicit bounded SDK schema comparison or three-point window; no automatic fallback")
    args = parser.parse_args()
    if not args.execute:
        result = diagnose_environment(additional_requirements=("openpyxl",)) if args.check_only else plan()
        if not args.check_only:
            result["requested_sysmon_profile"] = args.sysmon_profile
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result.get("ok",True) else 2
    if args.stage != "discover" and not args.device_id: parser.error("--device-id required for this stage")
    if args.stage in ("target","capture","all") and not args.app_id: parser.error("--app-id required for this stage")
    try: validate_probe_profile(args.sysmon_profile,args.stage,args.max_batches,args.native_cpu)
    except ValueError as exc: parser.error(str(exc))
    stop = threading.Event()
    old = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        result = execute_probe(output=args.output_dir or ROOT / "docs-local/usb-first-probe" / uuid.uuid4().hex,
            stage=args.stage, device_id=args.device_id, app_id=args.app_id, stop_event=stop,
            max_batches=args.max_batches, interval_ms=args.interval_ms, overall_timeout_s=args.overall_timeout_s,
            native_cpu_probe=args.native_cpu, sysmon_profile=args.sysmon_profile)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 1 if result["status"] == "failed" else 0
    finally: signal.signal(signal.SIGINT, old)


if __name__ == "__main__": raise SystemExit(main())
