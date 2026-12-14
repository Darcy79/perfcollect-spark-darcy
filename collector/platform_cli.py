"""Experimental platform entry. Optional backends are loaded only on request."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
import threading
import uuid
from datetime import datetime

from perfcollect.storage.capture_storage import capture_paths
from platform_capture import BatchReceiver, read_events
from perfcollect.storage.run_lock import CaptureRunLock


def main(argv=None):
    parser = argparse.ArgumentParser(description="公共平台实验采集/事件回放入口")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", help="adapter JSONL事件流（非原生Harmony JSONL）")
    mode.add_argument("--harmony-source", help="Harmony开发源码目录；显式本地依赖，不写入产品配置")
    parser.add_argument("--output", required=True, help="公共输出根目录")
    parser.add_argument("--device")
    parser.add_argument("--package")
    parser.add_argument("--hdc", default="hdc")
    parser.add_argument("--duration", type=float, default=30)
    args = parser.parse_args(argv)
    events = None
    capacity_profile = None
    if args.replay:
        events = iter(read_events(args.replay))
        first = next(events)
        platform, session_id = first["platform"], first["session_id"]
        if first.get('event') == 'meta' and first.get('format') == 'perfcollect-platform-v1':
            capacity_profile = first.get('event_capacity_profile')
            first = next(events)
    else:
        if not args.device or not args.package:
            parser.error("真机采集必须明确 --device 和 --package")
        sys.path.insert(0, str(Path(args.harmony_source).resolve() / "src"))
        from perfcollectharmony.adapter import HarmonyAdapter
        from perfcollectharmony.core import CaptureRequest
        from perfcollectharmony.hdc import HdcClient
        platform, session_id = "harmonyos", str(uuid.uuid4())
        request = CaptureRequest(session_id, args.device, args.package, args.duration)
        request.validate()
        adapter = HarmonyAdapter(HdcClient(args.hdc))
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    paths = capture_paths(args.output, platform, run_id)
    lock = CaptureRunLock(args.output, run_id, platform).acquire()
    receiver = None
    stop = threading.Event()
    old_signal = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        os.makedirs(paths.run_dir, exist_ok=False)
        receiver = BatchReceiver(paths.jsonl, session_id, platform,
            execution="offline_replay" if events is not None else "device_capture", capacity_profile=capacity_profile)
        if events is not None:
            receiver.emit(first)
            for event in events:
                if stop.is_set():
                    raise RuntimeError("回放已取消；文件保留为不完整")
                receiver.emit(event)
        else:
            adapter.collect(request, receiver.emit, stop)
        if not receiver.ended:
            raise RuntimeError("缺少终态，采集文件不完整")
        from perfcollect.storage.platform_evidence import requires_archive
        if events is not None and requires_archive(list(read_events(args.replay))):
            from perfcollect.storage.platform_evidence import archive_files, manifest_path
            from platform_capture import read_report_rows
            import shutil
            source_rows = read_report_rows(args.replay)
            artifacts = archive_files(args.replay, source_rows)
            for artifact in artifacts:
                target = (manifest_path(paths.jsonl) if artifact == manifest_path(args.replay) else
                          Path(paths.run_dir)/artifact.relative_to(Path(args.replay).resolve().parent))
                target.parent.mkdir(parents=True,exist_ok=True)
                with artifact.open('rb') as source, target.open('xb') as destination:
                    shutil.copyfileobj(source,destination,256*1024)
                    destination.flush()
                    os.fsync(destination.fileno())
            archive_files(paths.jsonl, read_report_rows(paths.jsonl))
        from perfcollect.reports.platform_export import ensure_report_exports
        ensure_report_exports(paths.jsonl)
        print(json.dumps({"report_name": paths.report_name, "samples": receiver.count,
                          "path": paths.jsonl, "status": receiver.end_status}, ensure_ascii=False))
        return 0 if receiver.end_status == "complete" else 1
    except Exception as exc:
        print(f"采集失败，已接收证据保留：{exc}", file=sys.stderr)
        return 1
    finally:
        if events is not None and hasattr(events, "close"):
            events.close()
        if receiver is not None:
            receiver.close()
        lock.release()
        signal.signal(signal.SIGINT, old_signal)


if __name__ == "__main__":
    raise SystemExit(main())
