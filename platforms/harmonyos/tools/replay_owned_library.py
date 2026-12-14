"""Replay public Harmony N30/N60 paths with local synthetic pipes and portable evidence.

No HDC executable, discovery, device I/O, public source writes or existing report
writes. The public backend and receiver are real. Only device I/O is replaced.
"""
import argparse
import base64
from dataclasses import asdict
import hashlib
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
from perfcollectharmony.hdc import bounded_runner
from perfcollectharmony.raw_spool import open_owned_spool_file, verify_owned_spool_archive
from tools.probe_owned_n60 import synthetic_inputs, synthetic_transport


# case, profile, source behavior, stop after ACK, expected terminal, points
CASES = (
    ('window30', 'app_window', 'normal', None, 'complete', 30),
    ('window_stop7', 'app_window', 'normal', 7, 'cancelled', 7),
    ('window_optional_missing', 'app_window', 'missing_values', None, 'complete', 5),
    ('stop35', 'owned_n60', 'normal', 35, 'cancelled', 35),
    ('natural60', 'owned_n60', 'normal', None, 'complete', 60),
    ('missing_values', 'owned_n60', 'missing_values', None, 'complete', 60),
    ('source_failure', 'owned_n60', 'source_failure', None, 'failed', 21),
    ('disconnect', 'owned_n60', 'disconnect', None, 'failed', 21),
    ('idle_timeout', 'owned_n60', 'idle_timeout', None, 'failed', 21),
    ('target_exited', 'owned_n60', 'target_exited', None, 'failed', 22),
    ('target_changed', 'owned_n60', 'target_changed', None, 'failed', 22),
    ('identity_changed', 'owned_n60', 'mismatch', 35, 'failed', 35),
    ('control_failure', 'owned_n60', 'control_failure', 35, 'failed', 35),
    ('slow_receiver', 'owned_n60', 'normal', None, 'complete', 60),
    ('stop_before_launch', 'owned_n60', 'normal', 0, 'cancelled', 0),
)


def window_child(rounds, missing):
    for i in range(int(rounds)):
        values = (('timestamp', 1000+i*1000), ('ProcId', 123),
                  ('ProcAppName', 'org.example.probe'), ('ProcCpuUsage', 12.5),
                  ('pss', 100000), ('TotalcpuUsage', 25), ('memTotal', 8000000),
                  ('gpuPss', 10000))
        if missing == 'missing_values':
            values += (('fps', 'NA'), ('networkUp', 'NA'), ('gpu', 'NA'))
        print(''.join(f'order:{j} {key}={value}\n' for j, (key, value) in enumerate(values)),
              end='', flush=True)
        time.sleep(.06 if int(rounds) == 5 else .03)
    print('command exec finished!', flush=True)


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_inline_raw(rows):
    diagnostics = [e['payload'] for e in rows if e['event'] == 'diagnostic'
                   and e['payload'].get('stage') == 'stream_raw_segment']
    for i, part in enumerate(diagnostics):
        raw = base64.b64decode(part['base64'], validate=True)
        assert (i, len(raw), hashlib.sha256(raw).hexdigest()) == (
            part['segment_id'], part['bytes'], part['sha256'])
    for event in rows:
        if event['event'] == 'sample_batch':
            through = event['payload']['raw_evidence']['raw_segment_ids_through']
            assert 0 <= through < len(diagnostics)
            raw_event = next(e for e in rows if e['event'] == 'diagnostic'
                             and e['payload'].get('segment_id') == through)
            assert raw_event['event_seq'] < event['event_seq']
    return sum(part['bytes'] for part in diagnostics)


def check_indexed_raw(folder):
    offset = 0
    with (open_owned_spool_file(folder, 'segments.jsonl') as index,
          open_owned_spool_file(folder, 'raw.bin') as raw):
        for i, line in enumerate(index):
            segment = json.loads(line)
            assert (segment['segment_id'], segment['offset']) == (i, offset)
            payload = raw.read(segment['bytes'])
            assert (len(payload), hashlib.sha256(payload).hexdigest()) == (
                segment['bytes'], segment['sha256'])
            offset += len(payload)
        assert not raw.read(1)
    return offset


