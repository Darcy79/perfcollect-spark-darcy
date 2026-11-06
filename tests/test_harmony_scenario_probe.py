import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from dataclasses import dataclass
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from http.server import ThreadingHTTPServer
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from harmony_scenario_probe import ScenarioProbe, candidates, handler_for, PACKAGE, STAGES


@dataclass
class Response:
    stdout: str = ''
    ok: bool = True


def apps(name=PACKAGE, pid=42):
    return {'status':'complete','evidence':{'processes':{
        'returncode':0,'stdout':f'u0 {pid} 1 0 0 0 0 {name}',
        'output_complete':True,'output_limited':False}}}


class ScenarioProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.backend=Mock();self.backend.client.shell.return_value=Response()
        self.backend.adapter.apps.return_value=apps()
        self.now=1
        self.probe=ScenarioProbe(self.backend,Path(self.temp.name)/'new',clock=lambda:self.now)
        self.probe.serial='USB'

    def test_creation_and_state_do_not_query_device_or_reuse_directory(self):
        self.probe.state();self.backend.assert_not_called()
        self.assertEqual(self.backend.mock_calls,[])
        with self.assertRaises(FileExistsError):ScenarioProbe(self.backend,self.probe.root)

    def test_snapshot_preserves_raw_and_explicit_stage_without_sp(self):
        s=self.probe.dispatch('snapshot',{'stage':STAGES[0]})
        self.assertEqual(s['snapshots'][0]['candidates'][0]['pid'],42)
        self.assertEqual(json.loads((self.probe.root/'00-apps.json').read_text())['evidence'],apps()['evidence'])
        self.backend.client.shell.assert_not_called()
        with self.assertRaises(ValueError):self.probe.dispatch('snapshot',{'stage':'arbitrary'})

    def test_incomplete_and_non_host_names_never_become_candidates(self):
        self.assertEqual(candidates(apps(name=PACKAGE+'evil')),[])
        data=apps();data['evidence']['processes']['output_limited']=True
        self.assertEqual(candidates(data),[])

    def test_probe_rejects_stale_snapshot_and_changed_name_before_sp(self):
        self.probe.dispatch('snapshot',{'stage':STAGES[0]})
        module=NS(pid_probe_plan=Mock(),evaluate_pid_probe=Mock())
        with patch.dict(sys.modules,{'perfcollectharmony.pid_probe':module}):
            self.now=32
            with self.assertRaisesRegex(ValueError,'30秒'):self.probe.probe({'snapshot':0,'pid':42})
            self.now=2;self.backend.adapter.apps.return_value=apps(name=PACKAGE+':other')
            with self.assertRaisesRegex(ValueError,'已变化'):self.probe.probe({'snapshot':0,'pid':42})
        self.backend.client.shell.assert_not_called()
        module.pid_probe_plan.assert_not_called()

    def test_probe_is_single_explicit_attempt_and_retains_rejected_response(self):
        self.probe.dispatch('snapshot',{'stage':STAGES[1]})
        self.backend.client.process_identity.return_value={'proc_stat':Response('raw identity')}
        command='SP_daemon -N 1 -PID 42 -c -r'
        module=NS(pid_probe_plan=Mock(return_value={'command':command}),
                  evaluate_pid_probe=Mock(return_value={'status':'rejected','production_sample_count':0}))
        with patch.dict(sys.modules,{'perfcollectharmony.pid_probe':module}):
            result=self.probe.dispatch('probe',{'snapshot':0,'pid':42})
        self.assertEqual(result['evaluation']['status'],'rejected')
        self.assertEqual([c.args[1] for c in self.backend.client.shell.call_args_list],['SP_daemon --help',command])
        self.assertTrue((self.probe.root/'probe-00-response.json').exists())
        self.assertTrue((self.probe.root/'probe-00-identity-after.json').exists())
        self.assertEqual(self.probe.state()['production_samples'],0)

    def test_window_route_requires_current_service_and_advertised_option(self):
        self.backend.client.shell.side_effect=[Response('-ls list'),Response('WindowManagerService'),Response('-a |dump all window information')]
        self.probe.inspect_window_route()
        self.assertEqual(self.probe.window_command,"hidumper -s WindowManagerService -a '-a'")
        self.backend.client.shell.reset_mock(side_effect=True)
        self.backend.client.shell.return_value=Response()
        other=ScenarioProbe(self.backend,Path(self.temp.name)/'other')
        other.serial='USB'
        other.inspect_window_route()
        self.assertIsNone(other.window_command)

    def test_finished_session_is_persisted_and_blocks_future_work(self):
        self.probe.dispatch('finish',{})
        self.assertTrue(json.loads((self.probe.root/'summary.json').read_text(encoding='utf-8'))['finished'])
        with self.assertRaises(ValueError):self.probe.dispatch('snapshot',{'stage':STAGES[0]})

    def test_http_get_is_passive_and_posts_require_session_token(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),handler_for(self.probe,'test-token'))
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f'http://127.0.0.1:{server.server_port}'
            with urlopen(url) as r:self.assertIn(b'test-token',r.read())
            self.assertEqual(self.backend.mock_calls,[])
            with self.assertRaises(HTTPError) as error:urlopen(Request(url+'/api/snapshot',data=b'{}'))
            self.assertEqual(error.exception.code,403)
            self.assertEqual(self.backend.mock_calls,[])
            req=Request(url+'/api/snapshot',data=json.dumps({'stage':STAGES[0]}).encode(),headers={'X-Probe-Token':'test-token'})
            with urlopen(req) as r:self.assertEqual(json.load(r)['snapshots'][0]['stage'],STAGES[0])
        finally:
            server.shutdown();server.server_close();thread.join()
