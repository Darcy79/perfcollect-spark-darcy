"""Generate portable offline JSON fixtures using the production adapter mapping."""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureHooks, CaptureRequest
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.provenance import process_identity, session_provenance
from perfcollectharmony.replay import replay_raw


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def normalize(events):
    """Remove only offline host wall-clock observations; record every JSON pointer."""
    events = deepcopy(events)
    removed = []
    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                pointer = path + '/' + key.replace('~', '~0').replace('/', '~1')
                if key in ('captured_at', 'observed_at', 'ended_at'):
                    removed.append(pointer)
                    value[key] = None
                else:
                    visit(child, pointer)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, path + '/' + str(index))
    visit(events, '')
    return events, removed


def synthetic_raw(start, rounds, *, missing=False):
    parts = []
    for index in range(rounds):
        parts.append(f'order:0 timestamp={start + index * 1000}\n'
                     'order:1 ProcId=123\norder:2 ProcAppName=com.example.app\n'
                     f'order:3 fps={"NA" if missing else "60"}\norder:4 pss=100000')
    return '\n\n'.join(parts) + '\ncommand exec finished!\n'


def synthetic_events(name, responses, rounds):
    responses = iter(responses)
    hooks = CaptureHooks(
        read_device=lambda *args: {'model': 'synthetic', 'os': 'synthetic'},
        provenance=lambda c, k, s: session_provenance(object(), k, s),
        identity=lambda c, k, p: process_identity(object(), k, p),
        read_chunk=lambda *args: ('synthetic input; no device command executed',
            CommandResult(('synthetic',), 0, next(responses), '')))
    events = []
    HarmonyAdapter(object(), hooks=hooks).collect(
        CaptureRequest('synthetic-' + name, 'not-a-device', 'com.example.app',
                       duration_s=0, chunk_rounds=rounds, max_batches=2 if name == 'two_batches' else 1),
        events.append)
    for event in events:
        event['execution'] = 'synthetic'
    return events


