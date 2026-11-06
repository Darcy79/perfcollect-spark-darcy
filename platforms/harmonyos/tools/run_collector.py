"""Run a minimal resumable-at-chunk-boundary Harmony capture session."""

from __future__ import annotations

import argparse
from pathlib import Path
import signal
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from perfcollectharmony.hdc import HdcClient, HdcError, find_hdc  # noqa: E402
from perfcollectharmony.sampling import SamplingError  # noqa: E402
from perfcollectharmony.session import run_session  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PerfCollectHarmony 会话型采集器")
    parser.add_argument("--package", required=True, help="目标应用包名")
    parser.add_argument("--duration", type=float, default=30,
                        help="采集时长（秒），默认 30；0 表示 Ctrl+C 手动停止")
    parser.add_argument("--chunk-rounds", type=int, default=10,
                        help="每批轮数 1–10，默认 10；停止会等待当前批次完成")
    parser.add_argument("--output", type=Path, default=ROOT / "collector" / "output",
                        help="运行数据目录，默认项目 collector/output")
    parser.add_argument("--connect-key", help="目标设备 connect-key")
    parser.add_argument("--hdc", help="hdc.exe 路径")
    args = parser.parse_args(argv)
    stop = threading.Event()
    previous = signal.getsignal(signal.SIGINT)

    def request_stop(_signum, _frame):
        if not stop.is_set():
            print("\n已请求停止；等待当前 SP_daemon 批次结束…", flush=True)
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    try:
        client = HdcClient(find_hdc(args.hdc))
        target = client.select_target(args.connect_key)
        result = run_session(client, target.connect_key, args.package, args.output,
                             duration_s=args.duration, chunk_rounds=args.chunk_rounds,
                             stop_event=stop)
    except (HdcError, SamplingError, OSError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGINT, previous)
    print(f"采集结束：{result.sample_count} 点，状态={result.status}，原因={result.reason}")
    print(f"JSONL：{result.capture.resolve()}")
    if result.report:
        print(f"HTML：{result.report.resolve()}")
    if result.report_error:
        print(result.report_error, file=sys.stderr)
    return 0 if result.status == "complete" and not result.report_error else 2


if __name__ == "__main__":
    raise SystemExit(main())
