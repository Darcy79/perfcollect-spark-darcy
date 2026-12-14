"""Actual synthetic collect -> public durable receiver -> history HTTP, no HDC.

Public sources are imported read-only. All generated data is confined to a new
directory under this repository's docs-local. No browser or device is opened.
"""
from contextlib import contextmanager
import argparse
import hashlib
import http.client
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from unittest.mock import patch
from urllib.parse import urlencode

from build_hosted_fixtures import ROOT, PACKAGE, SCENARIOS, hosted_case
from build_reliability_fixtures import sample_expectations
from build_contract_fixtures import encode


def require(condition, message):
    if not condition:
        raise ValueError(message)


def save(path, value):
    with path.open('xb') as stream:
        stream.write(encode(value))


def _public_sources(source):
    collector = source / 'collector'
    sources = (
        ('platform_capture', None), ('capture_storage', 'perfcollect.storage.capture_storage'),
        ('web', 'perfcollect.workbench.web'), ('harmony_backend', 'perfcollect.adapters.harmonyos.harmony_backend'),
    )
    resolved = []
    for name, qualified in sources:
        if qualified is not None:
            path = collector.joinpath(*qualified.split('.')).with_suffix('.py')
            if path.is_file():
                resolved.append((name, qualified, path))
                continue
        resolved.append((name, None, collector / (name + '.py')))
    return resolved


@contextmanager
def public_modules(source):
    collector = source / 'collector'
    previous_path = list(sys.path); previous_bytecode = sys.dont_write_bytecode
    sys.path.insert(0, str(collector)); sys.dont_write_bytecode = True
    try:
        loaded = []
        for name, qualified, path in _public_sources(source)[:3]:
            if qualified is not None:
                module = importlib.import_module(qualified)
                require(Path(module.__file__).resolve() == path.resolve(), 'unexpected public module: ' + qualified)
            else:
                spec = importlib.util.spec_from_file_location('_hosted_public_' + name, path)
                module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
            loaded.append(module)
        yield loaded
    finally:
        sys.path[:] = previous_path; sys.dont_write_bytecode = previous_bytecode


def request_json(port, route):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        connection.request('GET', route)
        response = connection.getresponse(); raw = response.read(8 * 1024 * 1024 + 1)
        require(response.status == 200, 'history HTTP status ' + str(response.status))
        require(len(raw) <= 8 * 1024 * 1024, 'history audit response exceeds budget')
        return json.loads(raw)
    finally:
        connection.close()


