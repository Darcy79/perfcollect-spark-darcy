"""Manual end condition, bounded progress and unchanged durable delivery."""
import asyncio
from copy import deepcopy
from functools import partial
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.continuous_contract import (
    DEFAULT_RAW_RETENTION_BYTES, MANUAL_END_CONDITION, MANUAL_READY_FORMAT,
    PROJECTION_REF_ENCODING, parent_deadline_seconds, validate_request,
)
from perfcollectios.continuous_sources import TapSource
from perfcollectios.continuous_verify import iter_delivery_points, verify_archive
from perfcollectios.ios_target_preparation import capture_bundle_frames_owned
from perfcollectios import temperature_sidecar
from long_activity_fixture import configuration
from test_activity_stop_tail import guarded_sdk
from test_continuous_storage import request
from test_ios_bundle_capture import BundleDvt


def manual_request():
    value=request()
    policy=value['continuous']
    policy.update(schema_version=2,raw_retention_bytes=DEFAULT_RAW_RETENTION_BYTES,
        delivery_encoding=PROJECTION_REF_ENCODING,end_condition=MANUAL_END_CONDITION,
        progress_timeout_s=1,duration_s=None)
    for name in ('sysmon','graphics','network'):
        policy['sources'][name]['interval_ms']=200
    return value


