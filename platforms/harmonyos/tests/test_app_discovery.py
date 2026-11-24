from http.client import HTTPConnection
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.app_discovery import parse_running_apps,discover_apps,discover_devices
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult,HdcClient,HdcError
from perfcollectharmony.controller import CaptureController
from perfcollectharmony.web import make_server

PROCESSES='''UID PID PPID C STIME TTY TIME CMD
2000 10 1 0 12:00:00 ? 00:00:01 com.example.game
2000 11 1 0 12:00:00 ? 00:00:01 com.example.game
2000 12 1 0 12:00:00 ? 00:00:01 com.example.game:child
2001 20 1 0 12:00:00 ? 00:00:01 com.example.music
root 30 1 0 12:00:00 ? 00:00:01 sh
'''
ABILITIES='''User ID #100
 AbilityRecord ID #1
 bundle name [com.example.music]
 state #BACKGROUND start time [1]
 app state #FOREGROUND
 AbilityRecord ID #2
 bundle name [com.example.game]
 state #FOREGROUND start time [2]
 app state #FOREGROUND
'''

def client_for(processes=PROCESSES,abilities=ABILITIES,process_code=0,ability_code=0,targets='DEVICE USB Ready Phone hdc'):
    def runner(args,timeout):
        if args[1]=='list':return CommandResult(tuple(args),0,targets,'')
        command=args[-1]
        if command=='ps -ef':return CommandResult(tuple(args),process_code,processes,'process stderr')
        if command=='aa dump -l':return CommandResult(tuple(args),ability_code,abilities,'ability stderr')
        raise AssertionError(args)
    return HdcClient('hdc',runner)

