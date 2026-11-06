import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from urllib.request import urlopen
from urllib.parse import quote
import io
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from ios_app_frames import IOSAppFramesBackend,PROFILE,AUDIT_PROFILE,final_error
from ios_fps_evidence import seal_archive
from platform_capture import BatchReceiver,read_events,IOS_STREAM_PROFILE,event_capacity
from platform_evidence import archive_files,requires_archive,evidence_status
from platform_export import render_platform_html
from platform_live import LiveBatchProjection


class IOSAppFramesTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.report=self.root/'report.jsonl';self.stop=threading.Event()
        now=time.monotonic_ns()
        self.selection={'pid':42,'app_id':'com.app','snapshot_id':'saved','name':'App','path':'/App',
            'prepared_monotonic_ns':now,'expires_monotonic_ns':now+30_000_000_000,
            'discovery_instance':{'uniqueID':123},'preparation_finished':True}
        self.backend=IOSAppFramesBackend(SimpleNamespace(transport=SimpleNamespace(execution='synthetic')),object,worker=self.worker)
        self.backend.configure_capture_output(self.report);self.backend.set_process_evidence_root(self.root/'prepare')
        self.receiver=BatchReceiver(self.report,'session','ios',capacity_profile=PROFILE,execution='synthetic')
        self.live=LiveBatchProjection();self.count=3;self.worker_failure=False;self.cancel=False;self.observed=[]
        self.audit_status='consistent_observed'
        self.handoff_override={}

    def tearDown(self):
        self.receiver.close();self.tmp.cleanup()

    def worker(self,root,mode,serial,app,folder,stop,**kwargs):
        if mode=='prepare':
            return {'result':{'ok':True,'snapshot_id':'saved','candidates':[{'pid':42,'recommended':True,
                'candidate_basis':'bundle_pid_snapshot','selection':self.selection}],
                'presentation':{},'recommended_pid':42}}
        self.assertEqual(kwargs['selection'],self.selection)
        folder.mkdir();source=folder/'source';source.mkdir()
        audit=kwargs.get('receive_audit') is True
        delivered=1 if self.cancel else self.count
        summary={'status':self.audit_status,'layer_counts':{k:delivered for k in ('tap_get','source_received','archive_committed')}}
        if audit:
            directory=folder/'receive-audit';directory.mkdir()
            (directory/'receive-events.jsonl').write_text('{}\n',encoding='utf8')
            (directory/'receive-summary.json').write_text(json.dumps(summary),encoding='utf8')
        raw=b'original synthetic DATA';(source/'payloads.bin').write_bytes(raw)
        ref={'file':'payloads.bin','offset':0,'length':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
        with (source/'frame-windows.jsonl').open('wb') as ledger:
            for i in range(self.count):
                # Objects can arrive out of global time order, but each object stays ordered.
                group=[42,'/App','scope','objectB' if i==1 else 'objectA','format']
                end=100 if i==1 else 200+i
                point={'pid':42,'value':30 if i==1 else 60,'status':'available',
                    'window':{'emitter_group':group,'native_end':end,'native_duration':1,
                        'conditional_duration_seconds':{'approximation':1},'begin_ref':ref,'end_ref':ref}}
                data=(json.dumps(point)+'\n').encode();offset=ledger.tell();ledger.write(data);ledger.flush()
                point['projection_ref']={'file':'frame-windows.jsonl','offset':offset,'length':len(data),'sha256':hashlib.sha256(data).hexdigest()}
                self.assertTrue(kwargs['on_point'](point))
                # Caller only ACKs after fsync and live projection, while worker still runs.
                self.assertEqual(len([r for r in read_events(self.backend._capture_path) if r.get('event')=='sample_batch']),i+1)
                self.observed.append(self.live.total)
                if self.cancel:stop.set();break
        if self.worker_failure:raise RuntimeError('reader failed after confirmed points')
        return {'status':'returned','cleanup':[{'status':'closed'}],
            **({'receive_audit':summary} if audit else {}),
            'result':{'activity':{'status':'stopped' if stop.is_set() or audit else 'completed','derivation_status':'completed',
                'durability':{'ACKed_selected_windows':1 if stop.is_set() else self.count,'confirmed_source_messages':delivered,'last_fully_decoded_seq':delivered},
                'read_handoff':{'delivered_results':delivered,'maximum_read_tasks':1,'closed':True,
                    'unsettled':False,'retained_result':None,'delivery_failure':None,**self.handoff_override},
                'source_termination':{'integrity':{'status':'local_cancel_reply_and_queues_drained'}}}}}

    def emit(self,event):
        ack=self.receiver.emit(event)
        if event['event']=='sample_batch':self.live.accept(event['payload']['samples'],time.time())
        return ack

    def run_capture(self):
        self.backend.collect('session','USB','com.app',self.emit,self.stop)
        self.receiver.close()
        return list(read_events(self.report))

    def test_shared_live_history_export_and_portable_raw_refs(self):
        rows=self.run_capture()
        self.assertEqual(self.observed,[1,2,3]);self.assertTrue(self.receiver.ended)
        self.assertEqual(len(self.live.latest),2)
        self.assertEqual(sorted(m['value'] for m in self.live.latest.values()),[30,60])
        self.assertTrue(requires_archive(rows));self.assertTrue(evidence_status(self.report,rows)['complete'])
        self.assertEqual(len(archive_files(self.report,rows)),2)
        html=render_platform_html(rows)
        self.assertIn('ios_app_frames',html);self.assertIn('fps.object_',html)
        self.assertNotIn('jank_count',json.dumps(rows))
        self.assertEqual(rows[-1]['payload']['status'],'complete')

    def test_stop_retains_confirmed_point_and_archive(self):
        self.cancel=True;rows=self.run_capture()
        self.assertEqual(rows[-1]['payload']['status'],'cancelled')
        self.assertEqual(rows[-1]['payload']['sample_count'],1)
        self.assertTrue(evidence_status(self.report,rows)['complete'])

    def test_failure_retains_confirmed_points_and_failure_status(self):
        self.worker_failure=True;rows=self.run_capture()
        self.assertEqual(rows[-1]['payload']['status'],'failed')
        self.assertEqual(rows[-1]['payload']['sample_count'],3)
        status=evidence_status(self.report,rows)
        self.assertFalse(status['complete']);self.assertTrue(status['files_verified'])

    def test_specific_source_failure_precedes_generic_owner_error(self):
        worker=self.worker
        def failed(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            if args[1]=='prepare':return receipt
            receipt['public_owner_error']='iOS底层读连接异常'
            receipt['result']['activity'].update(status='failed',error={
                'code':'source_backpressure_timeout','stage':'dtx_read_pump',
                'message':'Tap channel stayed full at bounded read gate'})
            return receipt
        self.backend._fps_worker=failed
        rows=self.run_capture();terminal=rows[-1]['payload']
        self.assertEqual(terminal['status'],'failed')
        self.assertIn('source_backpressure_timeout',terminal['reason'])
        self.assertIn('dtx_read_pump',terminal['reason'])
        self.assertEqual(terminal['sample_count'],3)
        self.assertEqual(terminal['source_summary']['public_owner_error'],'iOS底层读连接异常')

    def test_raw_archive_backlog_cannot_be_reported_as_completed(self):
        worker=self.worker
        def behind(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            if args[1]!='prepare':receipt['result']['activity']['durability']['last_fully_decoded_seq']-=1
            return receipt
        self.backend._fps_worker=behind
        terminal=self.run_capture()[-1]['payload']
        self.assertEqual(terminal['status'],'failed')
        self.assertIn('尚未完成派生',terminal['reason'])
        self.assertEqual(terminal['sample_count'],3)

    def test_tampered_native_file_and_path_escape_rejected(self):
        rows=self.run_capture()
        raw=self.root/'ios-fps-native/source/payloads.bin';raw.write_bytes(b'changed')
        self.assertFalse(evidence_status(self.report,rows)['complete'])
        bad=copy.deepcopy(rows);bad[-1]['payload']['ios_fps_archive']['files'][0]['file']='ios-fps-native/../../secret'
        with self.assertRaises(ValueError):archive_files(self.report,bad)

    def test_point_metric_cannot_disagree_with_native_record(self):
        rows=self.run_capture();sample=rows[2]['payload']['samples'][0]
        next(iter(sample['metrics'].values()))['value']=120
        with self.assertRaisesRegex(ValueError,'metric differs'):archive_files(self.report,rows)

    def test_candidate_expiry_and_mutated_pid_are_rejected(self):
        self.backend.process_candidates('USB','com.app',self.stop)
        other=copy.deepcopy(self.selection);other['pid']=43
        with self.assertRaisesRegex(ValueError,'身份'):self.backend._selection('USB','com.app',other)
        self.selection['expires_monotonic_ns']=0
        with self.assertRaisesRegex(ValueError,'过期'):self.backend._selection('USB','com.app',self.selection)

    def test_old_profiles_survive_switch_and_other_platform_budget_is_unchanged(self):
        profiles=[r['id'] for r in self.backend.capture_profiles]
        self.assertIn(IOS_STREAM_PROFILE,profiles)
        self.backend.set_capture_profile(IOS_STREAM_PROFILE)
        self.assertFalse(self.backend._app_frames)
        self.backend.set_capture_profile(PROFILE)
        self.assertEqual([r['id'] for r in self.backend.capture_profiles],profiles)
        self.assertEqual(event_capacity('ios',PROFILE),1024**2)
        with self.assertRaises(ValueError):event_capacity('android',PROFILE)

    def test_outer_cleanup_failure_is_not_success(self):
        self.assertIsNotNone(final_error({'status':'returned','unsettled':['reader']}))
        self.assertIsNotNone(final_error({'status':'returned','cleanup':[{'status':'failed'}]}))
        self.assertIsNotNone(final_error({'status':'returned'},'reader exiting with error'))

    def audit_capture(self):
        self.receiver.close();self.report=self.root/'audit-report.jsonl'
        self.receiver=BatchReceiver(self.report,'session','ios',capacity_profile=AUDIT_PROFILE,execution='synthetic')
        self.backend.configure_capture_output(self.report);self.backend.set_capture_profile(AUDIT_PROFILE)
        return self.run_capture()

    def test_audit_timer_is_diagnostic_end_not_user_cancel_or_180s_pass(self):
        rows=self.audit_capture()
        self.assertEqual(rows[1]['payload']['public_capture_window']['duration_s'],25)
        self.assertTrue(rows[1]['payload']['receive_audit_enabled'])
        self.assertEqual(rows[-1]['payload']['status'],'complete')
        self.assertEqual(rows[-1]['payload']['reason'],'receive_diagnostic_window_end')
        self.assertEqual(rows[-1]['payload']['receive_audit_status'],'consistent_observed')
        self.assertEqual(len(archive_files(self.report,rows)),4)

    def test_audit_inconclusive_is_preserved_as_failure(self):
        self.audit_status='inconclusive';rows=self.audit_capture()
        self.assertEqual(rows[-1]['payload']['status'],'failed')
        self.assertEqual(rows[-1]['payload']['receive_audit_status'],'inconclusive')
        self.assertFalse(evidence_status(self.report,rows)['complete'])

    def test_audit_final_summary_must_match_terminal(self):
        rows=self.audit_capture();rows[-1]['payload']['receive_audit_status']='failed'
        with self.assertRaisesRegex(ValueError,'audit terminal'):archive_files(self.report,rows)

    def test_unconfirmed_read_result_cannot_be_reported_as_success(self):
        self.handoff_override={'retained_result':{'state':'completed_not_delivered','length':101304}}
        rows=self.audit_capture()
        self.assertEqual(rows[-1]['payload']['status'],'failed')
        self.assertIn('read_handoff',rows[-1]['payload']['reason'])

    def test_delivered_read_count_must_match_confirmed_source_messages(self):
        self.handoff_override={'delivered_results':self.count+1}
        rows=self.audit_capture()
        self.assertEqual(rows[-1]['payload']['status'],'failed')
        self.assertIn('read_handoff',rows[-1]['payload']['reason'])

    def test_owned_worker_finalizes_audit_after_all_resource_closes(self):
        import asyncio
        from unittest.mock import Mock,MagicMock,patch
        from ios_fps_worker import execute
        order=[]
        async def ready():return None
        async def close_dvt():order.append('close_dvt')
        async def close_usb():order.append('close_usb')
        async def developer_mode():return True
        client=SimpleNamespace(udid='USB',paired=True,service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB')),
            all_values={},close=close_usb,get_developer_mode_status=developer_mode)
        dvt=SimpleNamespace(connect=ready,close=close_dvt)
        async def connect(**kwargs):return client
        async def guard(coro):return await coro
        async def bounded(coro,*args,**kwargs):return await coro
        sdk=SimpleNamespace(connect=connect,dvt=lambda provider:dvt,
            budget=SimpleNamespace(enable_stream=lambda:None,guard=guard,snapshot=lambda:{}))
        async def capture(*args,**kwargs):
            self.assertEqual(kwargs['diagnostic_duration_s'],25)
            self.assertIsInstance(kwargs['stop_event'],asyncio.Event)
            self.assertTrue(kwargs['preparation_owner_closed'])
            order.append('capture');return {'activity':{'status':'stopped'}}
        class Audit:
            def __init__(self,path):self.path=path
            def attach(self,owned):order.append('attach');self.owned=owned
            def close(self,*,owner_closed):
                self_test.assertEqual(order,['attach','capture','close_dvt','close_usb'])
                self_test.assertTrue(owner_closed);order.append('audit_close')
                return {'status':'consistent_observed'}
        self_test=self
        probe=SimpleNamespace(verify_sdk_contract=lambda:None,Limits=lambda:None)
        modules={'perfcollectios':SimpleNamespace(activity_frame_probe=probe),
            'perfcollectios.native_activity_decoder':SimpleNamespace(NativeDerivation=lambda *args:SimpleNamespace(close=lambda:None)),
            'perfcollectios.activity_long_capture':SimpleNamespace(StreamDecoder=MagicMock(return_value=MagicMock())),
            'perfcollectios.ios_target_preparation':SimpleNamespace(prepare_targets_owned=Mock(),capture_selected_frames_owned=capture),
            'perfcollectios.dvt_api':SimpleNamespace(PmdDvtSDK=lambda:sdk),
            'perfcollectios.frame_trace_source':SimpleNamespace(bounded=bounded),
            'perfcollectios.rsd_route':SimpleNamespace(version_route=lambda *a:{'route':'legacy'},validate_rsd=Mock()),
            'perfcollectios.receive_audit':SimpleNamespace(ReceiveAudit=Audit)}
        request={'mode':'capture','serial':'USB','app_id':'com.app','selection':self.selection,
            'output':str(self.root/'source'),'receive_audit':True}
        with patch.dict(sys.modules,modules):receipt=asyncio.run(execute(request,Mock(),self.stop))
        self.assertEqual(receipt['status'],'returned')
        self.assertEqual(receipt['receive_audit']['status'],'consistent_observed')
        self.assertEqual(order[-1],'audit_close')

    def test_public_workspace_candidate_start_http_history_zip(self):
        from unittest.mock import Mock
        from platform_workspace import run_platform_capture
        from ios_workspace import IOS_CAPTURE_POLICY
        from web import WebServer
        from workspace import Preparation
        self.receiver.close()
        web=WebServer(port=0,output_dir=str(self.root/'public'))
        web.preparation=Preparation(web,ios_factory=lambda:self.backend)
        self.backend.prepare=Mock(return_value='USB')
        take=web.take_start_request
        def choose():
            self.assertTrue(web.switch_cb('com.app','platform_process')[0])
            candidates=web.probe_candidates()
            self.assertNotIn('selection',candidates['candidates'][0])
            token=candidates['candidates'][0]['selection_id']
            self.assertTrue(web.request_start(selection_id=token,capture_profile=PROFILE)[0])
            return take()
        web.take_start_request=choose
        port=web.start()
        try:
            result=run_platform_capture(web,'USB',self.backend,platform='ios',policy=IOS_CAPTURE_POLICY)
            self.assertEqual(result.samples,3)
            name=web.status['report_name'];query=quote(name,safe='')
            with urlopen(f'http://127.0.0.1:{port}/api/report?name={query}') as response:
                rows=json.load(response)
            self.assertTrue(rows[0]['evidence_status']['complete'])
            self.assertEqual(rows[-1]['payload']['sample_count'],3)
            with urlopen(f'http://127.0.0.1:{port}/api/platform-html?name={query}') as response:
                self.assertIn(b'fps.object_',response.read())
            with urlopen(f'http://127.0.0.1:{port}/api/zip?name={query}') as response:
                data=response.read()
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                native=next(n for n in archive.namelist() if n.endswith('/source/payloads.bin'))
                self.assertEqual(archive.read(native),b'original synthetic DATA')
            self.assertEqual(web.status['platform_capture_route'],'ios_app_frames')
            self.assertTrue(web.status['platform_terminal_durable'])
            self.assertTrue(web.status['platform_output_closed'])
        finally:web.stop();web.preparation.closed.set()


if __name__=='__main__':unittest.main()