class ManualBundleDvt(BundleDvt):
    """Stop future synthetic samples when the device acknowledges source stop."""

    def __init__(self, enqueue_target=None):
        super().__init__()
        self.sample_tasks = {}
        self.enqueue_target = enqueue_target

    async def dispatch(self, channel_code, method, args, expects_reply=True):
        if method == 'runningProcesses' and self.enqueue_target is not None:
            from pymobiledevice3.dtx.ns_types import NSMutableArray
            name, path = self.enqueue_target
            self.process_queries += 1
            self.counter += 1
            identifier = self.counter
            self.dtx._pending_replies[identifier] = asyncio.get_running_loop().create_future()
            self.rpc_reply(identifier, NSMutableArray([{'pid': 3040, 'name': name, 'path': path,
                                                        'uniqueID': 999, 'startAbsTime': 100}]))
            return identifier
        if method in ('stop', 'stopSampling'):
            task = self.sample_tasks.pop(channel_code, None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        previous = len(self.jobs)
        result = await super().dispatch(channel_code, method, args, expects_reply)
        if method in ('start', 'startSamplingAtTimeInterval:') and len(self.jobs) > previous:
            self.sample_tasks[channel_code] = self.jobs[-1]
        return result


class ManualTests(unittest.TestCase):
    def test_manual_and_timed_contracts_have_distinct_termination(self):
        timed=request()
        self.assertIsInstance(parent_deadline_seconds(timed),int)
        manual=manual_request()
        self.assertEqual(validate_request(manual),manual)
        self.assertIsNone(parent_deadline_seconds(manual))
        formal=deepcopy(manual)
        formal['continuous']['stop_policy']='manual'
        self.assertEqual(validate_request(formal),formal)
        self.assertIsNone(parent_deadline_seconds(formal))
        for changes in ({'duration_s':1},{'schema_version':1},{'mode':'receive_diagnostic'},
                        {'end_condition':'timed'},{'progress_timeout_s':True},{'progress_timeout_s':121}):
            with self.subTest(changes=changes):
                invalid=deepcopy(manual);invalid['continuous'].update(changes)
                with self.assertRaises(ValueError):validate_request(invalid)
        manual['continuous']['sources']['sysmon']['interval_ms']=1000
        with self.assertRaisesRegex(ValueError,'three Sysmon intervals'):validate_request(manual)

    def test_manual_requires_parent_stop_and_ready_controls(self):
        cfg={**configuration(Path('not-created')) ,**manual_request()}
        with self.assertRaisesRegex(ValueError,'owned stop event and a ready callback'):
            asyncio.run(run_continuous_metrics_owned(None,None,cfg,emit=lambda _:True,
                validate_target=None,stop_event=asyncio.Event()))

    def run_case(self,*,silent=False,blocked=False,count_limit=False,temperature_wait=False,enqueue_target=None,
                 network_state=False):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)/'capture'
                dvt=ManualBundleDvt(enqueue_target)
                dvt.count=40;dvt.interval=.14
                dvt.data.packet=partial(dvt.data.packet,padding_noops=0)
                params=manual_request()
                params['continuous'].update(stop_policy='manual',startup_timeout_s=3)
                if not silent:params['continuous']['progress_timeout_s']=3
                # Rotation has its own storage tests. Keep this lifecycle
                # fixture focused on ready, idle detection, stop, and ACKs.
                params['continuous']['storage']['segment_max_messages']=64
                if count_limit:params['continuous']['limits'].update(max_points=8,max_windows=8)
                cfg={**configuration(root),**params}
                cfg.pop('pid')
                if temperature_wait:
                    cfg.update(synthetic=False,temperature_enabled=True)
                    params['continuous'].update(stop_grace_s=2,derive_grace_s=2)
                if network_state:
                    cfg.update(synthetic=False,network_state_enabled=True)
                if enqueue_target is not None:
                    cfg.update(app_id='com.tencent.xin',host_enqueue_enabled=True)
                loop=asyncio.get_running_loop()
                stop=asyncio.Event();ready=[];points=[];targets=[]
                failsafe=loop.call_later(7,stop.set)
                scheduled=None
                def on_ready(event):
                    nonlocal scheduled
                    self.assertTrue(targets)
                    ready.append((event,time.perf_counter_ns()))
                    if not (silent or count_limit):scheduled=loop.call_later(1.45,stop.set)
                    return True
                def emit(point):
                    self.assertTrue(targets)
                    points.append(point);return True
                async def once(code):
                    dvt.wire(code,{'k':0})
                    await asyncio.sleep(.12)
                    dvt.wire(code,{'Processes':{3040:[3040,999,25,1000,2000,3000,4000]}})
                original_start=TapSource.start
                async def start(adapter):
                    if blocked and adapter.source=='app_frames':await asyncio.Future()
                    else:await original_start(adapter)
                if silent:dvt.memory_on=once
                optional_cancelled=asyncio.Event()
                async def stuck_temperature(output, serial, owned_stop):
                    try:
                        await owned_stop.wait()
                        await asyncio.Future()
                    finally:
                        optional_cancelled.set()
                class NetworkDiagnostics:
                    async def connect(self):
                        pass

                    async def get_wifi(self):
                        return {'IOLinkStatus': 3}

                    async def close(self):
                        pass

                client=SimpleNamespace(paired=True,udid=cfg['transport']['serial'],
                    service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB')))
                def diagnostics(parent):
                    self.assertIs(parent,client)
                    return NetworkDiagnostics()
                try:
                    with patch.object(TapSource,'start',start), patch.object(
                            temperature_sidecar,'supervise',stuck_temperature):
                        result=await asyncio.wait_for(capture_bundle_frames_owned(dvt,cfg,emit=emit,
                            sdk=SimpleNamespace(budget=budget,diagnostics=diagnostics),stop_event=stop,
                            on_selected=lambda event:targets.append(event) or True,on_ready=on_ready,
                            diagnostics_lockdown=client if network_state else None),12)
                    if temperature_wait:self.assertTrue(optional_cancelled.is_set())
                    receipt=result['continuous'];native=root/'continuous'
                    if network_state:
                        from perfcollectios import network_state_sidecar
                        path=root/network_state_sidecar.DIRECTORY
                        report,limit=network_state_sidecar.verify_seal(path)
                        cursor,network_points=network_state_sidecar.read_committed_points(path,through=limit)
                        self.assertEqual((report['status'],cursor),('stopped',limit))
                        self.assertEqual([p['state'] for p in network_points],['wifi'])
                    if enqueue_target is not None:
                        from perfcollectios import host_enqueue_source
                        self.assertEqual(sum(name.endswith('activitytracetap') for _,name in dvt.allocated),1)
                        status=receipt['host_enqueue_source']['status']
                        if enqueue_target[0]=='WeChat':
                            self.assertEqual(status,'no_queue_windows',receipt['host_enqueue_source'])
                            terminal,limit=host_enqueue_source.verify_seal(root/host_enqueue_source.DIRECTORY)
                            self.assertEqual((terminal['emitter_pid'],limit.next_seq),(3040,0))
                        else:
                            self.assertEqual(status,'ineligible_target')
                            self.assertFalse((root/host_enqueue_source.DIRECTORY).exists())
                    archived=list(iter_delivery_points(native))
                    verification=verify_archive(native,expect_complete=receipt['status']=='stopped')
                    return receipt,points,ready,archived,verification
                finally:
                    failsafe.cancel()
                    if scheduled:scheduled.cancel()
                    await dvt.close()
        return asyncio.run(run())

    def test_manual_continues_past_one_second_and_drains_on_user_stop(self):
        receipt,points,ready,archived,verification=self.run_case()
        self.assertEqual(receipt['status'],'stopped',receipt['error'])
        self.assertEqual(receipt['stop_reason'],'user_requested')
        self.assertEqual(receipt['stop_policy'],'manual')
        self.assertEqual(receipt['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(len(ready),1)
        event,stamp=ready[0]
        self.assertEqual(event,{'format':MANUAL_READY_FORMAT,'run_id':receipt['run_id'],
                                'required_sources':['app_frames','sysmon']})
        self.assertGreater(max(p['sample']['source_timestamp']['value'] for p in points if p['source']=='sysmon'),
                           stamp+1_000_000_000)
        self.assertEqual([e['point'] for e in archived],points)
        self.assertEqual(verification['ACKs'],len(points))

    def test_manual_first_point_does_not_cancel_startup_deadline(self):
        receipt,points,ready,_,_=self.run_case(blocked=True)
        self.assertEqual(receipt['status'],'failed')
        self.assertEqual(receipt['error']['type'],'TimeoutError')
        self.assertEqual(receipt['error']['stage'],'startup')
        self.assertFalse(ready)
        self.assertTrue(any(p['source']=='sysmon' for p in points))

    def test_manual_requires_selected_sysmon_progress_even_if_other_sources_continue(self):
        receipt,points,ready,_,verification=self.run_case(silent=True)
        self.assertEqual(receipt['status'],'failed')
        self.assertEqual(receipt['stop_reason'],'required_source_idle')
        self.assertEqual(receipt['error']['stage'],'sysmon.progress')
        self.assertTrue(ready and points)
        self.assertEqual(verification['ACKs'],len(points))

    def test_manual_cumulative_point_budget_remains_enforced(self):
        receipt,points,_,_,verification=self.run_case(count_limit=True)
        self.assertEqual(receipt['status'],'failed')
        self.assertEqual(receipt['stop_reason'],'capture_limit_reached')
        self.assertEqual(receipt['error']['reason'],'session count quota: points')
        self.assertEqual(verification['ACKs'],len(points))
        self.assertEqual(len(points),8)

    def test_network_state_uses_borrowed_usb_without_changing_primary_points(self):
        receipt,points,_,archived,_=self.run_case(network_state=True)
        self.assertEqual(receipt['status'],'stopped',receipt['error'])
        self.assertEqual(receipt['network_state_source']['status'],'stopped')
        self.assertEqual(receipt['network_state_source']['point_count'],1)
        self.assertTrue(points and archived)

    def test_optional_temperature_cannot_delay_primary_finalization(self):
        receipt,points,_,_,verification=self.run_case(temperature_wait=True)
        self.assertEqual(receipt['status'],'stopped',receipt['error'])
        self.assertEqual(receipt['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(receipt['temperature_source']['status'],'stop_budget_exhausted')
        self.assertEqual(verification['ACKs'],len(points))

    def test_opt_in_enqueue_uses_existing_activity_tap_and_requires_selected_host(self):
        for target in (('WeChat','/private/fixture/WeChat.app/WeChat'),
                       ('com.apple.WebKit.WebContent','/System/fixture/WebContent')):
            with self.subTest(target=target[0]):
                receipt,points,_,_,verification=self.run_case(enqueue_target=target)
                self.assertEqual(receipt['status'],'stopped',receipt['error'])
                self.assertTrue(any(point['source']=='app_frames' for point in points))
                self.assertEqual(verification['ACKs'],len(points))


if __name__=='__main__':
    unittest.main()
