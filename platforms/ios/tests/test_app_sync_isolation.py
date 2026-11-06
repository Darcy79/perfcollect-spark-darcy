"""One-variable wire control: idle Activity, same allocated channels/profile."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from perfcollectios import app_sync_diagnostic as sync, activity_frame_probe as probe
from test_app_sync_startup import DynamicDvt
from test_app_sync_diagnostic import synthetic_two_pid_stream, config
from test_activity_stop_tail import guarded_sdk

HERE = Path('docs-local/ios-wechat-profile-audit-20261103')


class IsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.blob=synthetic_two_pid_stream()

    def scenario(self, fail_memory=False):
        async def execute():
            with guarded_sdk() as (_,budget), tempfile.TemporaryDirectory() as temp:
                root=Path(temp);dvt=DynamicDvt(self.blob)
                if fail_memory:
                    async def fail_after_ack(code):
                        dvt.wire(code,{'k':0,'tv':65536})
                        await asyncio.sleep(.005)
                        dvt.dtx._reader.feed_eof()
                    dvt.memory_on=fail_after_ack
                points=[]
                try:
                    found=await sync.discover_owned(dvt,root/'discovery',app_id='com.synthetic.xin',selected_pids=[4255])
                    ac=config(root/'sync');ac.pop('synthetic')
                    with patch.object(probe,'_open_real_provider',side_effect=AssertionError('no phone')):
                        result=await sync.run_owned(dvt,ac,candidates=found['candidates'],emit=lambda p:points.append(p) or True,
                            startup_plan='channels_before_start',activate_activity=False)
                    self.assertEqual([c for c,n in dvt.allocated if n.endswith('activitytracetap')],[5])
                    self.assertEqual([c for c,n in dvt.allocated if n.endswith('sysmontap')],[4])
                    self.assertNotIn(5,dvt.configs)
                    self.assertNotIn((5,'start'),dvt.requests)
                    self.assertIn((4,'start'),dvt.requests)
                    self.assertEqual(dvt.configs[4]['procAttrs'],['pid','physFootprint','uniqueID','startAbsTime'])
                    self.assertEqual(dvt.configs[4]['sysAttrs'],[])
                    self.assertEqual(result['frames']['ACKed_points'],0)
                    self.assertFalse(result['frames']['metric_requested'])
                    self.assertEqual(result['isolation_control']['unexpected_native_activity_events'],0)
                    self.assertFalse(result['isolation_control']['full_FPS_acceptance'])
                    if fail_memory:
                        self.assertEqual(result['memory']['ACKed_points'],0)
                        self.assertEqual(result['startup_audit']['reader_error']['type'],'IncompleteReadError')
                        self.assertEqual(result['status'],'failed')
                    else:
                        self.assertEqual(result['memory']['ACKed_points'],2)
                        self.assertEqual(result['isolation_control']['outcome'],'sysmon_value_observed')
                    self.assertIn('host_received_perf_counter_ns',result['memory']['startup_control'])
                    self.assertNotIn('_process_message',dvt.dtx.__dict__)
                    self.assertNotIn('_normalize_reader_exception',dvt.dtx.__dict__)
                    (HERE/('isolation-EOF.json' if fail_memory else 'isolation-success.json')).write_text(
                        json.dumps({'device_operations':False,'injected_EOF':fail_memory,'requests':dvt.requests,
                            'configs':dvt.configs,'result':result,'wire_budget':budget.snapshot()},ensure_ascii=False,indent=2),encoding='utf-8')
                finally:await dvt.close()
        asyncio.run(execute())

    def test_idle_channel_control_preserves_memory_and_omits_only_Activity_config_start(self):self.scenario()
    def test_Sysmon_ack_then_EOF_remains_failure_with_idle_Activity(self):self.scenario(True)


if __name__=='__main__':unittest.main()
