"""Collect a bounded SmartPerf capture into structured JSONL."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import uuid


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from perfcollectharmony import __version__  # noqa: E402
from perfcollectharmony.hdc import HdcClient, HdcError, find_hdc  # noqa: E402
from perfcollectharmony.jsonl_writer import write_capture  # noqa: E402
from perfcollectharmony.core import CaptureRequest, CaptureHooks, collect_core  # noqa: E402
from perfcollectharmony.diagnostics import save_first_response, classify_attempt  # noqa: E402
from perfcollectharmony.provenance import session_provenance, process_identity  # noqa: E402
from perfcollectharmony.sampling import (  # noqa: E402
    SamplingError, build_command, read_device_info,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PerfCollectHarmony 最小采集端")
    parser.add_argument("--package", required=True, help="目标应用包名")
    parser.add_argument("--rounds", type=int, default=30, help="采样轮数，默认 30")
    parser.add_argument("--output", type=Path, default=Path("collector/output"),
                        help="输出根目录，默认当前目录下的 collector/output")
    parser.add_argument("--connect-key", help="目标设备 connect-key")
    parser.add_argument("--hdc", help="hdc.exe 路径")
    return parser


def collect(args: argparse.Namespace) -> Path:
    build_command(args.package, args.rounds)  # Validate before touching the device.
    client = HdcClient(find_hdc(args.hdc))
    target = client.select_target(args.connect_key)
    meta = None
    samples = []
    raw = None
    command = None
    attempt = None
    def consume(event):
        nonlocal meta, raw, command, attempt
        row = event.payload
        if event.kind == 'diagnostic':
            if row['stage'] == 'first_response':
                attempt = save_first_response(args.output, package=args.package, key=target.connect_key,
                    command=row['command'], result=row['result'], provenance=row['provenance'])
            elif row['stage'] == 'attempt_outcome':
                classify_attempt(attempt, row['status'], row['reason'])
        elif event.kind == 'session_info':
            meta = row['meta']
        elif event.kind == 'sample_batch':
            samples.extend(row['samples'])
            raw, command = row['result'].stdout, row['command']
    # Legacy one-shot calls deliberately keep their existing inspection surface.
    # Unqueried evidence is explicit unknown, rather than borrowed from old probes.
    def legacy_provenance(client,key,stop):
        evidence = session_provenance(object(),key,stop)
        evidence['hdc']['reason'] = evidence['sp_daemon']['reason'] = 'not_queried_in_legacy_one_shot'
        evidence['capabilities']['reason'] = 'not_queried_in_legacy_one_shot'
        return evidence
    def legacy_identity(client,key,pid):
        evidence = process_identity(object(),key,pid)
        evidence['reason'] = 'not_queried_in_legacy_one_shot'
        return evidence
    hooks = CaptureHooks(read_device=read_device_info,provenance=legacy_provenance,identity=legacy_identity)
    result = collect_core(client, CaptureRequest(uuid.uuid4().hex,target.connect_key,args.package,
                          duration_s=0,chunk_rounds=args.rounds,max_batches=1),consume,hooks=hooks)
    if result.status != 'complete':
        raise SamplingError(result.reason + (f'；首批诊断：{attempt}' if attempt else ''))
    # Preserve bounded-capture schema: one meta plus samples, without an end row.
    meta = {key:value for key,value in meta.items() if key not in ('capture_mode','duration_s','chunk_rounds')}
    meta.update(rounds=args.rounds,command=command,raw_stdout=raw)
    return write_capture(args.output, meta, samples)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        path = collect(args)
    except (HdcError, SamplingError, OSError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    print(f"采集完成：{path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
