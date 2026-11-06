"""One-shot label evidence entry; plan-only unless both execution flags given."""
from dataclasses import asdict
import argparse
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.hdc import HdcClient, HdcError
from perfcollectharmony.app_labels import diagnose_label_response
from perfcollectharmony.label_evidence import label_query_record
from perfcollectharmony.failures import classify_failure


def save_json(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush(); os.fsync(stream.fileno())


def capture_once(client, connect_key, output, *, execute=False, authorized=False):
    if not isinstance(connect_key, str) or not connect_key.strip() or any(ord(c) < 32 for c in connect_key):
        raise ValueError('explicit valid connect_key required')
    plan = {'format': 'harmony-single-label-capture-v1', 'execution': 'plan_only',
        'connect_key': connect_key, 'operation': 'HdcClient.app_labels', 'command_count': 1,
        'command': 'bm dump -a -l', 'timeout_s': 10, 'performance_capture': False,
        'no_discovery_or_retry': True, 'device_commands_executed': False}
    if not execute:
        return plan
    if not authorized:
        raise ValueError('explicit current authorization required; no command executed')
    budget = getattr(client, 'output_budget_bytes', None)
    if type(budget) is not int or not 1 <= budget <= 2 * 1024 * 1024:
        raise ValueError('bounded client with 1..2097152 byte budget required')
    output = Path(output)
    if any(output.resolve().is_relative_to(path) for path in (ROOT / 'probe-output', ROOT / 'collector/output')):
        raise ValueError('historical probe/capture directories are read-only; select a new docs-local directory')
    output.mkdir(parents=True, exist_ok=False)
    save_json(output / 'request.json', {**plan, 'execution': 'authorized_single_query',
        'client_output_budget_bytes': budget, 'context': 'caller selected target; no model/language/user queries'})
    started = time.monotonic_ns()
    try:
        response = client.app_labels(connect_key)
    except (OSError, HdcError) as exc:
        finished = time.monotonic_ns()
        record = label_query_record(connect_key=connect_key, state='no_result', exception=exc,
            started=started, finished=finished, output_budget_bytes=budget)
        save_json(output / 'failure.json', {'status': 'failed', 'failure': classify_failure(exception=exc),
            'label_query': record, 'response': None, 'reason': 'command did not return; no successful raw result invented'})
        return {'status': 'failed', 'output': str(output), 'command_attempts': 1}
    finished = time.monotonic_ns()
    # Persist the full returned record before parsing or projecting anything.
    save_json(output / 'response.json', {'execution': 'device_capture', 'evidence': {'labels': asdict(response)}})
    diagnosis = diagnose_label_response(response)
    record = label_query_record(connect_key=connect_key, state='returned', response=response,
        diagnostics=diagnosis, started=started, finished=finished, output_budget_bytes=budget)
    save_json(output / 'diagnosis.json', {'diagnosis': diagnosis, 'label_query': record,
        'original_response': 'response.json', 'device_commands_executed': 1,
        'retail_support': 'only this returned evidence; no general capability inference'})
    return {'status': diagnosis['status'], 'reason': diagnosis['reason'], 'output': str(output),
            'command_attempts': 1, 'command_ok': response.ok}


def main(argv=None):
    parser = argparse.ArgumentParser(description='默认只出计划；明确授权后仅一次bm查询并先存原文，不跑性能采集')
    parser.add_argument('--hdc', required=True, help='显式hdc路径；不做find_hdc版本探测')
    parser.add_argument('--connect-key', required=True)
    parser.add_argument('--out', type=Path, required=True, help='执行时新建目录，拒绝覆盖')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--authorized', action='store_true')
    args = parser.parse_args(argv)
    try:
        # Constructing a client performs no discovery, version query or command.
        result = capture_once(HdcClient(args.hdc, output_budget_bytes=2 * 1024 * 1024),
            args.connect_key, args.out, execute=args.execute, authorized=args.authorized)
    except (OSError, ValueError) as exc:
        print('[ERROR]', exc)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('execution') == 'plan_only' or result.get('command_ok') else 2


if __name__ == '__main__':
    raise SystemExit(main())
