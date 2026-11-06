import asyncio
import json
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from perfcollectios import activity_long_capture as long, activity_frame_probe as probe
from test_activity_stop_tail import guarded_sdk
from long_activity_fixture import ContinuousData,LongDvt,configuration,binding

HERE=Path('docs-local/ios-long-180s-20261103')


class LongTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.data=ContinuousData()

    def run_case(self,*,count=3,interval=.6,no_frames=False,disconnect_at=None,receiver=None,target=None,io_failure=False,keep_open=False):
        async def execute():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as temp:
                stop=asyncio.Event();dvt=LongDvt(self.data,count=count,interval=interval,stop=None if keep_open else stop,no_frames=no_frames,disconnect_at=disconnect_at)
                sdk=types.SimpleNamespace(budget=budget);points=[]
                session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False)
                try:
                    with patch.object(probe,'_open_real_provider',side_effect=AssertionError('no phone')):
                        if io_failure:
                            with patch.object(long.LongOutput,'archive',side_effect=OSError('injected disk failure')):
                                result=await long.run_long_180s_owned(dvt,sdk,configuration(Path(temp)/'capture'),emit=lambda p:True,validate_target=binding,stop_event=stop,_session=session)
                        else:
                            result=await long.run_long_180s_owned(dvt,sdk,configuration(Path(temp)/'capture'),emit=receiver or (lambda p:points.append(p) or True),validate_target=target or binding,stop_event=stop,_session=session)
                    return result,points
                finally:await dvt.close()
        return asyncio.run(execute())

    def test_real_SDK_short_stop_preserves_windows_parameters_and_cancel_reply(self):
        result,points=self.run_case()
        self.assertEqual(result['status'],'stopped',result)
        self.assertEqual(len(points),3)
        self.assertEqual(result['durability']['argument_matches'],3*54)
        self.assertEqual(result['parameter_coverage'],'complete')
        self.assertEqual(result['durability']['protocol_resets'],0)
        self.assertEqual(result['source_termination']['integrity']['status'],'local_cancel_reply_and_queues_drained')
        self.assertLessEqual(result['peak_ingress_messages'],2)
        (HERE/'short-SDK-receipt.json').write_text(json.dumps(result,indent=2),encoding='utf-8')

    def test_no_frames_is_alive_source_and_missing_metric_not_zero(self):
        result,points=self.run_case(no_frames=True)
        self.assertEqual(result['status'],'stopped',result)
        self.assertTrue(result['source_activity_observed']);self.assertEqual(points,[])
        self.assertIsNone(result['durability']['last_metric_host_ns'])
        self.assertEqual(result['durability']['available_ACKed_windows'],0)

    def test_disconnect_keeps_prefix_and_original_reader_error(self):
        # Establish one valid prefix before the chosen disconnect; source-load
        # rejection has a separate explicit overload test below.
        result,points=self.run_case(count=3,interval=1.,disconnect_at=1)
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['error']['type'],'IncompleteReadError')
        self.assertGreaterEqual(result['durability']['confirmed_source_messages'],1)

    def test_receiver_rejection_keeps_committed_window_without_ACK(self):
        result,_=self.run_case(receiver=lambda p:False)
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['durability']['confirmed_windows'],1)
        self.assertEqual(result['durability']['ACKed_selected_windows'],0)

    def test_disk_failure_does_not_claim_source_confirmation(self):
        result,_=self.run_case(io_failure=True)
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['durability']['confirmed_source_messages'],0)

    def test_PID_change_before_start_is_not_reselected(self):
        async def changed():return {'pid':999,'instance_key':'changed'}
        result,_=self.run_case(target=changed)
        self.assertEqual(result['status'],'failed');self.assertEqual(result['capture_status'],'not_started')

    def test_instance_change_during_capture_stops_without_reselection(self):
        calls=0
        async def changed():
            nonlocal calls
            calls+=1
            value=await binding()
            if calls>=3:value['instance_key']='reused-PID'
            return value
        # Keep the real SDK connection open after one complete frame. This
        # deterministically reaches the 5s identity check without conflating
        # this fault with sustained-source IO backpressure.
        result,points=self.run_case(count=1,interval=1.,target=changed,keep_open=True)
        (HERE/'instance-change-receipt.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['error']['stage'],'target_binding')
        self.assertGreater(len(points),0)
        self.assertEqual({p['pid'] for p in points},{3040})
        self.assertEqual(len(points),1)

    def test_slow_ACK_does_not_block_raw_persistence(self):
        def slow(point):time.sleep(.4);return True
        result,_=self.run_case(count=6,interval=.1,receiver=slow)
        self.assertEqual(result['status'],'stopped',result)
        self.assertEqual(result['durability']['ACKed_selected_windows'],6)
        self.assertEqual(result['durability']['last_fully_decoded_seq'],result['received_messages'])
        self.assertLessEqual(result['peak_ingress_messages'],2)
        self.assertGreater(result['durability']['confirmed_source_messages'],0)

    def test_long_wire_quota_is_instance_only_and_progress_still_bounded(self):
        from perfcollectios.dtx_budget import BudgetState
        a=BudgetState();b=BudgetState();long.configure_long_wire_budget(types.SimpleNamespace(budget=a))
        for _ in range(129):a.charge(1024**2);a.mark_durable_progress()
        self.assertGreater(a.wire_bytes,128*1024**2);self.assertEqual(b.wire_bytes,0)
        with self.assertRaises(Exception):a.charge(9*1024**2)

    def test_task_cancel_during_IO_does_not_free_running_decoder(self):
        import threading
        async def run():
            entered=threading.Event();release=threading.Event();closed=[];holders=[]
            consume=long.LongOutput.consume;close=long.LongOutput.close
            def blocked(owner,*args):
                holders.append(owner);entered.set();release.wait(3)
                return consume(owner,*args)
            def observed_close(owner):closed.append(True);return close(owner)
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as temp:
                dvt=LongDvt(self.data,count=1,interval=.6)
                session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False)
                root=Path(temp)/'capture'
                try:
                    with patch.object(long.LongOutput,'consume',blocked),patch.object(long.LongOutput,'close',observed_close):
                        task=asyncio.create_task(long.run_long_180s_owned(dvt,types.SimpleNamespace(budget=budget),configuration(root),
                            emit=lambda point:True,validate_target=binding,_session=session))
                        while not entered.is_set():await asyncio.sleep(.01)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):await task
                        report=json.loads((root/'manifest.json').read_bytes())
                        self.assertTrue(report['unsettled_io_requires_parent_reap'])
                        self.assertEqual(closed,[])
                finally:
                    release.set();await asyncio.sleep(.1)
                    await dvt.close()
                    # Test owner waits for its known bounded executor operation,
                    # then frees it; production must reap an unresponsive worker.
                    for owner in holders:close(owner)
        asyncio.run(run())


if __name__=='__main__':unittest.main()