def replay_one(modules, directory, definition):
    backend_module, receiver_module, evidence_module = modules
    case, profile, scenario, stop_count, expected_status, expected_count = definition
    directory.mkdir()
    report = directory / 'report.jsonl'
    stop = threading.Event()
    calls, actions, forwarded, children = [], [], [], []
    first_ack_before_exit = None
    request, apps, help_response = synthetic_inputs()
    optional = case == 'window_optional_missing'
    if optional:
        from dataclasses import replace
        help_response = replace(help_response, stdout=help_response.stdout +
                                '-f fps\n-t temperature\n-net network\n-g gpu\n')
    with patch('perfcollectharmony.hdc.find_hdc', return_value='synthetic-never-executed'):
        backend = backend_module.HarmonyBackend(capture_profile=profile,
            include_fps=optional, include_temperature=optional, include_network=optional, include_gpu=optional)
    backend.configure_capture_output(report)
    backend.set_process_evidence_root(directory / 'preparation')
    receiver = receiver_module.BatchReceiver(report, case, 'harmonyos', execution='local_synthetic_wired')
    expected_rounds = 5 if optional else 30

    def shell(key, command, *, timeout_s):
        assert key == request.connect_key and command == 'SP_daemon --help' and timeout_s == 10
        return help_response

    local_popen = subprocess.Popen
    def spawn_synthetic(argv, *args, **kwargs):
        assert argv[0] == sys.executable
        assert (argv[1:3] == [str(ROOT / 'tools' / 'probe_owned_n60.py'), '--synthetic-child']
                or argv[1:4] == ['-B', str(Path(__file__).resolve()), '--window-child'])
        child = local_popen(argv, *args, **kwargs)
        children.append(child)
        return child

    def emit(event):
        nonlocal first_ack_before_exit
        if event['event'] == 'sample_batch':
            assert len(event['payload']['samples']) == 1
            assert event['payload']['samples'][0]['seq'] == receiver.count
            if case == 'slow_receiver':
                time.sleep(.03)
        ack = receiver.emit(event)
        assert ack.get('durable') is True
        if event['event'] == 'sample_batch' and first_ack_before_exit is None:
            first_ack_before_exit = children[0].poll() is None
        forwarded.append(event)
        if (event['event'] == 'sample_batch' and stop_count == receiver.count
                or event['event'] == 'session_info' and stop_count == 0):
            stop.set()
        return ack

    def window_transport(argv, timeout_s, budget, **kwargs):
        expected = f'SP_daemon -N {expected_rounds} -PID 123 -c -r'
        if optional:
            expected += ' -f -t -net -g'
        assert argv[-1] == expected and budget == 2*1024*1024
        assert timeout_s == (25 if optional else 45)
        calls.append(argv[-1])
        return bounded_runner((sys.executable, '-B', str(Path(__file__).resolve()),
                               '--window-child', str(expected_rounds), scenario),
                              timeout_s, budget, **kwargs)

    original_stream_pid = backend.client.stream_pid
    def stream_pid(*args, **kwargs):
        assert kwargs.pop('runner', None) is None
        return original_stream_pid(*args, **kwargs, runner=window_transport)

    original_collect_owned = backend.adapter.collect_app_owned
    transport = synthetic_transport(directory / 'stop.marker', scenario, actions)
    def counted_transport(*args, **kwargs):
        calls.append('owned synthetic pipe')
        return transport(*args, **kwargs)

    def collect_owned(*args, **kwargs):
        return original_collect_owned(*args, **kwargs, transport=counted_transport)

    try:
        with (patch.object(backend.adapter, 'apps', return_value=apps),
              patch.object(backend.client, 'shell', side_effect=shell),
              patch.object(backend.adapter, 'collect_app_owned', side_effect=collect_owned),
              patch.object(backend.client, 'stream_pid', side_effect=stream_pid),
              patch('perfcollectharmony.hdc.subprocess.Popen', side_effect=spawn_synthetic)):
            result = backend.collect(case, request.connect_key, request.package, emit, stop)
    finally:
        receiver.close()

    rows = list(receiver_module.read_events(report))
    assert rows[1:] == json.loads(json.dumps(forwarded))
    terminal = rows[-1]['payload']
    samples = [e['payload'] for e in rows if e['event'] == 'sample_batch']
    assert len([e for e in rows if e['event'] == 'session_end']) == 1
    assert (result.status, result.sample_count) == (expected_status, expected_count), (case, result)
    assert len(samples) == receiver.count == result.batch_count == terminal['sample_count'] == expected_count
    assert len(calls) == len(children) == (0 if case == 'stop_before_launch' else 1)
    assert all(child.poll() is not None for child in children)
    assert first_ack_before_exit is True or case == 'stop_before_launch'
    first_running = samples[0]['round_observation']['local_process_running_at_read'] if samples else None
    assert first_running is True or case == 'stop_before_launch'
    assert len(actions) == int(case in ('stop35', 'control_failure', 'target_changed', 'target_exited'))
    if case in ('missing_values', 'window_optional_missing'):
        metrics = samples[3]['samples'][0]['metrics']
        keys = ('cpu_process_pct', 'mem_pss_kb') if case == 'missing_values' else (
            'fps', 'therm_soc_c', 'net_up_delta', 'gpu_load')
        assert all(metrics[key]['value'] is None and metrics[key]['reason_code'] for key in keys)
    if case in ('target_changed', 'target_exited'):
        assert 'PID/name mismatch' in result.reason and not stop.is_set()
    if case == 'idle_timeout':
        assert result.reason == 'idle_timeout'
    if case == 'control_failure':
        assert terminal['owned_probe']['transport']['stop_error'] == 'synthetic control channel failed'
        assert terminal['remote_cleanup'] == 'unverified'
    if case == 'stop35':
        assert terminal['owned_probe']['stop_accepted'] is True
        assert terminal['owned_probe']['owned_wait']['wait_returncode'] == 143

    history = directory / 'history'
    history.mkdir()
    shutil.copyfile(report, history / 'report.jsonl')
    saved = list(receiver_module.read_events(history / 'report.jsonl'))
    assert saved == rows
    assert receiver_module.history_sample_count(history / 'report.jsonl', case) == expected_count
    required = evidence_module.requires_archive(saved)
    archive = terminal.get('spool_archive')
    evidence = None
    if archive:
        assert required
        folder = directory / archive['directory']
        verify_owned_spool_archive(folder, archive, case)
        raw_bytes = check_indexed_raw(folder)
        assert raw_bytes == archive['indexed_raw_bytes']
        shutil.copytree(folder, history / folder.name)
        files = evidence_module.archive_files(history / 'report.jsonl', saved)
        assert len(files) == 3 and any(path.name == 'manifest.json' for path in files)
        assert {p.name.removesuffix('.gz') for p in files} == {'raw.bin', 'segments.jsonl', 'manifest.json'}
        evidence = evidence_module.evidence_status(history / 'report.jsonl', saved)
        assert evidence['complete'] == archive['raw_complete']
        if case == 'natural60':
            tampered = files[0]
            with tampered.open('ab') as stream:
                stream.write(b'X')
            try:
                assert not evidence_module.evidence_status(history / 'report.jsonl', saved)['complete']
            finally:
                with tampered.open('r+b') as stream:
                    stream.truncate(tampered.stat().st_size - 1)
            assert evidence_module.evidence_status(history / 'report.jsonl', saved)['complete']
    elif profile == 'app_window':
        assert not required
        raw_bytes = check_inline_raw(saved)
    else:
        assert case == 'stop_before_launch' and terminal['local_transport_started'] is False
        assert not (directory / 'owned-raw').exists()
        raw_bytes = 0
        # Record what the current public layer says about this no-transport
        # case; it owns the decision to require an archive for such reports.
        evidence = evidence_module.evidence_status(history / 'report.jsonl', saved) if required else None

    history_view = receiver_module.read_report_rows(history / 'report.jsonl')
    assert history_view[0].get('evidence_status') == evidence
    summary = {'case': case, 'profile': profile, **asdict(result),
        'transport_calls': len(calls), 'owned_stop_actions': len(actions),
        'first_point_while_local_process_running': first_running,
        'first_durable_ack_before_local_process_exit': first_ack_before_exit,
        'local_child_reaped': bool(children), 'history_sample_count': len(samples),
        'remote_cleanup': terminal['remote_cleanup'], 'raw_bytes': raw_bytes,
        'device_qualification': terminal.get('device_qualification') or terminal['readiness']['status'],
        'archive_files': archive['files'] if archive else [], 'public_archive_required': required,
        'public_archive_status': evidence, 'history_relocated_verified': True,
        'evidence_origin': 'local_synthetic'}
    (directory / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    return summary


def replay_cases(public_root, output):
    collector = Path(public_root).resolve() / 'collector'
    sources = (
        ('harmony_backend', 'perfcollect.adapters.harmonyos.harmony_backend'),
        ('platform_capture', 'platform_capture'),
        ('platform_evidence', 'perfcollect.storage.platform_evidence'),
    )
    names, paths = [], []
    for legacy, qualified in sources:
        path = collector.joinpath(*qualified.split('.')).with_suffix('.py')
        if path.is_file():
            names.append(qualified)
            paths.append(path)
        else:
            names.append(legacy)
            paths.append(collector / (legacy + '.py'))
    hashes = {str(path): file_sha256(path) for path in paths}
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(collector))
    try:
        modules = tuple(importlib.import_module(name) for name in names)
        assert all(Path(module.__file__).resolve() == path for module, path in zip(modules, paths))
        summaries = [replay_one(modules, output / definition[0], definition) for definition in CASES]
    finally:
        sys.path.remove(str(collector))
        sys.dont_write_bytecode = previous
    assert all(file_sha256(Path(path)) == digest for path, digest in hashes.items())
    manifest = {'public_sources_sha256': hashes, 'public_source_unchanged': True,
                'evidence_origin': 'local_synthetic', 'cases': summaries}
    (output / 'summary.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    manifest = replay_cases(args.public_root, args.output)
    print(json.dumps([{k: c[k] for k in ('case', 'status', 'sample_count', 'owned_stop_actions',
                                        'history_relocated_verified')} for c in manifest['cases']]))
    return 0


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--window-child':
        window_child(*sys.argv[2:])
    else:
        raise SystemExit(main())
