from private_recordings import local_recording
from pathlib import Path
import json
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.provenance import session_provenance, process_identity, text_evidence
from perfcollectharmony.metrics import map_round
from perfcollectharmony.session import run_session
from perfcollectharmony.sampling import SamplingError
from perfcollectharmony.catalog import list_runs
from perfcollectharmony.report import load_view_page, export_csv
from perfcollectharmony.page_index import PageIndexCache
from test_session import FakeClient, chunk, ok_result


def result(text, code=0, timeout=False):
    return CommandResult(('hdc',), code, text, '', timeout)


def identity_results(ticks='100', pid=123):
    # Field 3 state, fields 4..21, then field 22 starttime.
    return {'boot_id': result('01234567-89ab-cdef-0123-456789abcdef\n'),
            'proc_stat': result(f'{pid} (name with ) spaces) S ' + '0 ' * 18 + ticks + ' 0 0\n')}


class EvidenceClient(FakeClient):
    def __init__(self, responses, identities=None, **kwargs):
        super().__init__(responses, **kwargs)
        self.identities = iter(identities or [identity_results()] * 10)
    def session_evidence(self, key, stop_event=None):
        return {'hdc_version': result('Ver: 3.2.0d\n'),
                'sp_help': result('Usage: SP_daemon\n -N rounds\n -PKG name\n -net traffic\n -start\n -stop\n'),
                'sp_version': result('Version: 9.8.7\n')}
    def process_identity(self, key, pid):
        return next(self.identities)