def fixture_files(root=ROOT, *, include_private=False):
    """Public bundles contain only synthetic events."""
    files = {}
    if include_private:
        from perfcollectharmony.parser import parse_rounds
        source = (root / 'tests/fixtures/real_sp_daemon_last2.txt').read_bytes()
        text = source.decode('utf-8')
        package = parse_rounds(text)[0]['ProcAppName']
        real = []
        replay_raw(text, package, 'fixture-real-last2-v1', real.append)
        files['real/source.txt'] = source
    cases = {}
    def add(name, events, *, category, validity, outcome, notes):
        stable, excluded = normalize(events)
        data = b''.join(encode(event) for event in stable)
        filename = category + '/' + name + '.events.jsonl'
        files[filename] = data
        batches = [e['payload'] for e in stable if e['event'] == 'sample_batch']
        samples = [s for b in batches for s in b['samples']]
        cases[name] = {'path': filename, 'sha256': hashlib.sha256(data).hexdigest(),
            'execution': 'offline_replay' if category == 'real' else 'synthetic',
            'validity': validity, 'expected_receiver_outcome': outcome, 'notes': notes,
            'event_count': len(stable), 'batch_event_count': len(batches),
            'sample_occurrences': len(samples),
            'unique_sample_ids': len({s['sample_id'] for s in samples}),
            'normalized_host_time_pointers': excluded,
            'terminal_status': stable[-1]['payload']['status'],
            'source_timestamps': [s['source_timestamp']['value'] for s in samples]}
        return stable
    if include_private:
        stable_real = add('last2', real, category='real', validity='adapter_output',
            outcome='accept one batch, two samples',
            notes='Replay receipt/returncode are synthetic validation facts; original transport facts remain unknown.')
    ten = synthetic_events('ten_points', [synthetic_raw(1000, 10)], 10)
    add('ten_points', ten, category='synthetic', validity='adapter_output',
        outcome='accept one batch, ten samples', notes='Fabricated raw values; no device capability evidence.')
    add('two_batches', synthetic_events('two_batches', [synthetic_raw(1000, 10), synthetic_raw(11000, 10)], 10),
        category='synthetic', validity='adapter_output', outcome='accept two batches, twenty samples',
        notes='Sample seq continues across batches; source_origin remains 1000.')
    add('late_validation_failure', synthetic_events('late_failure',
        [synthetic_raw(1000, 10).replace('timestamp=10000', 'timestamp=9000')], 10),
        category='synthetic', validity='adapter_output', outcome='accept diagnostics and failed end; zero valid batches',
        notes='Tenth raw round invalidates the complete batch, including the first nine rounds.')
    add('missing_metrics_unknown_semantics', synthetic_events('missing', [synthetic_raw(1000, 10, missing=True)], 10),
        category='synthetic', validity='adapter_output', outcome='accept samples; retain null values and unknown semantics',
        notes='Unavailable metrics are not zero and do not establish lack of device support.')
    replay = deepcopy(ten)
    replay.insert(-1, deepcopy(next(e for e in replay if e['event'] == 'sample_batch')))
    add('exact_event_retransmission', replay, category='synthetic', validity='valid_transport_retransmission',
        outcome='duplicate acknowledgement for identical event_seq and entire event; ten durable samples',
        notes='Resend the exact frozen event, including timestamps. Do not assign a new sequence or mutate content.')
    # Receiver injections are deliberately separate from legal adapter production.
    for name in ('same_batch_replay', 'same_id_different_contents', 'source_time_rollback'):
        events = deepcopy(ten)
        batch = deepcopy(next(e for e in events if e['event'] == 'sample_batch'))
        if name == 'same_id_different_contents':
            batch['payload']['samples'][0]['metrics']['fps']['value'] = 999
        elif name == 'source_time_rollback':
            batch['payload']['batch_id'] += '-injected'
            for index, sample in enumerate(batch['payload']['samples']):
                sample['sample_id'] = batch['payload']['batch_id'] + ':sample:' + str(index)
                sample['seq'] += 10
                sample['source_timestamp']['value'] -= 10000
        events.insert(-1, batch)
        for seq, event in enumerate(events):
            event['event_seq'] = seq
            event['fixture_fault_injection'] = name
        add(name, events, category='synthetic', validity='invalid_receiver_fault_injection',
            outcome={'same_batch_replay': 'reject new event_seq reusing batch_id; ten durable samples',
                     'same_id_different_contents': 'reject conflicting batch; no replacement',
                     'source_time_rollback': 'reject rollback; a new session is required'}[name],
            notes='Not legal production output. Receiver rejects this event; injected terminal counters describe only original accepted batch. No implicit segment within an old session.')
    conflict = deepcopy(replay)
    conflict[-2]['payload']['samples'][0]['metrics']['fps']['value'] = 999
    add('same_event_seq_different_contents', conflict, category='synthetic', validity='invalid_receiver_fault_injection',
        outcome='reject same event_seq with changed content; ten durable samples',
        notes='The retransmitted event differs from the original at an existing sequence.')
    description = ten[0]['payload']['description']
    manifest = {'format': 'harmony-portable-n0-fixtures-v1',
        'adapter_id': description['adapter_id'], 'adapter_version': description['adapter_version'],
        'contract_version': description['contract_version'],
        'native_contract_version': description['native_contract_version'], 'cases':cases}
    if include_private:
        batch = next(e['payload'] for e in stable_real if e['event'] == 'sample_batch')
        manifest['source'] = {'path':'real/source.txt','sha256':hashlib.sha256(source).hexdigest(),
                              'original_transport_returncode':None}
        manifest['real_expectations'] = {'source_origin':batch['source_origin'],
            'metric_counts':[len(item['metrics']) for item in batch['samples']]}
    files['manifest.json'] = encode(manifest)
    return files


def build_bundle(output, root=ROOT):
    files = fixture_files(root)
    output = Path(output)
    # Generate completely in memory first; exclusive mkdir refuses all existing bundles.
    output.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as handle:
            handle.write(data)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成离线 JSON 联调夹具；拒绝覆盖现有目录')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        build_bundle(args.out)
    except (OSError, ValueError) as exc:
        print(f'[ERROR] {exc}')
        return 2
    print(f'[PASS] portable fixture bundle: {args.out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
