import asyncio
import json
import math
from pathlib import Path
import tempfile
import types
import unittest
from perfcollectios.continuous_codec import encode,decode
from perfcollectios.continuous_capture import configure_wire
from perfcollectios.continuous_sources import TapSource
from perfcollectios.continuous_projection import Projector,Binding
from perfcollectios.continuous_storage import Archive
from test_continuous_storage import request,target
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from test_native_activity_decoder import op


class BoundaryTests(unittest.TestCase):
    def test_nonfinite_native_CPU_does_not_hide_valid_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());source=archive.sources['sysmon']
            projector=Projector(source,Binding(target()),process_attrs=['pid','uniqueID','cpuUsage','physFootprint'])
            try:
                packet={'Processes':{3040:[3040,99,float('nan'),1234]}}
                source.append_native('plist',None,100,encoded_payload=encode(packet));source.finish_raw()
                projector.process(source.read_next());projector.finish()
                sample=json.loads((source.directory(source.reader_segment)/'projections.jsonl').read_bytes())['sample']
                self.assertIsNone(sample['metrics']['cpu.process_percent_of_core']['value'])
                self.assertEqual(sample['metrics']['memory.phys_footprint_bytes']['value'],1234)
                self.assertTrue(math.isnan(decode(encode(float('nan')))))
            finally:source.close_files();archive.close()

    def test_graphics_control_is_retained_without_fabricated_metric_update(self):
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());source=archive.sources['graphics'];projector=Projector(source,Binding(target()))
            try:
                for packet in ({'k':0},{'k':1024},{'CoreAnimationFramesPerSecond':60,'Device Utilization %':30}):
                    source.append_native('plist',None,100,encoded_payload=encode(packet));projector.process(source.read_next())
                source.finish_raw();projector.finish()
                self.assertEqual(source.confirmed_seq,3);self.assertEqual(source.observations,1)
                sample=json.loads((source.directory(source.reader_segment)/'projections.jsonl').read_bytes())['sample']
                self.assertIsNone(sample['metrics']['fps']['value'])
                self.assertEqual(sample['metrics']['gpu.device_utilization']['value'],30)
            finally:source.close_files();archive.close()

    def test_real_SDK_fragmented_message_exceeds_old_default_256KiB(self):
        async def run():
            with guarded_sdk() as (_,budget):
                configure_wire(types.SimpleNamespace(budget=budget),request()['continuous']);blob=op(5)*(180*1024)
                class LargeDvt(DynamicDvt):
                    async def frames_on(owner,code):
                        from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
                        from pymobiledevice3.dtx.fragment import DTXFragment
                        message=DTXMessage(type=DTXMessageType.DATA,identifier=123456,channel_code=-code)
                        message.payload_data=memoryview(blob);raw=b''.join(message.chunks())
                        chunks=[raw[i:i+96*1024] for i in range(0,len(raw),96*1024)];count=len(chunks)+1
                        owner.dtx._reader.feed_data(b''.join(DTXFragment(index=0,count=count,data_size=len(raw),
                            identifier=123456,channel_code=-code).chunks()))
                        for index,chunk in enumerate(chunks,1):
                            owner.dtx._reader.feed_data(b''.join(DTXFragment(index=index,count=count,data_size=len(chunk),
                                identifier=123456,channel_code=-code,payload=memoryview(chunk)).chunks()))
                dvt=LargeDvt(b'');source=TapSource(dvt,'app_frames')
                try:
                    await source.start();kind,payload,stamp=await asyncio.wait_for(source.read(),2)
                    self.assertEqual(kind,'data');self.assertEqual(payload,blob)
                    self.assertGreater(len(payload),256*1024);self.assertEqual(budget.capacity.message,1024**2)
                    closing=asyncio.create_task(source.stop_receiving())
                    while not closing.done():
                        try:await asyncio.wait_for(source.read(),.02)
                        except (TimeoutError,EOFError):pass
                        except Exception as exc:
                            if type(exc).__name__!='QueueShutDown':raise
                    await closing
                finally:source.cleanup();await dvt.close()
        asyncio.run(run())


if __name__=='__main__':unittest.main()
