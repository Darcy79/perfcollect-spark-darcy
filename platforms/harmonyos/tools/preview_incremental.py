"""Replay an existing raw response through the offline provisional decoder."""
from pathlib import Path
import argparse
import hashlib
import json
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.incremental import preview_stream


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线分块设计验证，不操作设备或接纳有效样本')
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--chunk-bytes', type=int, default=127)
    parser.add_argument('--cancel-after-bytes', type=int)
    args = parser.parse_args(argv)
    if not 1 <= args.chunk_bytes <= 65536:
        parser.error('chunk-bytes must be 1..65536')
    stop = threading.Event(); digest = hashlib.sha256(); rounds=[]; received=0
    def raw_sink(data):
        nonlocal received
        digest.update(data);received += len(data)
        if args.cancel_after_bytes is not None and received >= args.cancel_after_bytes:
            stop.set()
    def chunks():
        with args.input.open('rb') as handle:
            while True:
                data = handle.read(args.chunk_bytes)
                if not data:
                    break
                yield data
    try:
        result = preview_stream(chunks(), raw_sink=raw_sink, on_round=rounds.append, stop_event=stop)
    except (OSError, ValueError) as exc:
        print(json.dumps({'status':'failed','reason':str(exc),'accepted_samples':0},ensure_ascii=False))
        return 2
    print(json.dumps({**result,'raw_sha256':digest.hexdigest(),'accepted_samples':0},ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
