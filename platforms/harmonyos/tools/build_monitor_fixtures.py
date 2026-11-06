"""Portable synthetic labels and TCP fixtures; chip power is disabled."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.battery_power import chip_power_capability
from perfcollectharmony.hdc import CommandResult, HdcClient, parse_targets
from perfcollectharmony.wireless import TcpConnector, TcpEndpoint, ExistingTcpConfig
from build_bridge_fixtures import fake_runner, stable_projection
from build_contract_fixtures import encode


def fixture_files():
    def labels_runner(argv, timeout):
        if argv[-1] == 'bm dump -a -l':
            return CommandResult(tuple(argv), 0, '[{"bundleName":"com.example.app","label":"示例游戏"}]', '')
        return fake_runner('online')(argv, timeout)
    adapter = HarmonyAdapter(HdcClient('synthetic', runner=labels_runner))
    labels = adapter.apps('PHONE', include_labels=True, connection_scope='synthetic-connection',
        language_scope='zh-CN', user_scope='synthetic-active-user')
    model = adapter.preflight('PHONE', include_metadata=True)
    config = ExistingTcpConfig(TcpEndpoint.parse('192.0.2.50:65512'), 'synthetic-new-connection')
    tcp = {}
    for case in ('disabled', 'connected', 'timeout', 'unauthorized', 'cancel'):
        stop = threading.Event()
        class Client:
            output_budget_bytes = 2097152
            def connect_tcp(self, endpoint, timeout_s=10):
                if case == 'cancel':
                    stop.set()
                return CommandResult(('synthetic', 'tconn', endpoint.connect_key),
                    -1 if case == 'timeout' else 0, '[Fail]Unauthorized' if case == 'unauthorized' else 'Connect OK',
                    '', timed_out=case == 'timeout')
            def list_targets(self):
                text = 'PHONE USB Connected synthetic hdc\n192.0.2.50:65512 TCP Connected synthetic hdc'
                return CommandResult(('synthetic', 'list', 'targets', '-v'), 0, text, ''), parse_targets(text)
        tcp[case] = TcpConnector(Client(), enabled=case != 'disabled').connect(config, stop)
    payloads = {'labels.json': {'execution': 'synthetic', 'apps': labels, 'device': model},
                'chip-power-disabled.json': {'execution': 'synthetic', 'capability': chip_power_capability()},
                'tcp.json': {'execution': 'synthetic', 'device_commands_executed': False, 'cases': tcp}}
    files = {}; manifest = {}
    for name, payload in payloads.items():
        stable, pointers = stable_projection(payload)
        files[name] = encode(stable)
        manifest[name] = {'sha256': hashlib.sha256(files[name]).hexdigest(), 'normalized_host_clock_pointers': pointers}
    files['manifest.json'] = encode({'format': 'harmony-monitor-fixtures-v1', 'execution': 'synthetic',
        'files': manifest, 'retail_support': 'unverified', 'device_commands_executed': False})
    return files


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成中文名/TCP及芯片功耗关闭状态夹具，不访问设备')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    files = fixture_files()
    args.out.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        with (args.out / name).open('xb') as stream:
            stream.write(data)
    print(f'[PASS] synthetic monitor fixtures: {args.out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
