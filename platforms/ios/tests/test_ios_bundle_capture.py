"""Exact bundle main selection on one formal owned SDK connection."""
import asyncio
from collections import Counter
import copy
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from perfcollectios import ios_target_preparation as prep
from perfcollectios.app_sync_diagnostic import _process_inventory,json_bytes
from perfcollectios.continuous_contract import DEFAULT_RAW_RETENTION_BYTES,PROJECTION_REF_ENCODING
from perfcollectios.continuous_sources import TapSource
from perfcollectios.fps_candidates import ProcessCatalog
from test_continuous_sdk import MultiDvt
from test_continuous_storage import request
from long_activity_fixture import configuration
from test_activity_stop_tail import guarded_sdk

def catalog():
    rows=[{'pid':3040,'name':'WeChat','bundleIdentifier':'com.synthetic.xin','realAppName':'/x/WeChat.app/WeChat','startDate':{'$type':'NSDate','raw_timestamp':1.}},
          {'pid':4255,'name':'com.apple.WebKit.WebContent','realAppName':'/system/WebContent','startDate':{'$type':'NSDate','raw_timestamp':2.}},
          {'pid':99,'name':'unrelated-high-cpu','realAppName':'/system/Other','startDate':{'$type':'NSDate','raw_timestamp':3.}}]
    return ProcessCatalog(rows,3040,{'file':'synthetic-discovery','sha256':'a'*64},app_id='com.synthetic.xin')


class BundleDvt(MultiDvt):
    def __init__(self,mode='valid'):
        super().__init__(count=5,interval=.1)
        self.mode=mode
        self.bundle_queries=0
        self.process_queries=0
        self.frame_producers={}
        self.network_pids=[]

    async def frames_on(self,code):
        self.frame_producers[code]=asyncio.current_task()
        await super().frames_on(code)

    async def reply(self,identifier,code):
        # Model a producer which stops before acknowledging channel cancellation.
        producer=self.frame_producers.pop(code,None)
        if producer is not None:
            producer.cancel()
            await asyncio.gather(producer,return_exceptions=True)
        await super().reply(identifier,code)

    async def dispatch(self,channel_code,method,args,expects_reply=True):
        if method in ('startSamplingForPIDs:','sampleAttributes:forPIDs:','stopSamplingForPIDs:'):
            self.network_pids.append(list(args[-1]))
        if method=='processIdentifierForBundleIdentifier:':
            self.bundle_queries+=1
        if method=='runningProcesses':
            from pymobiledevice3.dtx.ns_types import NSMutableArray
            self.process_queries+=1
            self.counter+=1
            identifier=self.counter
            self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
            row={'pid':3040,'name':'synthetic-main','path':'/synthetic/Main','uniqueID':999,'startAbsTime':100}
            if self.mode=='conflict':row['bundleIdentifier']='com.synthetic.other'
            if self.mode=='changed' and self.process_queries>1:row['uniqueID']=1000
            rows=[row]
            if self.mode=='wechat_network':
                rows.append({'pid':4255,'name':'arbitrary-helper','path':'/synthetic/Helper','uniqueID':888})
            self.rpc_reply(identifier,NSMutableArray(rows))
            return identifier
        return await super().dispatch(channel_code,method,args,expects_reply)

