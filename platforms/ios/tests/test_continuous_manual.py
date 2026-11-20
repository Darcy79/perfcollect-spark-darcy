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

from perfcollectios import continuous_capture, ios_target_preparation
from perfcollectios.continuous_capture import _CompactFreshnessWatch, run_continuous_metrics_owned
from perfcollectios.continuous_contract import (
    DEFAULT_RAW_RETENTION_BYTES, MANUAL_END_CONDITION, MANUAL_READY_FORMAT,
    PROJECTION_REF_ENCODING, parent_deadline_seconds, validate_request,
)
from perfcollectios.continuous_sources import TapSource
from perfcollectios.continuous_verify import iter_delivery_points, verify_archive
from perfcollectios.ios_target_preparation import OwnedSelectionValidator, capture_bundle_frames_owned
from perfcollectios import network_state_sidecar, pcapd_sample, temperature_sidecar
from long_activity_fixture import configuration
from test_activity_stop_tail import guarded_sdk
from test_continuous_storage import request
from test_ios_bundle_capture import BundleDvt
from test_pcapd_cellular_probe import Connection, framed, packet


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
                 network_state=False, slow_ack=False, revalidation=None, sysmon_data=False):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)/'capture'
                dvt=ManualBundleDvt(enqueue_target)
                dvt.count=40;dvt.interval=.14
                dvt.data.packet=partial(dvt.data.packet,padding_noops=0)
                if sysmon_data:
                    from bpylist2 import archiver
                    wire=dvt.wire
                    def sysmon_wire(code,payload=None,*,reply=None,data=False):
                        if type(payload) is dict and 'Processes' in payload:
                            payload=archiver.archive(payload)
                            data=True
                        return wire(code,payload,reply=reply,data=data)
                    dvt.wire=sysmon_wire
                params=manual_request()
                params['continuous'].update(stop_policy='manual',startup_timeout_s=3)
                if not silent:params['continuous']['progress_timeout_s']=3
                # Rotation has its own storage tests. Keep this lifecycle
                # fixture focused on ready, idle detection, stop, and ACKs.
                params['continuous']['storage']['segment_max_messages']=64
                if count_limit:params['continuous']['limits'].update(max_points=8,max_windows=8)
                if slow_ack:
                    params['continuous']['freshness'].update(warn_observation_to_ack_s=.04,
                        max_oldest_pending_age_s=.04,max_observation_to_ack_s=.04,violation_grace_s=.6)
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
                    if slow_ack:time.sleep(.08)
                    points.append(point);return True
                validate=OwnedSelectionValidator.__call__
                validation_calls=0
                async def validate_fixture(validator):
                    nonlocal validation_calls
                    validation_calls+=1
                    if revalidation and validation_calls==2:
                        raise TimeoutError('fixture process-list reply timed out')
                    current=await validate(validator)
                    if revalidation=='changed' and validation_calls==3:
                        return {**current,'instance_key':'different-fixture-instance'}
                    return current
                async def once(code):
                    dvt.wire(code,{'k':0})
                    await asyncio.sleep(.12)
                    dvt.wire(code,{'Processes':{3040:[3040,999,25,1000,2000,3000,4000]}})
                original_start=TapSource.start
                probe_started=asyncio.Event()
                sysmon_started=asyncio.Event()
                async def start(adapter):
                    if network_state and adapter.source=='sysmon':
                        self.assertTrue(probe_started.is_set())
                        sysmon_started.set()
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
                pcap_opened=asyncio.Event()
                discover=ios_target_preparation.discover_owned
                async def discover_fixture(*args,**kwargs):
                    result=await discover(*args,**kwargs)
                    if network_state=='cellular':
                        # Model a target discovery still waiting for its device reply.
                        await asyncio.wait_for(pcap_opened.wait(),1)
                    return result

                class CellularPcap:
                    def __init__(self,parent):
                        self.service=Connection(framed(packet(255)))
                        if parent is not client:raise AssertionError('Pcap must use the borrowed USB client')

                    async def connect(self):
                        pcap_opened.set()

                    async def close(self):
                        pass

                class NetworkDiagnostics:
                    async def connect(self):
                        pass

                    async def get_wifi(self):
                        probe_started.set()
                        if network_state=='cellular':return {'IOLinkStatus': 1}
                        await sysmon_started.wait()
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
                            temperature_sidecar,'supervise',stuck_temperature), patch.object(
                            OwnedSelectionValidator,'__call__',validate_fixture), patch.object(
                            continuous_capture,'_TARGET_REVALIDATION_INTERVAL_S',
                            .07 if revalidation else continuous_capture._TARGET_REVALIDATION_INTERVAL_S), patch.object(
                            pcapd_sample,'preflight',return_value=CellularPcap), patch.object(
                            ios_target_preparation,'discover_owned',discover_fixture):
                        result=await asyncio.wait_for(capture_bundle_frames_owned(dvt,cfg,emit=emit,
                            sdk=SimpleNamespace(budget=budget,diagnostics=diagnostics),stop_event=stop,
                            on_selected=lambda event:targets.append(event) or True,on_ready=on_ready,
                            diagnostics_lockdown=client if network_state else None),12)
                    if temperature_wait:self.assertTrue(optional_cancelled.is_set())
                    receipt=result['continuous'];native=root/'continuous'
                    if network_state:
                        path=root/network_state_sidecar.DIRECTORY
                        report,limit=network_state_sidecar.verify_seal(path)
                        cursor,network_points=network_state_sidecar.read_committed_points(path,through=limit)
                        self.assertEqual((report['status'],cursor),('stopped',limit))
                        expected='cellular' if network_state=='cellular' else 'wifi'
                        self.assertEqual([p['state'] for p in network_points],[expected])
                        timing=receipt['startup_timing']
                        if network_state=='cellular':
                            attempt,=report['cellular_probe']['recent_attempts']
                            self.assertEqual(attempt['interface_type_counts'],[[255,1]])
                            self.assertLess(attempt['start_host_perf_ns'],timing['target_accepted_host_perf_ns'])
                            self.assertLess(attempt['start_host_perf_ns'],
                                            timing['source_start_began_host_perf_ns']['sysmon'])
                        self.assertLess(timing['network_state_scheduled_host_perf_ns'],timing['target_accepted_host_perf_ns'])
                        self.assertLess(report['capture_started_host_perf_ns'],timing['source_start_began_host_perf_ns']['sysmon'])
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

    def test_compact_official_sdk_calls_the_native_sysmon_decoder(self):
        receipt,points,_,archived,verification=self.run_case(sysmon_data=True)
        self.assertEqual(receipt['stop_reason'],'user_requested',receipt['error'])
        decoder=receipt['sources']['sysmon']['decoder']
        self.assertTrue(decoder['enabled'],decoder)
        self.assertGreater(decoder['native_packets'],0)
        self.assertEqual(decoder['fallback_packets'],0)
        self.assertTrue(any(point['source']=='sysmon' for point in points))
        self.assertEqual([e['point'] for e in archived],points)
        self.assertEqual(verification['ACKs'],len(points))

    def test_compact_warns_for_old_ack_with_public_progress(self):
        receipt,points,_,archived,verification=self.run_case(slow_ack=True)
        self.assertEqual(receipt['stop_reason'],'user_requested',receipt['error'])
        self.assertTrue(receipt['freshness']['warned'])
        self.assertTrue(receipt['freshness']['age_limit_exceeded'])
        self.assertNotIn('failure',receipt['freshness'])
        self.assertEqual([e['point'] for e in archived],points)
        self.assertEqual(verification['ACKs'],len(points))

    def test_compact_stops_for_stalled_ack_or_sustained_byte_limit(self):
        policy=manual_request()['continuous']['freshness']
        clock=lambda value:int(value*1e9)
        watch=_CompactFreshnessWatch(policy)
        # Always queued, with advancing durable ACKs throughout the 18.5 s
        # age seen on device. The absolute age is not a progress watermark.
        for seq in range(19):
            self.assertIsNone(watch.check(clock(seq),published=seq+3,ack_seq=seq,backlog=498010))
        self.assertIsNone(watch.check(clock(18.5),published=24,ack_seq=18,backlog=498010))
        self.assertEqual(watch.check(clock(24),published=25,ack_seq=18,backlog=498010),'ack_stall')
        watch=_CompactFreshnessWatch(policy)
        too_large=policy['max_backlog_data_bytes']+1
        self.assertIsNone(watch.check(0,published=3,ack_seq=0,backlog=too_large))
        self.assertEqual(watch.check(clock(1),published=4,ack_seq=1,backlog=too_large),'backlog_bytes')

    def test_compact_retries_read_timeout_and_preserves_first_query_failure(self):
        receipt,points,_,_,verification=self.run_case(revalidation='recover')
        self.assertEqual(receipt['stop_reason'],'user_requested',receipt['error'])
        query=receipt['target_revalidation']
        self.assertEqual(query['query_timeouts'],1)
        failure=query['first_query_timeout']
        self.assertEqual((failure['type'],failure['stage'],failure['reason']),
            ('TimeoutError','target_revalidation.query','fixture process-list reply timed out'))
        self.assertTrue(any(p['sample']['source_timestamp']['value']>failure['observed_host_perf_ns']
                            for p in points))
        self.assertEqual(verification['ACKs'],len(points))

    def test_compact_revalidation_rejects_proven_change_after_timeout(self):
        receipt,_,_,_,_=self.run_case(revalidation='changed')
        self.assertEqual(receipt['status'],'failed')
        self.assertEqual(receipt['error']['stage'],'target_revalidation.identity')
        self.assertEqual(receipt['error']['reason'],'Selected process identity changed')
        self.assertEqual(receipt['target_revalidation']['first_query_timeout']['type'],'TimeoutError')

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

    def test_network_cellular_confirmation_can_open_during_owned_target_discovery(self):
        receipt,points,_,_,_=self.run_case(network_state='cellular')
        self.assertEqual(receipt['status'],'stopped',receipt['error'])
        self.assertEqual(receipt['network_state_source']['point_count'],1)
        self.assertTrue(points)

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
