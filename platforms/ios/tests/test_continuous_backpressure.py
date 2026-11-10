"""Finite burst/consumer stalls through the pinned SDK and durable segments."""
import asyncio
import time
import unittest
from unittest.mock import patch
from perfcollectios import activity_frame_probe as probe
from perfcollectios.activity_stages import StageTimings
from perfcollectios.continuous_storage import SourceArchive
from perfcollectios.continuous_sources import TapSource
import test_continuous_sdk as sdk_tests

class BackpressureTests(unittest.TestCase):
    def scenario(self,delay,*,legacy_gate=False,rotate=False):
        original_append=SourceArchive.append_native
        original_init=TapSource.__init__
        original_request=sdk_tests.request
        delayed=False
        rotated=False
        async def burst(dvt,code):
            from test_native_activity_realtime import notice
            dvt.wire(code,notice({'mach_continuous':1000000000000,'since1970':1793676135.,'numerator':125,'denominator':3}))
            await asyncio.sleep(.02)
            for i in range(6):
                for blob in dvt.data.packet(i):dvt.wire(code,blob,data=True)
        def append(source,kind,payload,observed,**kwargs):
            nonlocal delayed,rotated
            if source.source=='app_frames' and kind=='data':
                if not delayed:
                    delayed=True
                    time.sleep(delay)
                if rotate and not rotated and source.confirmed_seq>=5:
                    source.started=observed-185_000_000_000
                    rotated=True
            return original_append(source,kind,payload,observed,**kwargs)
        def init(adapter,*args,**kwargs):
            if legacy_gate:kwargs['read_gate_wait_s']=.25
            return original_init(adapter,*args,**kwargs)
        def request():
            value=original_request()
            value['continuous']['storage'].update(segment_max_messages=1000000,segment_target_duration_s=60)
            return value
        with patch.object(sdk_tests.MultiDvt,'frames_on',burst),patch.object(SourceArchive,'append_native',append), \
             patch.object(TapSource,'__init__',init),patch.object(sdk_tests,'request',request):
            result,points,_=sdk_tests.MultiSDKTests().run_case(stop_after=4,duration_s=5)
        return result,points,rotated

    def test_burst_and_350ms_consumer_stall_preserve_all_confirmed_points(self):
        result,points,_=self.scenario(.35)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(result['sources']['app_frames']['source_observations'],6)
        for state in result['sources'].values():
            self.assertEqual(state['source_messages_archived'],state['source_messages_fully_derived'])

    def test_same_burst_exceeds_legacy_250ms_gate(self):
        result,points,_=self.scenario(.35,legacy_gate=True)
        self.assertEqual(result['status'],'failed')
        error=result['sources']['app_frames']['termination']['source_error']
        self.assertEqual(error['code'],'source_backpressure_timeout')
        self.assertEqual(error['backpressure_diagnostic']['wait_limit_s'],.25)
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))

    def test_sustained_consumer_stall_still_fails_with_pipeline_diagnostic(self):
        result,points,_=self.scenario(2.3)
        self.assertEqual(result['status'],'failed')
        error=result['sources']['app_frames']['termination']['source_error']
        self.assertEqual(error['code'],'source_backpressure_timeout')
        detail=error['backpressure_diagnostic']
        self.assertEqual(detail['wait_limit_s'],2)
        self.assertTrue(detail['pipeline']['raw_job_active'])
        self.assertIn('app_frames.raw',detail['pipeline']['active_stage_workers'])
        self.assertIsNotNone(detail['pipeline']['raw_pending_host_perf_ns'])
        self.assertEqual(error['owned_queue_snapshot']['channel_actual_maxsize'],2)
        self.assertEqual(error['owned_queue_snapshot']['tap_actual_maxsize'],2)
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(result['tail_integrity']['status'],'unknown')

    def test_burst_crosses_simulated_185_second_segment_boundary(self):
        result,points,rotated=self.scenario(.35,rotate=True)
        self.assertTrue(rotated)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertGreaterEqual(result['sources']['app_frames']['raw_sealed'],2)
        self.assertGreaterEqual(result['sources']['app_frames']['derived_sealed'],2)
        self.assertEqual(result['sources']['app_frames']['source_observations'],6)
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')

    def test_recent_slow_spans_survive_old_diagnostic_saturation(self):
        timings=StageTimings()
        for i in range(100):timings.observe('synthetic',60_000_000,seq=i,start=180_000_000_000+i)
        snapshot=timings.snapshot()
        self.assertEqual(len(snapshot['first_slow_spans']),64)
        self.assertEqual([s['seq'] for s in snapshot['recent_slow_spans']],list(range(84,100)))

    def test_read_gate_rejects_unbounded_wait(self):
        for value in (0,-1,6,float('inf'),float('nan'),True):
            with self.subTest(value=value),self.assertRaises(ValueError):
                probe._make_sdk_session(None,probe.Limits(),read_gate_wait_s=value)

if __name__=='__main__':unittest.main()
