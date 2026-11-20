"""Thread CPU comparison on an existing CoreProfile trace archive; no device access."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectios.coreprofile_graphics import EVENT, GraphicsTraceDecoder
from perfcollectios.frame_trace_decode import DecodeLimits, RECORD_SIZE, TRACE_LOST_EVENTS, TraceDecodeError
from perfcollectios.frame_trace_messages import MessageLimits, STACKSHOT, control_kind, stackshot_kind
from perfcollectios.graphics_record_filter import GraphicsRecordFilter


def archived_packets(root):
    limits = MessageLimits()
    index = root / 'chunks.jsonl'
    if index.stat().st_size > 2 * 1024**2:
        raise ValueError('Archive index exceeds replay budget')
    refs = [json.loads(line) for line in index.read_bytes().splitlines()]
    offset = 0
    packets = []
    if len(refs) > limits.messages:
        raise ValueError('Archive message count exceeds replay budget')
    with (root / 'trace.bin').open('rb') as stream:
        for seq, ref in enumerate(refs):
            length = ref['length']
            if (ref['seq'] != seq or ref['offset'] != offset or type(length) is not int or
                    not 0 <= length <= limits.message_bytes or offset + length > limits.total_bytes):
                raise ValueError('Invalid bounded archive reference')
            data = stream.read(length)
            if len(data) != length or hashlib.sha256(data).hexdigest() != ref['sha256']:
                raise ValueError('Archive message hash or length mismatch')
            offset += length
            if data.startswith(b'bplist'):
                control_kind(data, limits)
            elif data.startswith(STACKSHOT):
                stackshot_kind(data, limits)
            elif data:
                packets.append((seq, data))
        if stream.read(1):
            raise ValueError('Unindexed archive tail')
    return packets


def decode(packets, record_filter):
    decoder = GraphicsTraceDecoder(limits=DecodeLimits(), native_filter=record_filter)
    values = []
    for seq, data in packets:
        iterator = decoder.iter_feed(data) if record_filter is None else decoder.iter_selected(data)
        for hit in iterator:
            if hit is not None:
                tick, record = hit
                values.append((seq, tick, record, decoder._events_offset + record*RECORD_SIZE))
    try:
        tail = decoder.finish()
    except TraceDecodeError as exc:
        tail = exc.as_dict()
    return values, decoder.decoded_events, tail


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--iterations', type=int, default=9)
    args = parser.parse_args()
    if args.iterations < 2:
        parser.error('--iterations must be at least two')
    packets = archived_packets(args.archive)
    native = GraphicsRecordFilter(EVENT, TRACE_LOST_EVENTS)
    if not native.receipt()['enabled']:
        raise SystemExit(native.receipt())
    baseline = decode(packets, None)
    if not baseline[0]:
        raise ValueError('Trace has no selected records')
    cpu = {'python': [], 'native': []}
    replays_per_sample = 8
    for i in range(args.iterations):
        arms = [('python', None), ('native', native)]
        for name, implementation in (reversed(arms) if i % 2 else arms):
            start = time.thread_time_ns()
            results = [decode(packets, implementation) for _ in range(replays_per_sample)]
            cpu[name].append((time.thread_time_ns() - start) / replays_per_sample)
            if any(result != baseline for result in results):
                raise ValueError(f'{name} output differed from baseline')
    stats = native.receipt()
    if not stats['native_blocks']:
        raise ValueError('No native filter calls')
    medians = {name: statistics.median(values) / 1_000_000 for name, values in cpu.items()}
    print(json.dumps({
        'scope': 'worker thread CPU for v2 framing + record selection only; archive I/O and report excluded',
        'iterations': args.iterations, 'replays_per_sample': replays_per_sample,
        'primary_packets': len(packets),
        'primary_bytes': sum(len(block) for _, block in packets), 'records': baseline[1],
        'selected': len(baseline[0]), 'loss_notifications': sum(row[1] is None for row in baseline[0]),
        'tail': baseline[2]['status'] if 'status' in baseline[2] else baseline[2]['code'],
        'selected_sha256': hashlib.sha256(json.dumps(baseline[0]).encode()).hexdigest(),
        'median_thread_cpu_ms': medians, 'median_ratio': medians['python'] / medians['native'],
        'filter': stats,
    }, indent=2))


if __name__ == '__main__':
    main()
