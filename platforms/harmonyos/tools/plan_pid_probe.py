"""Produce a plan from recorded help/ps only. There is no execute option."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.pid_probe import pid_probe_plan


def main(argv=None):
    parser = argparse.ArgumentParser(description='从保存的真机help/ps生成PID专项计划；无执行选项')
    parser.add_argument('report', type=Path); parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--rounds', type=int, choices=(1, 5), default=1)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--hidumper-evidence', type=Path, help='optional saved probe.json containing hidumper_help')
    args = parser.parse_args(argv)
    output = args.out.resolve()
    if not output.is_relative_to(ROOT / 'docs-local') or output == ROOT / 'docs-local':
        raise ValueError('new output directory under this repository docs-local required')
    info = first = None
    with args.report.open('rb') as stream:
        for _ in range(10000):
            line = stream.readline(8 * 1024 * 1024 + 2)
            if not line: break
            if len(line) > 8 * 1024 * 1024 + 1 or not line.endswith(b'\n'):
                raise ValueError('invalid report line')
            row = json.loads(line)
            if row.get('event') == 'session_info': info = row['payload']
            if row.get('payload', {}).get('stage') == 'first_response': first = row['payload']; break
    help_data = first['provenance']['evidence']['sp_help']
    if help_data['stdout'].get('truncated') or help_data['stderr'].get('truncated'):
        raise ValueError('truncated help is not complete evidence')
    help_result = CommandResult(tuple(help_data['argv']), help_data['returncode'],
        help_data['stdout']['text'], help_data['stderr']['text'], timed_out=help_data['timed_out'],
        output_complete=help_data['transport']['output_complete'],
        output_limited=help_data['transport']['output_limited'])
    hidumper = None
    if args.hidumper_evidence is not None:
        saved = json.loads(args.hidumper_evidence.read_text(encoding='utf-8'))['commands']['hidumper_help']
        if not saved.get('ok') or saved.get('timed_out'):
            raise ValueError('recorded hidumper help command failed')
        # Legacy saved text is a planning clue; it has no explicit transport completeness marker.
        hidumper = CommandResult(tuple(saved['argv']), saved['returncode'], saved['stdout'], saved['stderr'])
    plan = pid_probe_plan(info['host_selection_evidence'], info['capture_request']['package'],
                          args.pid, help_result, rounds=args.rounds, hidumper_help_response=hidumper)
    if args.hidumper_evidence is not None:
        plan['hidumper_help_integrity'] = 'legacy saved text; explicit completeness marker absent; plan clue only'
        plan['hidumper_help_source'] = str(args.hidumper_evidence.resolve())
    output.mkdir(parents=True, exist_ok=False)
    with (output / 'plan.json').open('x', encoding='utf-8') as stream:
        json.dump(plan, stream, ensure_ascii=False, indent=2)
    print('[PLAN ONLY]', plan['command'], '; production disabled; no device command executed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