class BundleTests(unittest.TestCase):
    def test_selection_rejects_missing_ambiguous_and_identity_conflicts(self):
        for mode in ('missing','ambiguous','bundle','identity','explicit_pid'):
            with self.subTest(mode=mode):
                cat=catalog()
                cfg={'app_id':cat.app_id}
                if mode=='missing':cat.bound_pid=9999
                if mode=='ambiguous':
                    from perfcollectios.fps_candidates import ProcessCatalog
                    cat=ProcessCatalog([*cat.raw,copy.deepcopy(cat.raw[0])],3040,cat.ref,app_id=cat.app_id)
                if mode=='bundle':cat.raw[0]['bundleIdentifier']='com.synthetic.other'
                if mode=='identity':cat.raw[0].pop('startDate')
                if mode=='explicit_pid':cfg['pid']=4255
                with self.assertRaises(ValueError):prep.select_bundle_main(cat,cfg)

    def test_invalid_request_rejected_before_discovery(self):
        async def run():
            with patch.object(prep,'discover_owned') as discover:
                with self.assertRaises(ValueError):
                    await prep.capture_bundle_frames_owned(object(),{'app_id':'bad bundle'},emit=lambda p:True,sdk=None)
                discover.assert_not_called()
        asyncio.run(run())

    def scenario(self,mode='valid',*,hold_activity_for_ACK=False,transport_kind=None):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as temp:
                dvt=BundleDvt(mode)
                cfg={**configuration(Path(temp)/'capture'),**request()}
                cfg.pop('pid')
                if transport_kind is not None:
                    cfg['transport']['kind']=transport_kind
                    cfg.update(temperature_enabled=True,network_state_enabled=True,synthetic=False)
                client=None
                if mode=='wechat_network':
                    cfg.update(app_id='com.tencent.xin',wechat_network_attribution_enabled=True,synthetic=False)
                    client=types.SimpleNamespace(udid=cfg['transport']['serial'],paired=True,
                        service=types.SimpleNamespace(mux_device=types.SimpleNamespace(connection_type='USB')))
                cfg['continuous']['duration_s']=3
                if hold_activity_for_ACK:
                    cfg['continuous'].update(schema_version=2,raw_retention_bytes=DEFAULT_RAW_RETENTION_BYTES,
                        delivery_encoding=PROJECTION_REF_ENCODING)
                points=[]
                selections=[]
                stop=asyncio.Event()
                first_ACK=asyncio.Event()
                loop=asyncio.get_running_loop()
                original_start=TapSource.start
                async def start(adapter):
                    if hold_activity_for_ACK and adapter.source=='app_frames':
                        await asyncio.wait_for(first_ACK.wait(),2)
                    return await original_start(adapter)
                def emit(point):
                    self.assertTrue(selections)
                    points.append(point)
                    if len(points)==1:
                        loop.call_soon_threadsafe(first_ACK.set)
                    return True
                async def timer():
                    await asyncio.sleep(1.2)
                    stop.set()
                task=asyncio.create_task(timer())
                def selected(event):
                    self.assertEqual(points,[])
                    self.assertEqual(dvt.configs,{})
                    selections.append(event)
                    return mode!='reject_target'
                try:
                    with patch.object(TapSource,'start',start):
                        if mode=='changed':
                            async def revalidate(owner,sdk,config,*,validate_target,**kwargs):
                                self.assertIs(owner,dvt)
                                self.assertEqual((await validate_target())['pid'],3040)
                                with self.assertRaisesRegex(ValueError,'instance changed'):
                                    await validate_target()
                                return {'status':'fixture_revalidation'}
                            with patch('perfcollectios.continuous_capture.run_continuous_metrics_owned',side_effect=revalidate):
                                result=await prep.capture_bundle_frames_owned(dvt,cfg,emit=emit,
                                    sdk=types.SimpleNamespace(budget=budget),stop_event=stop,on_selected=selected)
                        else:
                            result=await prep.capture_bundle_frames_owned(dvt,cfg,emit=emit,
                                sdk=types.SimpleNamespace(budget=budget),stop_event=stop,on_selected=selected,
                                diagnostics_lockdown=client)
                    if mode=='wechat_network':
                        self.assertTrue(dvt.network_pids)
                        self.assertTrue(all(pids==[3040] for pids in dvt.network_pids))
                    self.assertEqual(len(selections),1)
                    self.assertEqual(selections[0]['selected_process']['pid'],3040)
                    timings=json.loads((Path(cfg['output'])/'selection-timing.json').read_bytes())
                    return result,points,dvt.bundle_queries,dvt.process_queries,dvt.configs,timings
                finally:
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
                    await dvt.close()
        return asyncio.run(run())

    def test_wechat_binding_preserves_raw_association_without_merging_helper(self):
        counts=Counter({(4255,3040):7,(3040,3040):2})
        with patch('perfcollectios.wechat_network._scan',return_value=('observed',counts,{})) as scan:
            result,points,bundles,processes,_,_=self.scenario(mode='wechat_network')
        scan.assert_awaited_once()
        self.assertEqual((bundles,processes),(1,2))
        receipt=result['continuous']
        attribution=receipt['wechat_network_attribution']
        self.assertEqual(attribution['scope'],'wechat_main_process_only')
        self.assertEqual(attribution['queried_pids'],[3040])
        self.assertFalse(attribution['host_total_available'])
        self.assertEqual(attribution['observed_members'][0]['pid'],4255)
        self.assertEqual(attribution['observed_members'][0]['association'],'observed_pid_epid_for_same_instance')
        self.assertFalse(attribution['observed_members'][0]['included_in_counters'])
        self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'],len(points))
        network=[point['sample'] for point in points if point['source']=='network']
        self.assertTrue(network)
        for sample in network:
            self.assertEqual(sample['payload']['network_attribution']['coverage'],'partial')
            self.assertEqual([row['pid'] for row in sample['payload']['network_attribution']['members']],[3040])
            self.assertEqual(sample['metrics']['network.process_rx_bytes']['statistic'],'cumulative_counter')
        self.assertTrue(all('network_attribution' not in point['sample'].get('payload',{})
                            for point in points if point['source']!='network'))
        sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'collector'))
        try:
            from perfcollect.adapters.ios.ios_continuous_points import PointAdmission
            req=request()
            req['continuous']['duration_s']=3
            target={**network[0]['target'],'process_instance':None}
            admission=PointAdmission(req,target)
            for seq, point in enumerate(points):
                self.assertTrue(admission.admit({'seq':seq,'point':point},
                    lambda sample, refs: {'durable':True})['durable'])
        finally:
            sys.path.pop(0)

    def test_one_owned_discovery_no_preparation_and_all_four_sources(self):
        result,points,bundles,processes,configs,timing=self.scenario()
        self.assertEqual((bundles,processes),(1,1))
        self.assertEqual(len(configs),2)
        self.assertEqual(result['selected_process']['pid'],3040)
        self.assertEqual({p['source'] for p in points},{'app_frames','sysmon','graphics','network'})
        self.assertEqual(result['continuous']['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(result['continuous']['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(timing['selection_origin'],'exact_bundle_main_owned_snapshot')
        self.assertEqual(set(timing['device_queries']),{'connect_wall_ns','bundle_pid_wall_ns','running_processes_wall_ns'})
        self.assertEqual(set(timing['host_discovery_phases']),{
            'host_verify_wall_ns','host_snapshot_archive_wall_ns','close_metadata_channels_wall_ns'})

    def test_network_capture_reuses_owned_bundle_source_pipeline_and_skips_usb_auxiliaries(self):
        with patch('perfcollectios.temperature_sidecar.supervise') as temperature, patch(
                'perfcollectios.network_state_sidecar.capture') as network_state:
            result,points,bundles,processes,_,_=self.scenario(transport_kind='network')
        temperature.assert_not_called()
        network_state.assert_not_called()
        self.assertEqual((bundles,processes),(1,1))
        self.assertEqual({point['source'] for point in points},{'app_frames','sysmon','graphics','network'})
        receipt=result['continuous']
        self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(receipt['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(receipt['temperature_source']['status'],'unsupported_transport')
        self.assertEqual(receipt['network_state_source']['status'],'no_owned_paired_usb')

    def test_remote_pairing_capture_reuses_owned_pipeline(self):
        with patch('perfcollectios.temperature_sidecar.supervise') as temperature, patch(
                'perfcollectios.network_state_sidecar.capture') as network_state:
            result,points,bundles,processes,_,_=self.scenario(transport_kind='remote_pairing')
        temperature.assert_not_called()
        network_state.assert_not_called()
        self.assertEqual((bundles,processes),(1,1))
        self.assertEqual({point['source'] for point in points},{'app_frames','sysmon','graphics','network'})
        receipt=result['continuous']
        self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(receipt['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(receipt['temperature_source']['status'],'unsupported_transport')
        self.assertEqual(receipt['network_state_source']['status'],'no_owned_paired_usb')

    def test_first_bound_sysmon_point_does_not_wait_for_activity(self):
        result,points,bundles,processes,_,selection=self.scenario(hold_activity_for_ACK=True)
        self.assertEqual((bundles,processes),(1,1))
        receipt=result['continuous']
        self.assertEqual(receipt['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(points[0]['source'],'sysmon')
        self.assertEqual(points[0]['sample']['target']['process_id'],3040)
        timing=receipt['startup_timing']
        stages=[selection['identity_checked_host_perf_ns'],timing['target_accepted_host_perf_ns'],
            timing['initial_liveness_verified_host_perf_ns'],timing['source_ready_host_perf_ns']['sysmon'],
            timing['first_receiver_ACK_host_perf_ns'],timing['source_ready_host_perf_ns']['app_frames']]
        self.assertEqual(stages,sorted(stages))
        self.assertLess(stages[-2],stages[-1])
        self.assertIsNone(receipt['freshness']['first_metric_start_to_ACK_s'])

    def test_inventory_matches_previous_byte_capped_prefix(self):
        rows=[None,{'pid':True},{'pid':8}]
        rows.extend({'pid':i,'name':'进程"\\\n'*i} for i in range(2,130))
        expected=[]
        for index,row in enumerate(rows):
            if isinstance(row,dict) and type(row.get('pid')) is int:
                item={'pid':row['pid'],'name':row.get('name'),'raw_row_index':index}
                if len(json_bytes(expected+[item]))>32*1024:break
                expected.append(item)
        self.assertLess(len(expected),len(rows)-2)
        self.assertEqual(_process_inventory(rows),expected)
        single={'pid':1,'name':''}
        empty_item={**single,'raw_row_index':0}
        single['name']='x'*(32*1024-len(json_bytes([empty_item])))
        self.assertEqual(len(json_bytes(_process_inventory([single,{'pid':2}]))),32*1024)

    def test_target_callback_rejection_prevents_source_start(self):
        with self.assertRaisesRegex(ValueError,'not accepted'):self.scenario('reject_target')

    def test_bundle_conflict_rejects_before_sources(self):
        with self.assertRaisesRegex(ValueError,'bundle identity conflicts'):self.scenario('conflict')

    def test_old_profile_is_rejected_before_discovery(self):
        async def run():
            with tempfile.TemporaryDirectory() as temp:
                cfg={**configuration(Path(temp)/'unused'),'profile':'long_180s'}
                with patch.object(prep,'discover_owned') as discover:
                    with self.assertRaisesRegex(ValueError,'continuous profile'):
                        await prep.capture_bundle_frames_owned(object(),cfg,emit=lambda p:True,sdk=None)
                    discover.assert_not_called()
        asyncio.run(run())

    def test_subsequent_liveness_query_rejects_instance_change(self):
        _,_,bundles,processes,_,_=self.scenario('changed')
        self.assertEqual((bundles,processes),(1,2))

if __name__=='__main__':unittest.main()
