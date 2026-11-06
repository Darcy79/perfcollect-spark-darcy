"""Stop-boundary races using real SDK replies and explicit read barriers."""
import asyncio
import json
from pathlib import Path
import tempfile
import types
import unittest
from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.continuous_sources import ServiceSource
from test_continuous_sdk import MultiDvt
from test_continuous_storage import request
from test_activity_stop_tail import guarded_sdk
from long_activity_fixture import configuration,binding


class StopTailTests(unittest.TestCase):
    def scenario(self,mode,*,capture_fn=run_continuous_metrics_owned,service_class=ServiceSource,save=None):
        async def run():
            entered=asyncio.Event();release=asyncio.Event();stop=asyncio.Event();wire_calls=0
            class Dvt(MultiDvt):
                async def frames_on(self,code):
                    # Isolate reply/stop ordering from an unrelated synthetic
                    # producer that ignores stop and emits a new frame burst.
                    self.wire(code,{'k':0})
                async def dispatch(self,channel_code,method,args,expects_reply=True):
                    nonlocal wire_calls
                    if method=='sampleAttributes:forPIDs:':
                        wire_calls+=1
                        if mode=='rpc_inflight' and wire_calls==2:
                            self.counter+=1;identifier=self.counter
                            self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                            entered.set()
                            async def reply():
                                await release.wait();self.rpc_reply(identifier,{3040:{'pid':3040,'net.rx.bytes':200,'net.tx.bytes':300}})
                            self.jobs.append(asyncio.create_task(reply()));return identifier
                    return await super().dispatch(channel_code,method,args,expects_reply)
            class Barrier(service_class):
                async def read(self):
                    result=await super().read()
                    if mode=='returned_before_handoff' and not entered.is_set():entered.set();await release.wait()
                    return result
            class Opaque:
                async def start(self):entered.set()
                async def read(self):await asyncio.sleep(3600)
                async def stop_receiving(self):pass
                def pending(self):return False
                def cleanup(self):return {'closed':True,'source_error':None}
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                dvt=Dvt();root=Path(directory)/'capture';config={**configuration(root),**request()}
                config['continuous'].update(duration_s=20,stop_grace_s=1)
                adapter=Opaque() if mode=='unproven' else Barrier(dvt,'network',3040,60000 if mode=='interval_wait' else 100)
                async def controller():
                    if mode=='interval_wait':
                        while wire_calls<1:await asyncio.sleep(.01)
                        await asyncio.sleep(.1)
                    else:await entered.wait()
                    stop.set();await asyncio.sleep(.2);release.set()
                controller_task=asyncio.create_task(controller());points=[]
                try:
                    result=await capture_fn(dvt,types.SimpleNamespace(budget=budget),config,
                        emit=lambda p:points.append(p) or True,validate_target=binding,stop_event=stop,
                        _adapters={'network':adapter})
                    receipt={'mode':mode,'device_operations':False,'sample_RPC_calls':wire_calls,'result':result,
                        'network_points':sum(p['source']=='network' for p in points)}
                    if save is not None:
                        save.write_text(json.dumps(receipt,indent=2),encoding='utf-8')
                    return receipt
                finally:
                    release.set();controller_task.cancel();await asyncio.gather(controller_task,return_exceptions=True);await dvt.close()
        return asyncio.run(run())

    def test_stop_during_interval_starts_no_next_RPC_and_no_read_cancel(self):
        receipt=self.scenario('interval_wait');result=receipt['result'];network=result['sources']['network']
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(receipt['sample_RPC_calls'],1)
        self.assertEqual(network['read_handoff']['cancel_requests'],0)
        self.assertIsNone(network['read_handoff']['retained_result'])
        self.assertEqual(network['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(network['termination']['network_read']['stopped_before_RPC'],1)

    def test_stop_waits_bounded_inflight_RPC_and_archives_its_reply(self):
        receipt=self.scenario('rpc_inflight');result=receipt['result'];network=result['sources']['network']
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(receipt['sample_RPC_calls'],2)
        self.assertEqual(network['source_messages_archived'],2)
        self.assertEqual(network['termination']['network_read']['RPC_started'],2)
        self.assertEqual(network['termination']['network_read']['RPC_completed'],2)
        self.assertEqual(network['tail_integrity']['status'],'confirmed_drained')

    def test_reply_already_taken_before_handoff_is_drained_after_close(self):
        receipt=self.scenario('returned_before_handoff');result=receipt['result'];network=result['sources']['network']
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(network['source_messages_archived'],1)
        self.assertEqual(network['read_handoff']['delivered_results'],1)
        self.assertEqual(network['read_handoff']['cancel_requests'],0)
        self.assertIsNone(network['read_handoff']['retained_result'])

    def test_unproven_cancel_cannot_be_healthy(self):
        result=self.scenario('unproven')['result']
        self.assertIn(result['status'],('failed','degraded'))
        self.assertEqual(result['tail_integrity']['status'],'unknown')
        self.assertIn('network',result['tail_integrity']['unknown_sources'])

    def test_graphics_queue_shutdown_is_accepted_only_with_close_and_queue_evidence(self):
        result=self.scenario('interval_wait')['result'];graphics=result['sources']['graphics']
        self.assertEqual(graphics['tail_integrity']['status'],'confirmed_drained')
        self.assertTrue(graphics['termination']['cancel_reply_observed'])
        self.assertEqual(graphics['termination']['queues']['payload_pending'],0)
        self.assertIn(graphics['read_handoff']['terminal_error'],(None,'QueueShutDown','QueueShutDownError'))


if __name__=='__main__':unittest.main()
