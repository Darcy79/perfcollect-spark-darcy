"""Bounded stage split, error precedence and instance-only SDK metadata decode."""
import asyncio
import gc
from pathlib import Path
import tempfile
import threading
import time
import types
import unittest
import warnings
from unittest.mock import patch

from perfcollectios import activity_long_capture as long,activity_frame_probe as probe,ios_target_preparation as prep
from perfcollectios.activity_stages import StageWorker,StageTimings
import test_activity_long_capture as long_tests
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt


class StageTests(unittest.TestCase):
    def test_real_metadata_channel_offloads_decode_and_keeps_instance_validation(self):
        async def run():
            with guarded_sdk():
                dvt=DynamicDvt(b'');timings=StageTimings();worker=StageWorker('metadata',timings,2)
                now=time.monotonic_ns()
                validator=prep.OwnedSelectionValidator(dvt,{'pid':3040,'name':'synthetic-WeChat','path':'/synthetic/WeChat',
                    'prepared_monotonic_ns':now,'expires_monotonic_ns':now+30_000_000_000})
                validator.set_stage_worker(worker,timings)
                try:
                    first=await validator();channel=validator.info.service._channel
                    self.assertIn('_unwrap_reply',channel.__dict__)
                    self.assertEqual(first['pid'],3040)
                    self.assertEqual((await validator())['instance_key'],first['instance_key'])
                    validator.selection['path']='/changed'
                    with self.assertRaisesRegex(ValueError,'instance changed'):await validator()
                    self.assertEqual(timings.snapshot()['stages']['metadata.job']['count'],3)
                    await validator.close();self.assertIsNone(validator.reply_hook)
                finally:worker.close();await dvt.close()
        asyncio.run(run())

    def test_metadata_original_SDK_reply_error_is_preserved(self):
        async def run():
            from pymobiledevice3.dtx.channel import DTXChannel
            from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
            from pymobiledevice3.dtx.exceptions import DTXProtocolError
            message=DTXMessage(type=DTXMessageType.ERROR);message.payload='not NSError'
            async def reply(msg_id):return message
            channel=types.SimpleNamespace(code=9,_connection=types.SimpleNamespace(_wait_for_reply=reply))
            channel._unwrap_reply=types.MethodType(DTXChannel._unwrap_reply,channel)
            validator=prep.OwnedSelectionValidator.__new__(prep.OwnedSelectionValidator)
            worker=StageWorker('metadata',StageTimings());validator.stage_worker=worker;validator.reply_hook=None
            validator.info=types.SimpleNamespace(service=types.SimpleNamespace(_channel=channel))
            validator._offload_reply_decode()
            try:
                with self.assertRaises(DTXProtocolError):await channel._unwrap_reply(42,'test')
            finally:worker.close()
        asyncio.run(run())

    def test_unsettled_worker_rejects_second_job(self):
        async def run():
            entered=threading.Event();release=threading.Event();worker=StageWorker('test',StageTimings(),.02)
            def blocked():entered.set();release.wait(1)
            try:
                with self.assertRaisesRegex(RuntimeError,'deadline'):await worker.run(blocked)
                self.assertTrue(worker.unsettled)
                with self.assertRaisesRegex(RuntimeError,'unsettled'):await worker.run(lambda:None)
            finally:
                release.set();await asyncio.sleep(.05);worker.close()
        asyncio.run(run())

    def test_raw_disk_stall_still_hits_existing_finite_gate(self):
        long_tests.LongTests.setUpClass();helper=long_tests.LongTests();original=long.LongOutput.archive
        def slow(owner,*args):time.sleep(.35);return original(owner,*args)
        with warnings.catch_warnings(record=True) as observed:
            warnings.simplefilter('always',RuntimeWarning)
            with patch.object(long.LongOutput,'archive',slow):result,_=helper.run_case(count=5,interval=.01)
            gc.collect()
        self.assertEqual(result['status'],'failed')
        self.assertLessEqual(result['peak_ingress_messages'],2)
        self.assertFalse(any('never awaited' in str(item.message) for item in observed))

    def test_receiver_error_is_not_overwritten_by_later_source_close_error(self):
        long_tests.LongTests.setUpClass();helper=long_tests.LongTests()
        def rejected(point):raise ValueError('first ACK rejection')
        factory=probe._make_sdk_session
        def session_with_close_fault(*args,**kwargs):
            session=factory(*args,**kwargs);cleanup=session.cleanup_observers
            def close_fault():
                session.observe_source_error(ValueError('later source cleanup'),origin='source_close')
                cleanup()
            session.cleanup_observers=close_fault
            return session
        with patch.object(probe,'_make_sdk_session',session_with_close_fault):
            result,_=helper.run_case(count=5,interval=.15,receiver=rejected)
        self.assertEqual(result['error']['stage'],'derive_or_ACK')
        self.assertIn('first ACK rejection',result['error']['reason'])
        self.assertEqual(result['durability']['ACKed_selected_windows'],0)
        self.assertEqual(result['durability']['confirmed_windows'],1)
        self.assertIn('later source cleanup',result['secondary_source_error']['reason'])


if __name__=='__main__':unittest.main()