def run(public_source, output):
    source = Path(public_source).resolve(); output = Path(output).resolve()
    require(output.is_relative_to(ROOT / 'docs-local') and output != ROOT / 'docs-local',
            'output must be a new directory under this repository docs-local')
    require(not output.is_relative_to(source), 'public project is read-only')
    source_files = [path for _, _, path in _public_sources(source)]
    hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files}
    output.mkdir(parents=True, exist_ok=False)
    history_root = output / 'history'; history_root.mkdir()
    reports = []; total = 0
    # Any accidental process launch is a failure; only loopback HTTP is used.
    with patch('subprocess.Popen', side_effect=AssertionError('offline audit forbids process launch')):
        with public_modules(source) as (capture, storage, web):
            for index, scenario in enumerate((*SCENARIOS, 'short-switch')):
                short = scenario == 'short-switch'
                actual = 'switch_mini_program' if short else scenario
                stamp = '20261020_' + str(index).zfill(6)
                paths = storage.capture_paths(history_root, 'harmonyos', stamp)
                Path(paths.jsonl).parent.mkdir(parents=True, exist_ok=False)
                receiver = capture.BatchReceiver(paths.jsonl, 'hosted-' + actual, 'harmonyos', execution='synthetic')
                try:
                    events, expected = hosted_case(actual, profile='complete-5-experimental' if short else 'complete-10',
                        normalize=False, emit_sink=receiver.emit,
                        apps_sink=lambda response, name=scenario: save(output / (name + '.apps.json'), response))
                    require(receiver.count == expected['sample_count'], scenario + ': receiver count mismatch')
                    require(receiver.end_status == expected['terminal_status'], scenario + ': terminal mismatch')
                finally:
                    receiver.close()
                saved = list(capture.read_events(paths.jsonl))
                require(saved[0].get('format') == 'perfcollect-platform-v1', 'history format missing')
                require(saved[1:] == json.loads(encode(events)), scenario + ': durable events changed')
                require(sample_expectations(saved[1:]) == sample_expectations(events), 'durable sample hashes changed')
                samples = [s for e in events if e['event'] == 'sample_batch' for s in e['payload']['samples']]
                for sample in samples:
                    require(sample['target']['app_id'] == PACKAGE and sample['target']['process_id'] == 123,
                            'nonselected host sample admitted')
                    require(sample['hosted_target']['mini_program_attribution'] == 'unknown', 'mini ownership invented')
                    require(sample['hosted_target']['mini_program_render_target'] is None, 'render ownership invented')
                    require(sample['metrics']['fps']['scope'] == 'unknown', 'FPS scope strengthened')
                    require(sample['metrics']['cpu_process_pct']['scope'] == 'process', 'CPU process scope lost')
                    require(sample['metrics']['mem_pss_kb']['scope'] == 'process', 'PSS process scope lost')
                total += len(samples)
                reports.append({'scenario': scenario, 'report_name': str(paths.report_name).replace('\\', '/'),
                    **sample_expectations(events), 'collect_raised': expected['raised'],
                    'apps': scenario + '.apps.json', 'execution': 'synthetic'})
                save(output / (scenario + '.expected.json'), expected)
            server = web.WebServer(port=0, output_dir=str(history_root))
            try:
                port = server.start()
                require(port != 8710, 'HDC service port must not be used')
                runs = request_json(port, '/api/runs')
                require(len(runs) == len(reports), 'history run count mismatch')
                for report in reports:
                    entry = next((r for r in runs if r['name'].replace('\\', '/') == report['report_name']), None)
                    require(entry is not None, 'history run missing: ' + report['scenario'])
                    require((entry['platform'], entry['points'], entry['format']) ==
                        ('harmonyos', report['sample_count'], 'perfcollect-platform-v1'), 'history run summary mismatch')
                    rows = request_json(port, '/api/report?' + urlencode({'name': report['report_name']}))
                    expected_rows = list(capture.read_events(history_root / report['report_name']))
                    require(rows == expected_rows, 'history HTTP altered events or attribution')
                    require(sample_expectations(rows[1:])['mapped_samples_sha256'] == report['mapped_samples_sha256'],
                            'history HTTP metric hash mismatch')
                    report['history_http_equal'] = True
                    report['history_file_sha256'] = hashlib.sha256((history_root / report['report_name']).read_bytes()).hexdigest()
            finally:
                server.stop()
                if server._httpd: server._httpd.server_close()
                if server._thread: server._thread.join(2)
    require(all(hashlib.sha256(path.read_bytes()).hexdigest() == hashes[str(path)] for path in source_files),
            'public source changed during audit; rerun against stable snapshot')
    summary = {'format': 'harmony-hosted-history-audit-v1', 'execution': 'synthetic',
        'device_commands_executed': False, 'public_source_sha256': hashes, 'public_files_modified': False,
        'cases': reports, 'sample_count': total, 'all_passed': True,
        'limit': 'No live phone, UI rendering or mini-program attribution verified.',
        'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            'tools/verify_hosted_history.py', 'tools/build_hosted_fixtures.py',
            'src/perfcollectharmony/hosted_target.py', 'src/perfcollectharmony/adapter.py')}}
    save(output / 'summary.json', summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='collect_hosted→公共落盘→历史HTTP纯离线联验')
    parser.add_argument('--public-source', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv)
    result = run(args.public_source, args.out)
    print('[PASS]', len(result['cases']), 'direct hosted/history cases;', result['sample_count'], 'samples')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