class AppDiscoveryTests(unittest.TestCase):
    def test_exact_process_names_group_pids_and_sort_foreground(self):
        apps=parse_running_apps(PROCESSES,ABILITIES)
        self.assertEqual(['com.example.game','com.example.music'],[a['package'] for a in apps])
        self.assertEqual([10,11],apps[0]['pids'])
        self.assertIs(True,apps[0]['foreground'])
        self.assertIs(False,apps[1]['foreground'])

    def test_unrecognized_state_stays_unknown_and_invalid_pid_is_ignored(self):
        self.assertEqual([],parse_running_apps('u -1 1 0 12:00 ? 00:00 com.example.bad',''))
        apps=parse_running_apps(PROCESSES,ABILITIES.replace('state #FOREGROUND','state #CUSTOM').replace('state #BACKGROUND','state #CUSTOM'))
        self.assertTrue(all(a['foreground'] is None for a in apps))

    def test_multiple_abilities_keep_any_foreground_page(self):
        abilities=ABILITIES+'\n AbilityRecord ID #3\n bundle name [com.example.game]\n state #BACKGROUND\n'
        self.assertIs(True,parse_running_apps(PROCESSES,abilities)[0]['foreground'])

    def test_snapshot_only_uses_read_only_commands_at_device_boundary(self):
        commands=[]
        paired = threading.Barrier(2)
        def runner(args,timeout):
            commands.append((args,timeout))
            paired.wait(timeout=2)
            return CommandResult(tuple(args), 0, args[-1], 'separate stderr')
        client = HdcClient('hdc', runner)
        with self.assertRaisesRegex(ValueError, 'explicit HDC connect key'):
            client.app_snapshot('')
        processes, abilities = client.app_snapshot('DEVICE')
        expected = [('hdc','-t','DEVICE','shell',command) for command in ('ps -ef', 'aa dump -l')]
        self.assertCountEqual(expected, [argv for argv, _ in commands])
        self.assertTrue(all(0 < timeout <= 20 for _, timeout in commands))
        self.assertEqual(expected, [result.argv for result in (processes, abilities)])
        self.assertEqual(['ps -ef', 'aa dump -l'], [result.stdout for result in (processes, abilities)])

    def test_sdk_preserves_independent_failure_and_other_receipt_on_usb_and_tcp(self):
        base = CommandResult(('fixture',), 0, 'prefix', 'separate stderr')
        failures = ((replace(base, returncode=7), 'unknown_failure'),
                    (replace(base, timed_out=True, output_complete=False), 'timeout'),
                    (replace(base, output_limited=True, output_complete=False), 'output_budget_exceeded'),
                    (replace(base, output_complete=False), 'incomplete_transport'),
                    (OSError('synthetic launch failure'), 'tool_unavailable'))
        for transport, key in (('USB', 'USB-TEST'), ('TCP', '192.0.2.11:5555')):
            for failed_name, failed_command in (('processes', 'ps -ef'), ('abilities', 'aa dump -l')):
                for bad, code in failures:
                    with self.subTest(transport=transport, field=failed_name, code=code):
                        paired = threading.Barrier(2)
                        calls = []

                        def runner(argv, timeout):
                            if argv[1:4] == ('list', 'targets', '-v'):
                                return CommandResult(argv, 0, f'{key} {transport} Connected\nOTHER USB Connected', '')
                            calls.append(argv)
                            self.assertEqual(('-t', key, 'shell'), argv[1:4])
                            paired.wait(timeout=2)
                            if argv[-1] == failed_command:
                                if isinstance(bad, Exception):
                                    raise bad
                                return replace(bad, argv=argv)
                            text = PROCESSES if argv[-1] == 'ps -ef' else ABILITIES
                            return CommandResult(argv, 0, text, 'valid stderr')

                        result = HarmonyAdapter(HdcClient('unused', runner=runner)).apps(key)
                        self.assertCountEqual(['ps -ef', 'aa dump -l'], [argv[-1] for argv in calls])
                        if failed_name == 'processes':
                            self.assertEqual(('failed', [], code),
                                             (result['status'], result['apps'], result['failure']['code']))
                            self.assertEqual(ABILITIES, result['evidence']['abilities']['stdout'])
                        else:
                            self.assertEqual(('complete', code), (result['status'], result['warning']['code']))
                            self.assertTrue(all(app['foreground'] is None for app in result['apps']))
                            self.assertEqual(PROCESSES, result['evidence']['processes']['stdout'])
                        if isinstance(bad, CommandResult):
                            rejected = result['evidence'][failed_name]
                            for field in ('returncode', 'stdout', 'stderr', 'timed_out', 'output_limited', 'output_complete'):
                                self.assertEqual(getattr(bad, field), rejected[field])
                        else:
                            self.assertNotIn(failed_name, result['evidence'])

    def test_devices_preserve_raw_evidence_and_unusable_states(self):
        result=discover_devices(client_for(targets='A USB Ready Phone hdc\nB USB Offline Phone hdc\nCOM1 UART Ready unknown hdc'))
        self.assertEqual([True,False,True],[d['usable'] for d in result['devices']])
        self.assertFalse(result['devices'][-1]['auto_selectable'])
        self.assertIn('COM1',result['evidence']['hdc list targets -v']['stdout'])

    def test_process_failure_is_explicit_with_full_raw_response(self):
        result=discover_apps(client_for(processes='[Fail] partial raw',process_code=0))
        self.assertEqual('failed',result['status']);self.assertEqual([],result['apps'])
        self.assertEqual('[Fail] partial raw',result['evidence']['ps -ef']['stdout'])
        self.assertEqual('process stderr',result['evidence']['ps -ef']['stderr'])

    def test_ability_failure_does_not_invent_foreground(self):
        result=discover_apps(client_for(ability_code=1))
        self.assertTrue(result['warnings']);self.assertEqual('complete',result['status'])
        self.assertTrue(all(app['foreground'] is None for app in result['apps']))
        self.assertEqual(ABILITIES,result['evidence']['aa dump -l']['stdout'])

    def test_multiple_devices_require_explicit_selection(self):
        client=client_for(targets='A USB Ready Phone hdc\nB USB Ready Phone hdc')
        with self.assertRaises(HdcError):discover_apps(client)
        self.assertEqual('B',discover_apps(client,'B')['connect_key'])

    def test_web_discovery_and_missing_target(self):
        with tempfile.TemporaryDirectory() as temp:
            server=make_server(CaptureController(Path(temp)),Path(temp),port=0,client_factory=client_for)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            conn=HTTPConnection('127.0.0.1',server.server_port,timeout=3)
            try:
                for path,code in (('/api/devices',200),('/api/apps?connect_key=DEVICE',200),('/api/apps?connect_key=missing',503)):
                    conn.request('GET',path);response=conn.getresponse();payload=json.loads(response.read())
                    self.assertEqual(code,response.status)
                    if 'apps' in payload:self.assertEqual('com.example.game',payload['apps'][0]['package'])
            finally:
                conn.close();server.shutdown();server.server_close();thread.join()

    def test_history_server_never_queries_device(self):
        with tempfile.TemporaryDirectory() as temp:
            def forbidden():raise AssertionError('history mode must not query device')
            server=make_server(CaptureController(Path(temp)),Path(temp),port=0,history_only=True,client_factory=forbidden)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            conn=HTTPConnection('127.0.0.1',server.server_port,timeout=3)
            try:
                for path in ('/api/devices','/api/apps'):
                    conn.request('GET',path);response=conn.getresponse();response.read();self.assertEqual(403,response.status)
            finally:
                conn.close();server.shutdown();server.server_close();thread.join()
