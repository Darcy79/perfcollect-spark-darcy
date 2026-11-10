import asyncio
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import AsyncMock,patch

spec=importlib.util.spec_from_file_location('device_hardware_probe_tool',Path(__file__).resolve().parents[1]/'tools/probe_device_hardware.py')
probe=importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

class HardwareProbeTests(unittest.TestCase):
    def test_description_never_opens_a_worker_or_device(self):
        out=io.StringIO()
        with redirect_stdout(out),patch.object(probe.subprocess,'run',side_effect=AssertionError('device worker')):
            self.assertEqual(probe.main([]),0)
        self.assertEqual(json.loads(out.getvalue())['device_calls'],0)

    def test_two_read_only_metadata_calls_once_with_original_types(self):
        async def run():
            info=types.SimpleNamespace(system_information=AsyncMock(return_value={'deviceName':'PRIVATE','pageSize':16384}),
                hardware_information=AsyncMock(return_value={'physicalMemoryInBytes':8*1024**3}))
            async def guard(coro):return await coro
            rows=await probe.read_owned(info,guard)
            self.assertEqual([row['selector'] for row in rows],['systemInformation','hardwareInformation'])
            info.system_information.assert_awaited_once()
            info.hardware_information.assert_awaited_once()
            self.assertNotIn('PRIVATE',json.dumps([{k:v for k,v in row.items() if k!='raw_sdk_decoded'} for row in rows]))
            self.assertEqual(rows[1]['memory_candidate_fields'],['physicalMemoryInBytes'])
        asyncio.run(run())

    def test_timeout_keeps_first_reply_and_never_retries(self):
        async def run():
            async def slow():await asyncio.sleep(1)
            info=types.SimpleNamespace(system_information=AsyncMock(return_value={'OSVersion':'synthetic'}),hardware_information=AsyncMock(side_effect=slow))
            async def guard(coro):return await coro
            rows=[]
            with self.assertRaises(TimeoutError):await probe.read_owned(info,guard,timeout=.01,queries=rows)
            self.assertEqual(len(rows),1)
            info.hardware_information.assert_awaited_once()
        asyncio.run(run())

    def test_parent_hard_timeout_produces_no_ram_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=io.StringIO()
            with redirect_stdout(out),patch.object(probe.subprocess,'run',side_effect=subprocess.TimeoutExpired('synthetic',30)) as run:
                result=probe.main(['--execute','--device-id','SYNTHETIC','--output',str(Path(tmp)/'fresh')])
            self.assertEqual(result,2)
            self.assertEqual(run.call_args.kwargs['timeout'],30)
            self.assertIsNone(json.loads(out.getvalue())['ram_total_bytes'])

if __name__=='__main__':unittest.main()
