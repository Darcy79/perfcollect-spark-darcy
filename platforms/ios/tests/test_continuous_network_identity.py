"""Cross-PID recorded first-reply identity scenario through the pinned SDK."""
from private_replay_refs import load_recording
import asyncio
import json
import shutil
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.continuous_codec import decode
from perfcollectios.continuous_verify import verify_archive
from perfcollectios.continuous_projection import Projector
from test_activity_stop_tail import guarded_sdk
from test_continuous_sdk import MultiDvt,ATTRS
from test_continuous_storage import request
from long_activity_fixture import configuration

ROOT=Path(__file__).resolve().parents[1]
HERE=ROOT/'docs-local/ios-network-pid-warmup-20261106'
FIXTURE=load_recording(ROOT/'docs-local/private-recordings/network-pid.json')
PID=FIXTURE['selected_pid'];OLD=FIXTURE['returned_pid']


class NetworkIdentityTests(unittest.TestCase):
    def scenario(self,mode,*,save_evidence=False):
        async def run():
            from pymobiledevice3.dtx.ns_types import NSDate
            stale=decode(FIXTURE['packet']['decoded_payload'])
            stale[OLD]['time']=NSDate(stale[OLD]['time']['raw_timestamp'])
            calls=0;third_started=threading.Event()
            original_network=Projector.network
            def project_network(projector,packet,entry):
                if mode in ('degrade_inflight','degrade_inflight_malformed') and projector.network_replies==1:
                    if not third_started.wait(1):raise AssertionError('Third RPC did not start at controlled mismatch boundary')
                return original_network(projector,packet,entry)
            class Dvt(MultiDvt):
                def __init__(self):
                    super().__init__(count=6,interval=.15)
                    # Explicitly synthetic Activity emitter for the new PID;
                    # the cross-PID Network packet is the actual captured one.
                    for row in [*self.data.rows,self.data.metadata]:
                        proc=row['values'][row['columns'].index('process')]
                        proc[0]=PID.to_bytes(len(proc[0]),'little')
                async def memory_on(self,code):
                    self.wire(code,{'k':0})
                    for i in range(self.count):
                        await asyncio.sleep(self.interval)
                        if code not in self.dtx._channels:return
                        instance=998 if mode=='target_reuse' and i>=2 else 999
                        self.wire(code,{'Processes':{PID:[PID,instance,20+i,1000+i,2000+i,3000+i,4000+i]},
                            'StartMachAbsTime':1000+i*100,'EndMachAbsTime':1100+i*100})
                async def dispatch(self,channel_code,method,args,expects_reply=True):
                    nonlocal calls
                    if method!='sampleAttributes:forPIDs:':return await super().dispatch(channel_code,method,args,expects_reply)
                    calls+=1
                    self.counter+=1;identifier=self.counter
                    self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                    good={PID:{'pid':PID,'net.rx.bytes':700000+calls,'net.tx.bytes':800000+calls}}
                    if mode=='shared_disconnect' and calls==2:self.dtx._reader.feed_eof();return identifier
                    if mode in ('persistent_stale','required_stale'):packet=stale
                    elif mode in ('stale_then_good','target_reuse') and calls==1:packet=stale
                    elif mode=='later_wrong' and calls>=2:packet=stale
                    elif mode in ('degrade_inflight','degrade_inflight_malformed') and calls==2:packet=stale
                    elif mode=='empty':packet={}
                    elif mode=='empty_then_good' and calls==1:packet={}
                    elif mode=='malformed' or (mode=='degrade_inflight_malformed' and calls==3):packet={PID:{'pid':OLD,'net.rx.bytes':100}}
                    else:packet=good
                    if mode=='selected_multi':packet={**packet,**stale}
                    if mode in ('degrade_inflight','degrade_inflight_malformed') and calls==3:
                        third_started.set()
                        async def delayed():await asyncio.sleep(.2);self.rpc_reply(identifier,packet)
                        self.jobs.append(asyncio.create_task(delayed()))
                    else:self.rpc_reply(identifier,packet)
                    return identifier
            with guarded_sdk() as (_,budget), tempfile.TemporaryDirectory() as directory, patch.object(
                    NSDate,'encode_archive',staticmethod(lambda obj,a:a.encode('NS.time',obj.timestamp)),create=True), patch.object(
                    Projector,'network',project_network):
                dvt=Dvt();stop=asyncio.Event();points=[]
                params=request();params['continuous']['duration_s']=3
                params['continuous']['storage']['segment_max_messages']=64
                for name in ('network','sysmon','graphics'):params['continuous']['sources'][name]['interval_ms']=100
                if mode=='required_stale':params['continuous']['sources']['network']['required']=True
                config={**configuration(Path(directory)/'capture'),**params,'pid':PID}
                async def validate():return {'pid':PID,'instance_key':'synthetic-instance'}
                async def timer():await asyncio.sleep(1.6);stop.set()
                task=asyncio.create_task(timer())
                try:
                    result=await run_continuous_metrics_owned(dvt,types.SimpleNamespace(budget=budget),config,
                        emit=lambda point:points.append(point) or True,validate_target=validate,stop_event=stop)
                    raw=[];diagnostics=[]
                    for path in sorted((Path(config['output'])/'segments/network').glob('*/native-packets.jsonl')):
                        with path.open('rb') as stream:raw.extend(json.loads(line) for line in stream)
                    for path in sorted((Path(config['output'])/'segments/network').glob('*/network-observations.jsonl')):
                        with path.open('rb') as stream:diagnostics.extend(json.loads(line) for line in stream)
                    verified=verify_archive(config['output'],expect_complete=result['status'] in ('completed','stopped','degraded'))
                    report={'mode':mode,'device_operations':False,'result':result,'raw_network':raw,
                        'network_derived':diagnostics,'points':points,'sample_RPC_calls':calls,'physical':verified}
                    HERE.mkdir(exist_ok=True)
                    (HERE/(mode+'.json')).write_text(json.dumps(report,indent=2),encoding='utf-8')
                    if save_evidence:
                        destination=HERE/'evidence'/mode
                        destination.parent.mkdir(exist_ok=True)
                        shutil.copytree(config['output'],destination)
                    return report
                finally:
                    task.cancel();await asyncio.gather(task,return_exceptions=True);await dvt.close()
        return asyncio.run(run())

    def healthy(self,report,status):
        result=report['result'];self.assertEqual(result['status'],status,result['error'])
        self.assertIsNone(result['error']);self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(report['points']))
        for state in result['sources'].values():
            self.assertEqual(state['source_messages_received'],state['source_messages_archived'])
            self.assertEqual(state['source_messages_archived'],state['source_messages_fully_derived'])
        self.assertTrue({'sysmon','graphics','app_frames'}<={p['source'] for p in report['points']})

    def test_real_first_old_PID_quarantined_then_new_PID_samples(self):
        report=self.scenario('stale_then_good');self.healthy(report,'stopped')
        self.assertEqual(report['raw_network'][0]['decoded_payload'],FIXTURE['packet']['decoded_payload'])
        first=report['network_derived'][0]
        self.assertEqual(first['reason'],'first_reply_PID_mismatch_quarantined')
        self.assertEqual((first['selected_pid'],first['returned_pid']),(PID,OLD))
        network=[p for p in report['points'] if p['source']=='network']
        self.assertTrue(network)
        for point in network:
            self.assertEqual(point['sample']['target']['process_id'],PID)
            self.assertGreaterEqual(point['sample']['metrics']['network.process_rx_bytes']['value'],700000)

    def test_repeated_old_PID_degrades_only_network_and_closes_with_proof(self):
        report=self.scenario('persistent_stale');self.healthy(report,'degraded')
        self.assertFalse(any(p['source']=='network' for p in report['points']))
        state=report['result']['sources']['network']
        self.assertEqual(state['availability'],'unavailable');self.assertEqual(state['status'],'stopped')
        self.assertEqual(state['tail_integrity']['status'],'confirmed_drained')
        self.assertLessEqual(report['sample_RPC_calls'],3)
        cutoff=report['raw_network'][-1]['observed_host_perf_ns']
        self.assertTrue(any(p['source']=='sysmon' and p['sample']['source_timestamp']['value']>cutoff for p in report['points']))

    def test_wrong_PID_after_valid_first_reply_is_not_additional_warmup(self):
        report=self.scenario('later_wrong');self.healthy(report,'degraded')
        self.assertEqual(report['result']['sources']['network']['reason'],'selected_PID_mismatch_after_first_reply')
        self.assertTrue(all(p['sample']['target']['process_id']==PID for p in report['points'] if p['source']=='network'))

    def test_source_degradation_drains_RPC_already_in_flight_and_preserves_ACKs(self):
        report=self.scenario('degrade_inflight');self.healthy(report,'degraded')
        self.assertEqual(report['sample_RPC_calls'],3)
        state=report['result']['sources']['network']
        self.assertEqual(state['source_messages_archived'],3)
        self.assertEqual(state['termination']['network_read']['RPC_cancelled'],0)
        self.assertEqual(report['network_derived'][-1]['reason'],'reply_drained_after_source_unavailable')

    def test_malformed_reply_during_local_drain_still_fails_whole_capture(self):
        report=self.scenario('degrade_inflight_malformed')
        self.assertEqual(report['result']['status'],'failed')
        self.assertIn('malformed',report['result']['error']['reason'])

    def test_existing_selected_record_rule_does_not_bind_other_PID_in_multi_map(self):
        report=self.scenario('selected_multi');self.healthy(report,'stopped')
        network=[p for p in report['points'] if p['source']=='network']
        self.assertTrue(network)
        self.assertTrue(all(p['sample']['target']['process_id']==PID for p in network))

    def test_normal_same_PID_keeps_first_window_unavailable_then_counters(self):
        report=self.scenario('same_pid');self.healthy(report,'stopped')
        network=[p for p in report['points'] if p['source']=='network']
        self.assertIsNone(network[0]['sample']['metrics']['network.process_rx_bytes']['value'])
        self.assertTrue(any(p['sample']['metrics']['network.process_rx_bytes']['value'] is not None for p in network[1:]))

    def test_empty_first_reply_consumes_single_warmup(self):
        report=self.scenario('empty_then_good');self.healthy(report,'stopped')
        network=[p for p in report['points'] if p['source']=='network']
        self.assertTrue(network);self.assertIsNotNone(network[0]['sample']['metrics']['network.process_rx_bytes']['value'])

    def test_continuous_empty_replies_are_bounded_and_degrade_only_network(self):
        report=self.scenario('empty');self.healthy(report,'degraded')
        self.assertLessEqual(report['sample_RPC_calls'],4)
        self.assertEqual(report['result']['sources']['network']['source_unavailable']['consecutive_empty_replies'],3)
        self.assertFalse(any(p['source']=='network' for p in report['points']))

    def test_required_network_identity_failure_still_fails_whole_capture(self):
        report=self.scenario('required_stale')
        self.assertEqual(report['result']['status'],'failed')
        self.assertIn('Required network',report['result']['error']['reason'])

    def test_malformed_identity_fields_are_not_quarantined_as_stale(self):
        report=self.scenario('malformed')
        self.assertEqual(report['result']['status'],'failed')
        self.assertIn('malformed',report['result']['error']['reason'])

    def test_shared_DTX_failure_is_not_local_network_degradation(self):
        report=self.scenario('shared_disconnect')
        self.assertEqual(report['result']['status'],'failed')
        self.assertIsNotNone(report['result']['error'])

    def test_real_target_instance_change_still_stops_all_sources(self):
        report=self.scenario('target_reuse')
        self.assertEqual(report['result']['status'],'failed')
        self.assertIn('instance changed',report['result']['error']['reason'])


if __name__=='__main__':unittest.main()
