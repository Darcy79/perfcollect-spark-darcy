"""Explain saved bm CommandResult / adapter.apps JSON; never runs a command."""
from __future__ import annotations

import argparse
from dataclasses import fields
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.app_labels import diagnose_label_response,is_label_bundle_name
from perfcollectharmony.hdc import CommandResult


def inspect_saved_response(payload, package=None):
    """Only explicit saved transport fields can establish a completed response."""
    if package is not None and not is_label_bundle_name(package):
        raise ValueError('invalid package')
    if not isinstance(payload, dict):
        raise ValueError('expected an object containing saved command evidence')
    evidence = payload.get('evidence')
    if 'evidence' in payload and evidence is not None and not isinstance(evidence, dict):
        raise ValueError('evidence must be an object')
    response = (evidence or {}).get('labels') if 'evidence' in payload else payload
    if not isinstance(response, dict) or not all(k in response for k in ('stdout', 'stderr', 'returncode')):
        return {'status': 'missing_evidence', 'reason': 'labels_command_evidence_not_saved',
                'labels': {}, 'issues': {}, 'retail_support': 'unverified'}
    needed = ('argv', 'timed_out', 'output_complete', 'output_limited')
    if any(k not in response for k in needed):
        return {'status': 'missing_evidence', 'reason': 'label_transport_evidence_incomplete',
                'missing_fields': [k for k in needed if k not in response], 'labels': {}, 'issues': {}}
    if (not isinstance(response['stdout'], str) or not isinstance(response['stderr'], str) or
            type(response['returncode']) is not int or not isinstance(response['argv'], (list, tuple)) or
            any(not isinstance(part, str) for part in response['argv']) or
            any(type(response[key]) is not bool for key in needed[1:])):
        raise ValueError('invalid saved CommandResult field types')
    names = {field.name for field in fields(CommandResult)}
    command = CommandResult(**{key: tuple(value) if key == 'argv' else value
                               for key, value in response.items() if key in names})
    diagnosis = diagnose_label_response(command)
    if package is not None:
        detail = diagnosis['issues'].get(package)
        diagnosis['requested_package'] = package
        diagnosis['package_result'] = {'label': diagnosis['labels'].get(package),
            'reason': detail['reason'] if detail else
                'package_not_in_label_response' if diagnosis['record_count'] is not None else diagnosis['reason'],
            'resource_reference': detail.get('resource_reference') if detail else None,
            'resource_id': detail.get('resource_id') if detail else None}
    return {**diagnosis, 'retail_support': 'unverified', 'device_commands_executed': False,
            'input_command': list(command.argv), 'input_returncode': command.returncode,
            'note': 'Only diagnoses saved evidence. Unresolved resources are not names; no resource resolution attempted.'}


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线解析已保存的应用名查询证据；不连接手机')
    parser.add_argument('--response', type=Path, required=True, help='CommandResult JSON或含evidence.labels的apps响应')
    parser.add_argument('--package')
    parser.add_argument('--out', type=Path, required=True, help='新文件，拒绝覆盖')
    args = parser.parse_args(argv)
    try:
        if args.response.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('saved response exceeds 8 MiB input budget; do not clip evidence')
        data = args.response.read_bytes()
        diagnosis = inspect_saved_response(json.loads(data.decode('utf-8-sig')), args.package)
        diagnosis['input_file'] = str(args.response.resolve())
        diagnosis['input_file_sha256'] = hashlib.sha256(data).hexdigest()
        with args.out.open('x', encoding='utf-8') as stream:
            json.dump(diagnosis, stream, ensure_ascii=False, indent=2)
    except (OSError, ValueError, RecursionError) as exc:
        print('[ERROR]', exc)
        return 2
    print('[PASS] saved evidence inspected:', diagnosis['status'], diagnosis.get('reason'))
    print('[INFO] no device command executed; diagnosis:', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
