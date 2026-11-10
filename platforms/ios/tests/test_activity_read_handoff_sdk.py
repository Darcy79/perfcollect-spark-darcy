"""Pinned SDK queue handoff for the independent short Activity probe."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from perfcollectios import activity_frame_probe as probe
from perfcollectios.receive_audit import fingerprint
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from long_activity_fixture import configuration
from test_native_activity_decoder import op


class SDKReadHandoffTests(unittest.TestCase):
    def test_short_pipeline_uses_one_reader_to_drain_stop_tail(self):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as temp:
                root=Path(temp)/'capture'
                stop=asyncio.Event()
                received=asyncio.Event()
                release=asyncio.Event()
                taken=[]
                active=peak=0

                class RaceDvt(DynamicDvt):
                    async def frames_on(owner,code):
                        owner.wire(code,{'k':0})
                        owner.wire(code,op(5)*50652,data=True)

                dvt=RaceDvt(b'')
                session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False)
                read=session.read
                close=session.stop_receiving
                original_wait=asyncio.wait

                async def take():
                    item=await read()
                    taken.append((item[0],fingerprint(*item)))
                    return item

                async def controlled_wait(tasks,*args,**kwargs):
                    result=await original_wait(tasks,*args,**kwargs)
                    for task in tasks:
                        if (getattr(getattr(task,'get_coro',lambda:None)(),'__qualname__','')==take.__qualname__
                                and task.done() and not task.cancelled() and task.exception() is None
                                and task.result()[0]=='data' and not received.is_set()):
                            received.set()
                            await release.wait()
                    return result

                async def proxy():
                    nonlocal active,peak
                    active+=1
                    peak=max(peak,active)
                    try:
                        return await budget.guard(take())
                    finally:
                        active-=1

                async def stopping():
                    release.set()
                    return await close()

                async def control():
                    await received.wait()
                    stop.set()

                session.read=proxy
                session.stop_receiving=stopping
                controller=asyncio.create_task(control())
                try:
                    config={**configuration(root),'limits':{'duration_s':.08},'derivation_backend':'native-frames-v1'}
                    config.pop('profile')
                    with patch.object(asyncio,'wait',controlled_wait):
                        result=await probe.run_capture(config,emit=lambda p:True,stop_event=stop,
                                                       session_factory=lambda provider,limits:session)
                finally:
                    release.set()
                    controller.cancel()
                    await asyncio.gather(controller,return_exceptions=True)
                    await dvt.close()

                self.assertTrue(received.is_set())
                self.assertEqual(peak,1)
                self.assertEqual(result['status'],'completed',result.get('error'))
                self.assertIsNone(result['read_handoff']['retained_result'])
                self.assertEqual(result['read_handoff']['delivered_results'],len(taken))
                rows=[json.loads(line) for line in (root/'payloads.jsonl').read_bytes().splitlines()]
                observed=Counter((kind,fp['length'],fp['sha256']) for kind,fp in taken if kind=='data')
                saved=Counter(('data',row['raw_ref']['length'],row['raw_ref']['sha256'])
                              for row in rows if row['kind']=='data')
                self.assertEqual(observed,saved)
        asyncio.run(run())
