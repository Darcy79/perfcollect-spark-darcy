"""Read one paired USB Wi-Fi snapshot and retain redacted association indicators."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectios.device_network import association_indicators


async def capture(serial):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.diagnostics import DiagnosticsService

    result = {'format': 'perfcollectios-wifi-association-indicators-v1', 'status': 'failed',
              'source': 'pymobiledevice3.DiagnosticsService.get_wifi', 'cleanup': {}}
    parent = service = None
    try:
        async with asyncio.timeout(4):
            parent = await create_using_usbmux(serial=serial, connection_type='USB', autopair=False, pair_timeout=0)
        usb = getattr(getattr(parent, 'service', None), 'mux_device', None)
        if parent.udid != serial or parent.paired is not True or getattr(usb, 'connection_type', None) != 'USB':
            raise ValueError('Trusted paired USB identity required')
        service = DiagnosticsService(parent)
        async with asyncio.timeout(2):
            await service.connect()
            result['observation'] = association_indicators(await service.get_wifi())
        result['status'] = 'complete'
    except Exception as exc:
        result['error_type'] = type(exc).__name__
    finally:
        for name, owner in (('diagnostics', service), ('lockdown', parent)):
            if owner is None:
                continue
            try:
                async with asyncio.timeout(1):
                    await owner.close()
                result['cleanup'][name] = 'local_call_returned'
            except Exception as exc:
                result['cleanup'][name] = type(exc).__name__
                result['status'] = 'failed'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--device', help='Explicit paired USB serial')
    parser.add_argument('--output', type=Path, help='Exclusive output file')
    parser.add_argument('--_child', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.execute:
        print(json.dumps({'status': 'describe_only', 'device_commands': False,
                          'query': 'get_wifi', 'hard_timeout_s': 10}))
        return 0
    if not args.device or args.output is None:
        parser.error('--execute requires --device and --output')
    if args._child:
        print(json.dumps(asyncio.run(capture(args.device)), allow_nan=False))
        return 0
    with args.output.open('x', encoding='utf-8') as out:
        try:
            worker = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), *sys.argv[1:], '--_child'],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            report = json.loads(worker.stdout)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            report = {'status': 'failed', 'error_type': type(exc).__name__}
        out.write(json.dumps(report, indent=2, allow_nan=False) + '\n')
        out.flush()
        os.fsync(out.fileno())
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
