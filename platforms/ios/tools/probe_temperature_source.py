"""Default-off, single-read Diagnostics probe; explicit --execute requires a paired USB device."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]


def write_json(path, value):
    with path.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


async def capture(output, device, *, connect=None, factory=None):
    sys.path.insert(0, str(ROOT / 'src'))
    from perfcollectios.temperature_source import TemperatureSource
    if connect is None:
        from pymobiledevice3.lockdown import create_using_usbmux
        connect = create_using_usbmux
    report = {'device_commands': True, 'attempts': 1, 'read_limit': 1,
              'real_support_and_units': 'unverified', 'remote_cleanup': 'unknown',
              'scope': 'Selected decoded temperature fields only; no app attribution'}
    parent = None
    source = None
    try:
        parent = await asyncio.wait_for(connect(serial=device, connection_type='USB', autopair=False), 4)
        if not parent.paired:
            raise RuntimeError('Probe requires an existing valid pairing; automatic pairing disabled')
        with (output / 'temperature.native.jsonl').open('xb') as raw_file, \
                (output / 'observations.jsonl').open('xb') as observations:
            def persist(stream, value):
                data = (json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
                offset = stream.tell()
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                return {'durable': True, 'reference': {'file': Path(stream.name).name,
                        'offset': offset, 'length': len(data), 'sha256': hashlib.sha256(data).hexdigest()}}

            source = TemperatureSource(parent, lambda value: persist(raw_file, value), factory=factory,
                                       max_points=1, max_duration_s=8, stage_timeout_s=3, stop_timeout_s=2,
                                       use_iopm_temperature_contract=True)
            async with source:
                report['summary'] = await source.run(lambda value: persist(observations, value), threading.Event())
            report['status'] = 'complete'
    except BaseException as exc:
        report.update(status='failed', error_type=type(exc).__name__, code=getattr(exc, 'code', None))
        report['error_evidence'] = getattr(exc, 'evidence', None)
        if source is not None:
            report['summary'] = source.last_summary
    finally:
        if parent is not None:
            try:
                await asyncio.wait_for(parent.close(), 2)
                report['parent_cleanup'] = 'local_call_returned'
            except BaseException as exc:
                report['parent_cleanup'] = {'status': 'failed', 'error_type': type(exc).__name__}
                if report.get('status') != 'failed':
                    report.update(status='failed', code='cleanup_failed')
        write_json(output / 'report.json', report)
    return 0 if report['status'] == 'complete' else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--device', help='Explicit paired USB serial; no automatic device selection')
    parser.add_argument('--output', type=Path, help='Fresh directory; needed only for --execute')
    parser.add_argument('--_child', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.execute:
        print(json.dumps({'device_commands': False, 'sdk_imported': False, 'default': 'describe_only',
                          'read_limit': 1, 'method': 'DiagnosticsService.get_battery',
                          'sensor_policy': 'IOPMPowerSource root Temperature fixed centi-Celsius when unit absent; explicit unit takes precedence',
                          'real_support_and_units': 'not_tested', 'hard_process_timeout_s': 25}))
        return 0
    if not args.device or not args.output:
        parser.error('--execute requires explicit --device and fresh --output')
    output = args.output.resolve()
    if args._child:
        if os.name == 'nt':
            import ctypes
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        return asyncio.run(capture(output, args.device))
    output.mkdir(parents=False, exist_ok=False)
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--execute', '--_child',
               '--device', args.device, '--output', str(output)]
    with (output / 'child.stdout.log').open('xb') as stdout, (output / 'child.stderr.log').open('xb') as stderr:
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        try:
            returncode = process.wait(timeout=25)
            outcome = {'status': 'exited', 'returncode': returncode}
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            process.kill()
            process.wait(timeout=5)
            returncode = 1
            outcome = {'status': 'forced_reap', 'cause': type(exc).__name__, 'remote_cleanup': 'unknown'}
    write_json(output / 'process.json', outcome)
    print(json.dumps({'output': str(output), **outcome}))
    return returncode


if __name__ == '__main__':
    raise SystemExit(main())
