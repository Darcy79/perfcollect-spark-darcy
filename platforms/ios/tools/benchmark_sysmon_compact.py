"""Compare thread CPU on identical original Sysmon DATA (no phone or storage stages)."""
import argparse
import base64
import json
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def measure(fn, wire, observations, repeats):
    started = time.thread_time_ns()
    for _ in range(repeats):
        if fn(wire) is None:
            raise RuntimeError('Unexpected native fallback during timed comparison')
    observations.append((time.thread_time_ns() - started) / repeats)


def summary(values):
    return {'median_thread_cpu_ms': round(statistics.median(values) / 1e6, 4),
            'min_thread_cpu_ms': round(min(values) / 1e6, 4),
            'max_thread_cpu_ms': round(max(values) / 1e6, 4)}


def main():
    from perfcollectios.app_sync_diagnostic import _decode_packet
    from perfcollectios.continuous_codec import validate_native
    from perfcollectios.sysmon_compact import CompactSysmon
    from pymobiledevice3.dtx.ns_types import NSMutableArray  # Registers pinned Foundation classes.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--iterations', type=int, default=12)
    parser.add_argument('--fixture', type=Path,
                        default=ROOT / 'fixtures/sysmon-three-snapshot-large-20261106.json')
    args = parser.parse_args()
    if args.iterations < 2:
        parser.error('--iterations must be at least 2')
    fixture = json.loads(args.fixture.read_bytes())
    decoder = CompactSysmon([fixture.get('pid', fixture.get('selected_pid'))])
    if not decoder.receipt()['enabled']:
        raise SystemExit(decoder.receipt())

    def sdk_path(wire):
        packet = _decode_packet('data', wire)
        validate_native(packet)
        return packet

    results = {}
    for key in ('initial_DATA_base64', 'batch_DATA_base64'):
        if key not in fixture:
            continue
        wire = base64.b64decode(fixture[key], validate=True)
        original = sdk_path(wire)
        if key == 'batch_DATA_base64' and not isinstance(original, (list, NSMutableArray)):
            raise SystemExit('Unexpected Sysmon batch shape')
        if decoder.project(wire) is None:
            raise SystemExit(f'Native path did not accept {key}')
        sdk_ns, native_ns = [], []
        paths = [(sdk_path, sdk_ns, 3), (decoder.project, native_ns, 24)]
        for iteration in range(args.iterations):
            for fn, samples, repeats in (reversed(paths) if iteration % 2 else paths):
                measure(fn, wire, samples, repeats)
        results[key] = {'wire_bytes': len(wire), 'sdk': summary(sdk_ns), 'native': summary(native_ns),
                        'repeats_per_sample': {'sdk': 3, 'native': 24},
                        'median_ratio': round(statistics.median(sdk_ns) / statistics.median(native_ns), 2)}
    print(json.dumps({'scope': 'one worker thread; parser and materialization only',
                      'fixture': str(args.fixture), 'iterations': args.iterations,
                      'inputs': results, 'decoder': decoder.receipt()}, indent=2))


if __name__ == '__main__':
    main()
