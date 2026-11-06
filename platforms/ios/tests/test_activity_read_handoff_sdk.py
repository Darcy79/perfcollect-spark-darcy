"""Real SDK queues/guard with deterministic post-get handoff scheduling."""
import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from perfcollectios import activity_long_capture as long,activity_frame_probe as probe
from perfcollectios.activity_read_owner import ActivityReadOwner,WAITING
from perfcollectios.receive_audit import ReceiveAudit,fingerprint
from perfcollectios.receive_audit_verify import verify_receive_archive
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from long_activity_fixture import configuration,binding
from test_native_activity_decoder import op

HERE=Path('docs-local/ios-activity-read-handoff-20261104')


class SDKReadHandoffTests(unittest.TestCase):
    def case(self,mode,*,short=False):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as temp:
                root=Path(temp);stop=asyncio.Event()
                class RaceDvt(DynamicDvt):
                    async def frames_on(owner,code):
                        owner.wire(code,{'k':0})
                        # Valid synthetic opcode input, exactly the missing
                        # message's length; never pretend this is its old body.
                        owner.wire(code,op(5)*50652,data=True)
                        await asyncio.sleep(.25);stop.set()
                dvt=RaceDvt(b'')
                session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False)
                audit=None if short else ReceiveAudit(root/'audit')
                if audit:audit.attach(dvt)
                consumed=asyncio.Event();release=asyncio.Event();post_get=threading.Event()
                taken=[];active=peak=cancelled=0;triggered=False;wait_timeouts=0;capture_task=None
                outputs=[];io_done=threading.Event();io_done.set();init=long.LongOutput.__init__
                def initialized(owner,*args,**kwargs):init(owner,*args,**kwargs);outputs.append(owner)
                read=session.read;close=session.stop_receiving;original_wait=asyncio.wait;original_poll=ActivityReadOwner.poll
                async def take():
                    item=await read();taken.append((item[0],fingerprint(*item)))
                    return item
                async def controlled_wait(tasks,*args,**kwargs):
                    nonlocal triggered
                    result=await original_wait(tasks,*args,**kwargs)
                    for task in tasks:
                        if getattr(getattr(task,'get_coro',lambda:None)(),'__qualname__','')==take.__qualname__ and task.done() and not task.cancelled() and task.exception() is None:
                            if task.result()[0]=='data' and not triggered:
                                triggered=True;consumed.set();post_get.set();await release.wait()
                    return result
                async def proxy():
                    nonlocal active,peak,cancelled,triggered
                    active+=1;peak=max(peak,active)
                    try:
                        if mode in ('budget','budget_done','cancel'):
                            item=await take()
                            if item[0]=='data' and not triggered:
                                triggered=True;consumed.set();post_get.set()
                                if mode=='budget_done':
                                    budget.reject('deterministic budget failure with completed read and stop');stop.set()
                                else:
                                    try:await release.wait()
                                    except asyncio.CancelledError:
                                        if mode!='cancel':raise
                            return item
                        return await budget.guard(take())
                    except asyncio.CancelledError:cancelled+=1;raise
                    finally:active-=1
                async def poll(owner,*args,**kwargs):
                    nonlocal wait_timeouts
                    item=await original_poll(owner,*args,**kwargs)
                    if item is WAITING and consumed.is_set():
                        wait_timeouts+=1
                        if mode=='timeout':release.set()
                    return item
                async def stopping():
                    release.set()  # existing held read is consumed by the tail owner
                    return await close()
                async def control():
                    await consumed.wait()
                    if mode in ('stop','short'):stop.set()
                    elif mode=='budget':budget.reject('deterministic budget failure after tap_get')
                    elif mode=='cancel':capture_task.cancel()
                original_consume=long.LongOutput.consume
                def consume(owner,*args):
                    io_done.clear()
                    try:
                        original_consume(owner,*args)
                        if mode=='decode' and args[0]==1:
                            if not post_get.wait(1):raise AssertionError('SDK did not consume held DATA')
                            owner.derivation_broken=True
                            raise ValueError('injected derivation failure after tap_get')
                    finally:io_done.set()
                session.read=proxy;session.stop_receiving=stopping
                controller=asyncio.create_task(control())
                try:
                    with patch.object(asyncio,'wait',controlled_wait),patch.object(ActivityReadOwner,'poll',poll),patch.object(long.LongOutput,'consume',consume),patch.object(long.LongOutput,'__init__',initialized):
                        if short:
                            config={**configuration(root/'capture'),'limits':{'duration_s':.08},'derivation_backend':'native-frames-v1'}
                            config.pop('profile')
                            result=await probe.run_capture(config,emit=lambda p:True,stop_event=stop,session_factory=lambda provider,limits:session)
                        else:
                            capture_task=asyncio.create_task(long.run_long_180s_owned(dvt,types.SimpleNamespace(budget=budget),configuration(root/'capture'),
                                emit=lambda p:True,validate_target=binding,stop_event=stop,_session=session,receive_audit=audit))
                            if mode=='cancel':
                                with self.assertRaises(asyncio.CancelledError):await capture_task
                                result=json.loads((root/'capture/manifest.json').read_bytes())
                            else:result=await capture_task
                finally:
                    release.set();controller.cancel();await asyncio.gather(controller,return_exceptions=True)
                    await dvt.close()
                    for _ in range(100):
                        if io_done.is_set():break
                        await asyncio.sleep(.01)
                    if mode=='cancel' and io_done.is_set():
                        for owner in outputs:owner.close()
                    summary=audit.close(owner_closed=True) if audit else None
                HERE.mkdir(parents=True,exist_ok=True)
                (HERE/('debug-'+mode+'.json')).write_text(json.dumps(result,indent=2),encoding='utf-8')
                self.assertTrue(triggered);self.assertEqual(peak,1);self.assertEqual(cancelled,0)
                if mode!='cancel':
                    self.assertEqual(result['read_handoff']['retained_result'],None,result['read_handoff'])
                    self.assertEqual(result['read_handoff']['delivered_results'],len(taken))
                if short:
                    rows=[json.loads(line) for line in (root/'capture/payloads.jsonl').read_bytes().splitlines()]
                    observed=Counter((kind,fp['length'],fp['sha256']) for kind,fp in taken if kind=='data')
                    saved=Counter(('data',row['raw_ref']['length'],row['raw_ref']['sha256']) for row in rows if row['kind']=='data')
                    self.assertEqual(observed,saved)
                    summary=verification=None
                    self.assertEqual(result['status'],'completed',result.get('error'))
                elif mode=='cancel':
                    verification=None
                    self.assertEqual(result['status'],'failed')
                    self.assertTrue(result['parent_cancelled'])
                    self.assertIsNotNone(result['error'])
                    # This failed terminal never claims a lossless capture.
                    # Unaccepted lease/data or pending archive tokens are explicit.
                    self.assertIn('retained_result',result['read_handoff'])
                    self.assertIn(summary['status'],('consistent_observed','inconclusive','failed'))
                else:
                    verification=verify_receive_archive(audit.root,root/'capture')
                    self.assertEqual(summary['status'],'consistent_observed',summary)
                    self.assertEqual(verification['status'],'consistent_observed',verification)
                    self.assertEqual(summary['layer_counts']['tap_get'],summary['archived_messages'])
                    self.assertEqual(result['status'],'failed' if mode in ('budget','budget_done','decode') else 'stopped',result.get('error'))
                    if mode=='timeout':self.assertGreater(wait_timeouts,0)
                    if mode in ('budget','budget_done'):self.assertIn('budget',result['error']['reason'])
                    if mode=='decode':self.assertIn('injected derivation failure',result['error']['reason'])
                receipt={'device_operations':False,'mode':mode,'default_short_path':short,'real_SDK_queues_and_guard':True,
                    'peak_concurrent_reads':peak,'read_cancellations':cancelled,'post_get_poll_timeouts':wait_timeouts,
                    'taken_messages':len(taken),'capture':result,'receive_summary':summary,'verification':verification}
                destination=HERE/('sdk-'+mode);destination.mkdir(parents=True,exist_ok=True)
                shutil.copytree(root/'capture',destination/'capture',dirs_exist_ok=True)
                if audit:shutil.copytree(audit.root,destination/'audit',dirs_exist_ok=True)
                (destination/'receipt.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
                return receipt
        return asyncio.run(run())

    def test_real_guard_post_get_poll_timeout_is_lossless(self):self.case('timeout')
    def test_user_stop_drains_existing_completed_or_pending_read_before_tail(self):self.case('stop')
    def test_decode_failure_keeps_held_SDK_read_and_original_error(self):self.case('decode')
    def test_budget_failure_keeps_held_SDK_read_and_original_budget_error(self):self.case('budget')
    def test_default_short_pipeline_uses_same_single_reader_for_stop_tail(self):self.case('short',short=True)
    def test_parent_cancel_reports_retained_or_unconfirmed_SDK_result(self):self.case('cancel')
    def test_completed_read_and_simultaneous_budget_stop_preserves_both(self):self.case('budget_done')


if __name__=='__main__':unittest.main()
