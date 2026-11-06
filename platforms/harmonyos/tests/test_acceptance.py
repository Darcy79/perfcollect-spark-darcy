from pathlib import Path
import copy
import contextlib
import io
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
import time
import threading
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.acceptance import test_plan,evaluate_capture,evaluate_matrix


def capture(path,times=(1000,2000,3000)):
    records=[{'event':'meta','schema_version':1,'capture_mode':'session','package':'com.example.app',
              'device':{'model':'MODEL','os':'OS'}}]
    records.extend({'event':'sample','round':i,'ts':ts,'metrics':{}} for i,ts in enumerate(times))
    records.append({'event':'end','status':'complete','reason':'user_stop','sample_count':len(times)})
    path.write_text('\n'.join(json.dumps(row) for row in records),encoding='utf-8')
    return path


def observations(path,count=3):
    return {'capture_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
        'clock_mapping_verified':True,'measurement_source':'external frame-present trace',
        'presentation_samples':[{'round':i,'latency_ms':100,'fresh':True} for i in range(count)],
        'normal_stop_seconds':9.9,'exception_stop_seconds':25,'stop_observation_uncertainty_seconds':.2}


class AcceptanceTests(unittest.TestCase):
    def test_prepared_run_with_fake_device_exercises_web_stop_and_closes_worker(self):
        from perfcollectharmony.hdc import CommandResult
        from test_session import chunk
        from test_provenance import EvidenceClient,identity_results
        spec=importlib.util.spec_from_file_location('harmony_acceptance_run_test',ROOT/'tools/acceptance_harmony.py')
        cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
        class Device(EvidenceClient):
            next_ts=1000
            def select_target(self,key):return SimpleNamespace(connect_key=key)
            def process_identity(self,key,pid):return identity_results()
            def shell(self,key,command,timeout_s=15):
                if command.startswith('param get'):return CommandResult(('fake',),0,'DEVICE','')
                threading.Event().wait(.03)
                text=chunk(self.next_ts,10);self.next_ts+=10000
                return CommandResult(('fake',),0,text,'',received_host_monotonic_ns=time.monotonic_ns())
        device=Device([]);sleep=time.sleep
        with tempfile.TemporaryDirectory() as temp, patch.object(cli,'find_hdc',return_value='fake') as find, patch.object(cli,'HdcClient',return_value=device), patch.object(cli.time,'sleep',side_effect=lambda value:sleep(min(value,.01))):
            root=Path(temp)/'run'
            rc=cli.main(['run','--device-ready','--package','com.example.app','--connect-key','PHONE',
                         '--scenario','simulated','--hdc','explicit-hdc','--duration','1','--output',str(root)])
            self.assertEqual(0,rc);find.assert_called_with('explicit-hdc')
            r=json.loads((root/'run-result.json').read_text(encoding='utf-8'))
            self.assertEqual(('complete','user_stop'),(r['status']['phase'],r['status']['reason']))
            observations=[json.loads(line) for line in (root/'publication-observations.jsonl').read_text(encoding='utf-8').splitlines()]
            self.assertTrue(observations)
            self.assertTrue(all(r['host_published_monotonic_ns']>=r['host_received_monotonic_ns'] for r in observations))
            self.assertTrue(all(r['not_a_browser_render_observation'] for r in observations))
            self.assertEqual('unverified',r['browser_presentation'])
        self.assertFalse(any(t.name=='harmony-capture' and t.is_alive() for t in threading.enumerate()))

    def test_plan_has_six_unexecuted_runs_and_manual_evidence_gaps(self):
        plan=test_plan();self.assertEqual(6,len(plan['matrix']))
        self.assertTrue(all(row['status']=='not_run' for row in plan['matrix']))
        self.assertEqual(10,plan['targets']['normal_stop_seconds'])
        self.assertFalse(plan['observations_template']['clock_mapping_verified'])

    def test_no_clock_mapping_never_turns_host_receipt_into_presentation(self):
        with tempfile.TemporaryDirectory() as temp:
            p=capture(Path(temp)/'capture.jsonl');o=observations(p);o['clock_mapping_verified']=False
            r=evaluate_capture(p,o)
            self.assertEqual('unknown',r['gates']['presentation_p95'])
            self.assertEqual('unknown',r['gates']['fresh_sample_fraction'])
            self.assertEqual('not_established',r['admission'])

    def test_stop_uncertainty_is_included_and_partial_observations_are_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            p=capture(Path(temp)/'capture.jsonl');o=observations(p);o['presentation_samples'].pop()
            r=evaluate_capture(p,o)
            self.assertEqual('failed',r['gates']['normal_stop'])
            self.assertEqual('passed',r['gates']['exception_stop'])
            self.assertEqual('unknown',r['gates']['presentation_p95'])

    def test_duplicate_rounds_wrong_capture_and_nonfinite_latency_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            p=capture(Path(temp)/'capture.jsonl')
            for kind in ('wrong_hash','duplicate','nan'):
                o=observations(p)
                if kind=='wrong_hash':o['capture_sha256']='other'
                elif kind=='duplicate':o['presentation_samples'][1]['round']=0
                else:o['presentation_samples'][0]['latency_ms']=float('nan')
                with self.assertRaises(ValueError):evaluate_capture(p,o)

    def test_same_slot_duplicates_and_batch_gaps_reduce_fresh_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            p=capture(Path(temp)/'capture.jsonl',(1000,1124,4565));r=evaluate_capture(p,observations(p))
            self.assertEqual(.5,r['measured']['fresh_sample_fraction'])
            self.assertEqual('failed',r['gates']['fresh_sample_fraction'])
            self.assertEqual('passed',r['gates']['presentation_p95'])
            self.assertEqual('unknown',r['gates']['accuracy'])

    def test_matrix_never_counts_copied_files_as_independent_repeats(self):
        with tempfile.TemporaryDirectory() as temp:
            p=capture(Path(temp)/'capture.jsonl',(1000,1801000));r=evaluate_capture(p)
            matrix=evaluate_matrix([r]*6)
            self.assertEqual(1,matrix['unique_qualifying_repeats'][0]['count'])
            self.assertEqual('not_established',matrix['status'])
            rows=[]
            for model in ('A','B'):
                for repeat in range(3):
                    row=copy.deepcopy(r);row['combination']=[model,'OS'];row['capture_sha256']=f'{model}-{repeat}';rows.append(row)
            self.assertEqual('passed',evaluate_matrix(rows)['status'])
            self.assertEqual('not_established',evaluate_matrix(rows)['admission'])

    def test_cli_plan_review_no_overwrite_and_run_requires_current_preparation(self):
        spec=importlib.util.spec_from_file_location('harmony_acceptance_test',ROOT/'tools/acceptance_harmony.py')
        cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            root=Path(temp);p=capture(root/'capture.jsonl')
            self.assertEqual(0,cli.main(['plan','--out',str(root/'plan.json')]))
            self.assertEqual(0,cli.main(['review','--capture',str(p),'--out',str(root/'review.json')]))
            self.assertEqual(2,cli.main(['plan','--out',str(root/'plan.json')]))
            with patch.object(cli,'run_prepared') as run, self.assertRaises(SystemExit):
                cli.main(['run','--package','com.example.app','--connect-key','PHONE','--scenario','lobby','--output',str(root/'run')])
            run.assert_not_called();self.assertFalse((root/'run').exists())
