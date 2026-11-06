"""Exercise the CLI-installed SIGINT handler with a fake device backend."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.session import SessionResult


def load_cli():
    spec = importlib.util.spec_from_file_location('harmony_cli_stop_test', ROOT / 'tools/run_collector.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CliStopTests(unittest.TestCase):
    def test_sigint_handler_finishes_active_chunk_and_restores_previous_handler(self):
        cli = load_cli()
        previous = signal.getsignal(signal.SIGINT)
        class Client:
            calls = 0
            def select_target(self, key):
                return SimpleNamespace(connect_key='FAKE')
            def shell(self, key, command, timeout_s=15):
                if command.startswith('param get'):
                    return CommandResult(('hdc',), 0, 'device', '')
                self.calls += 1
                signal.raise_signal(signal.SIGINT)
                text = 'order:0 timestamp=1000\norder:1 ProcId=123\norder:2 ProcAppName=com.example.app\norder:3 fps=60\ncommand exec finished!\n'
                return CommandResult(('hdc',), 0, text, '')
        client = Client()
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(cli, 'find_hdc', return_value='fake'), patch.object(cli, 'HdcClient', return_value=client), contextlib.redirect_stdout(output):
                code = cli.main(['--package', 'com.example.app', '--duration', '0', '--chunk-rounds', '1', '--output', temp])
            self.assertEqual(0, code)
            self.assertEqual(1, client.calls)
            self.assertIn('等待当前 SP_daemon 批次结束', output.getvalue())
            capture = next(Path(temp).glob('*/capture.jsonl'))
            end = json.loads(capture.read_text(encoding='utf-8').splitlines()[-1])
            self.assertEqual(('complete', 'user_stop', 1), (end['status'], end['reason'], end['sample_count']))
            self.assertTrue(capture.with_suffix('.html').exists())
        self.assertEqual(previous, signal.getsignal(signal.SIGINT))

    def test_report_failure_returns_exit_two_and_restores_handler(self):
        cli = load_cli()
        previous = signal.getsignal(signal.SIGINT)
        with tempfile.TemporaryDirectory() as temp:
            client = SimpleNamespace(select_target=lambda key: SimpleNamespace(connect_key='FAKE'))
            result = SessionResult(Path(temp) / 'capture.jsonl', None, 2, 'complete', 'duration', '报告生成失败：模拟故障')
            with patch.object(cli, 'find_hdc', return_value='fake'), patch.object(cli, 'HdcClient', return_value=client), patch.object(cli, 'run_session', return_value=result), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(2, cli.main(['--package', 'com.example.app']))
            self.assertIn('报告生成失败', stderr.getvalue())
        self.assertEqual(previous, signal.getsignal(signal.SIGINT))