class ProvenanceTests(unittest.TestCase):
    def test_device_evidence_commands_are_read_only_and_fail_independently(self):
        seen=[]
        def runner(argv,timeout):
            seen.append((argv,timeout))
            if argv[-1]=='version':return CommandResult(tuple(argv),0,'Ver: 5.6.7','')
            if argv[-1]=='SP_daemon --help':return CommandResult(tuple(argv),0,' -f fps\n','')
            raise OSError('version query denied')
        data=session_provenance(HdcClient('fake',runner),'PHONE')
        self.assertEqual('5.6.7',data['hdc']['value'])
        self.assertEqual('unknown',data['sp_daemon']['value'])
        self.assertEqual(['version','SP_daemon --help','SP_daemon --version'],[r[0][-1] for r in seen])
        with self.assertRaises(ValueError):HdcClient('fake',runner).process_identity('PHONE','123;bad')
        self.assertEqual(3,len(seen))

    def test_stop_during_provenance_never_starts_a_batch(self):
        stop=threading.Event();client=EvidenceClient([])
        def read(*args,**kwargs):stop.set();return {}
        with tempfile.TemporaryDirectory() as temp, patch.object(client,'session_evidence',side_effect=read):
            with self.assertRaisesRegex(SamplingError,'准备设备信息'):
                run_session(client,'PHONE','com.example.app',Path(temp)/'runs',stop_event=stop)
            self.assertEqual(0,client.chunk_calls)
            self.assertFalse(list(Path(temp).iterdir()))

    def test_first_launch_failure_has_reason_and_no_fabricated_response(self):
        class Broken(FakeClient):
            def shell(self,key,command,timeout_s=15):
                if command.startswith('param get'):return super().shell(key,command,timeout_s)
                raise OSError('cannot launch hdc')
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            with self.assertRaisesRegex(SamplingError,'首批启动失败'):
                run_session(Broken([]),'PHONE','com.example.app',root/'runs')
            row=json.loads(next((root/'runs-diagnostics').glob('*/response.json')).read_text(encoding='utf-8'))
            self.assertIsNone(row['raw_result'])
            self.assertEqual([],list_runs(root/'runs'))

    def test_diagnostic_write_failure_never_proceeds_to_capture(self):
        with tempfile.TemporaryDirectory() as temp, patch('perfcollectharmony.session.save_first_response',side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError,'disk full'):
                run_session(FakeClient([ok_result(chunk(1000,2))]),'PHONE','com.example.app',Path(temp)/'runs',chunk_rounds=2)
            self.assertFalse((Path(temp)/'runs').exists())

    def test_timeout_response_keeps_both_original_streams(self):
        import subprocess
        error=subprocess.TimeoutExpired(('hdc',),5,output=b' \npartial\n ',stderr=b' err\n ')
        with patch('perfcollectharmony.hdc.subprocess.run',side_effect=error):
            r=HdcClient('hdc').version()
        self.assertTrue(r.timed_out)
        self.assertEqual(' \npartial\n ',r.stdout);self.assertEqual(' err\n ',r.stderr)
        self.assertIsInstance(r.received_host_monotonic_ns,int)

    def test_receive_time_is_shared_by_batch_and_never_replaces_source_time(self):
        raw=chunk(1000,2)
        def runner(argv,timeout):return CommandResult(tuple(argv),0,raw,'')
        real_transport=HdcClient('fake',runner)
        client=EvidenceClient([real_transport.shell('PHONE','fake')]);clock=iter([0.,3.])
        with tempfile.TemporaryDirectory() as temp:
            r=run_session(client,'PHONE','com.example.app',Path(temp)/'runs',duration_s=2,chunk_rounds=2,clock=lambda:next(clock))
            samples=[json.loads(line) for line in r.capture.read_text(encoding='utf-8').splitlines() if json.loads(line)['event']=='sample']
            self.assertEqual([1000,2000],[s['ts'] for s in samples])
            receipt=samples[0]['timing']['received_host_monotonic_ns']
            self.assertIsInstance(receipt,int)
            self.assertTrue(all(s['timing']['received_host_monotonic_ns']==receipt for s in samples))

    def test_only_current_dedicated_version_response_is_used(self):
        p = session_provenance(EvidenceClient([]), 'PHONE')
        self.assertEqual('3.2.0d', p['hdc']['value'])
        self.assertEqual('9.8.7', p['sp_daemon']['value'])
        self.assertEqual('help_clues_only', p['capabilities']['status'])
        self.assertIs(True, p['capabilities']['help_mentions']['-net'])
        self.assertIs(False, p['capabilities']['help_mentions']['-f'])
        self.assertEqual('unverified', p['capabilities']['incremental_flush'])

    def test_failed_and_ambiguous_versions_stay_unknown_with_raw_evidence(self):
        client = EvidenceClient([])
        for response in (result('Version: 1.1.0', 1), result('Version: 1.1.0', timeout=True),
                         result('Usage example version: 1.1.0'), result('Version: 1.1.0\nVersion: 2.0.0')):
            data = client.session_evidence('PHONE');data['sp_version'] = response
            with patch.object(client, 'session_evidence', return_value=data):
                p = session_provenance(client, 'PHONE')
            self.assertEqual('unknown', p['sp_daemon']['value'])
            self.assertTrue(p['sp_daemon']['reason'])
            self.assertEqual(response.stdout, p['evidence']['sp_version']['stdout']['text'])

    def test_missing_client_capability_is_an_explicit_unknown(self):
        p = session_provenance(FakeClient([]), 'PHONE')
        self.assertEqual('unknown', p['hdc']['value'])
        self.assertEqual('client_evidence_unavailable', p['sp_daemon']['reason'])
        self.assertTrue(all(v is None for v in p['capabilities']['help_mentions'].values()))

    def test_utf8_evidence_budget_never_claims_truncated_text_is_complete(self):
        raw = '中\n' * 100
        evidence = text_evidence(raw, 7)
        self.assertTrue(evidence['truncated'])
        self.assertLessEqual(evidence['retained_utf8_bytes'], 7)
        self.assertEqual(len(raw.encode('utf-8')), evidence['utf8_bytes'])

    def test_instance_stat_handles_comm_parentheses_and_rejects_wrong_pid(self):
        client = EvidenceClient([], [identity_results(), identity_results(pid=456)])
        first = process_identity(client, 'PHONE', 123)
        self.assertEqual('100', first['start_ticks'])
        self.assertEqual('observed', first['status'])
        self.assertIsNone(process_identity(client, 'PHONE', 123)['token'])

    def test_same_pid_new_starttime_rejects_entire_later_batch(self):
        client = EvidenceClient([ok_result(chunk(1000, 2)), ok_result(chunk(3000, 2))],
                                [identity_results('100'), identity_results('200')])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            r = run_session(client, 'PHONE', 'com.example.app', root / 'runs', duration_s=0, chunk_rounds=2)
            self.assertEqual(('failed', 2), (r.status, r.sample_count))
            rows = [json.loads(line) for line in r.capture.read_text(encoding='utf-8').splitlines()]
            self.assertEqual('200', [row for row in rows if row['event']=='raw_chunk'][-1]['target_identity_observation']['start_ticks'])
            self.assertIn('实例变化', r.reason)

    def test_loss_of_previously_observed_instance_stops_without_mixing(self):
        unknown = {'boot_id': result('permission denied', 1), 'proc_stat': result('', 1)}
        client = EvidenceClient([ok_result(chunk(1000, 2)), ok_result(chunk(3000, 2))], [identity_results(), unknown])
        with tempfile.TemporaryDirectory() as temp:
            r = run_session(client, 'PHONE', 'com.example.app', Path(temp)/'runs', duration_s=0, chunk_rounds=2)
            self.assertEqual(('failed', 2), (r.status, r.sample_count))

    def test_raw_response_precedes_first_parse_and_failure_is_separate(self):
        failed = result(' \npartial stdout\n ', timeout=True)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp);out = root/'runs'
            from perfcollectharmony.session import _parse_complete_chunk
            def parse(*args):
                self.assertTrue(list((root/'runs-diagnostics').glob('*/response.json')))
                return _parse_complete_chunk(*args)
            with patch('perfcollectharmony.session._parse_complete_chunk', side_effect=parse):
                with self.assertRaisesRegex(SamplingError, '超时'):
                    run_session(FakeClient([failed]), 'PHONE', 'com.example.app', out)
            record = json.loads(next((root/'runs-diagnostics').glob('*/response.json')).read_text(encoding='utf-8'))
            outcome = json.loads(next((root/'runs-diagnostics').glob('*/outcome.json')).read_text(encoding='utf-8'))
            self.assertEqual(failed.stdout, record['raw_result']['stdout']['text'])
            self.assertFalse(record['raw_result']['stdout']['truncated'])
            self.assertEqual('failed', outcome['status'])
            self.assertEqual([], list_runs(out))
            self.assertFalse(out.exists())

    def test_oversize_first_response_is_bounded_and_flagged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(SamplingError):
                run_session(FakeClient([result('\x00' * 500000, timeout=True)]), 'PHONE', 'com.example.app', root/'runs')
            path = next((root/'runs-diagnostics').glob('*/response.json'))
            row = json.loads(path.read_text(encoding='utf-8'))
            self.assertTrue(row['raw_result']['stdout']['truncated'])
            self.assertLess(path.stat().st_size, 2*1024*1024)

    def test_late_first_round_invalidity_never_creates_normal_history(self):
        raw = chunk(1000, 2).replace('timestamp=2000', 'timestamp=1000')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(SamplingError, '未递增'):
                run_session(FakeClient([ok_result(raw)]), 'PHONE', 'com.example.app', root/'runs', chunk_rounds=2)
            self.assertEqual([], list_runs(root/'runs'))
            self.assertTrue(list((root/'runs-diagnostics').glob('*/outcome.json')))

    def test_new_contract_versions_timing_and_legacy_exports(self):
        clock = iter([0.,3.]);client = EvidenceClient([ok_result(chunk(1000,2))]);progress=[]
        with tempfile.TemporaryDirectory() as temp:
            r = run_session(client, 'PHONE', 'com.example.app', Path(temp)/'runs', chunk_rounds=2,
                            duration_s=2, clock=lambda:next(clock), on_progress=lambda n,p,row:progress.append(row))
            rows = [json.loads(line) for line in r.capture.read_text(encoding='utf-8').splitlines()]
            self.assertEqual('9.8.7', rows[0]['provenance']['sp_daemon']['value'])
            sample = next(row for row in rows if row['event']=='sample')
            self.assertTrue(all(item['source_version']=='9.8.7' for item in sample['metrics'].values()))
            self.assertEqual('unknown', sample['metrics']['fps']['scope'])
            self.assertEqual('unknown', sample['metrics']['cpu_process_pct']['normalization'])
            self.assertIsNone(sample['timing']['received_host_monotonic_ns']) # fake transport lacks receipt observation
            self.assertIsNone(sample['timing']['published_host_monotonic_ns'])
            self.assertIsInstance(progress[-1]['timing']['published_host_monotonic_ns'],int)
            self.assertEqual(load_view_page(r.capture),PageIndexCache().load(r.capture))
            self.assertEqual('9.8.7',load_view_page(r.capture)['meta']['provenance']['sp_daemon']['value'])
            export_csv(r.capture)
            legacy=local_recording('real_capture_excerpt.jsonl');before=legacy.read_bytes()
            self.assertEqual(12,load_view_page(legacy)['page']['total'])
            export_csv(legacy,Path(temp)/'legacy.csv')
            self.assertEqual(before,legacy.read_bytes())

    def test_transport_preserves_original_whitespace_and_times_return(self):
        import subprocess
        completed=subprocess.CompletedProcess(('hdc',),0,' \nraw\n ',' err\n')
        with patch('perfcollectharmony.hdc.subprocess.run',return_value=completed):
            r=HdcClient('hdc').version()
        self.assertEqual(completed.stdout,r.stdout);self.assertEqual(completed.stderr,r.stderr)
        self.assertLessEqual(r.started_host_monotonic_ns,r.received_host_monotonic_ns)

    def test_unconfirmed_semantics_do_not_convert_values_or_fill_missing(self):
        row=map_round({'fps':'60','networkUp':'42','ProcCpuUsage':'250','soc_thermal':'60.000000'},round_index=0,package='com.example.app')
        self.assertEqual(250,row['metrics']['cpu_process_pct']['value'])
        self.assertEqual('device',row['metrics']['net_up_delta']['scope'])
        self.assertEqual('native_rate',row['metrics']['net_up_delta']['statistic'])
        self.assertEqual('huawei_smartperf_guidelines',row['metrics']['net_up_delta']['semantic_source'])
        self.assertEqual('unknown',row['metrics']['net_up_delta']['source_version'])
        self.assertEqual('unverified',row['metrics']['therm_soc_c']['reliability'])
        self.assertEqual('60.000000',row['metrics']['therm_soc_c']['raw'])
        self.assertIsNone(row['metrics']['mem_pss_kb']['value'])
