import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from perfcollectios.device_ram import dram_size,prepare_ram
from perfcollectios.pmd_api import perform_operation
from test_pmd_transport import FakeSDK,SERIAL

class RamTests(unittest.TestCase):
    def test_known_dram_property_native_encodings_and_source(self):
        for raw in ((8*1024**3).to_bytes(8,'little'),8*1024**3):
            result=dram_size({'dram-size':raw})
            self.assertEqual(result['value'],8*1024**3)
            self.assertEqual(result['unit'],'bytes')
            self.assertIn('/chosen.dram-size',result['source'])
        self.assertEqual(dram_size({'name':'chosen','properties':{'dram-size':(6*1024**3).to_bytes(8,'little')}})['value'],6*1024**3)

    def test_unknown_encodings_nodes_and_ambiguous_values_are_rejected(self):
        replies=[None,[],{'dram-size':True},{'dram-size':'8589934592'},{'dram-size':b'1234'},
                 {'dram-size':b'1234567890123456'},{'dram-size':0},{'dram-size':2**64-1},
                 {'name':'other','dram-size':8*1024**3},
                 {'name':'chosen','dram-size':1,'properties':{'dram-size':2}},
                 {'children':[{'name':'chosen','dram-size':8*1024**3}]}]
        for reply in replies:
            with self.subTest(reply=reply),self.assertRaises(ValueError):dram_size(reply)

    def test_query_runs_only_prepare_device_and_does_not_return_tree(self):
        async def run():
            sdk=FakeSDK();queries=[]
            class Service:
                async def connect(self):pass
                async def close(self):pass
                async def ioregistry(self,**kwargs):
                    queries.append(kwargs)
                    return {'dram-size':(8*1024**3).to_bytes(8,'little'),'private-device-label':'PRIVATE'}
            sdk.diagnostics=lambda client:Service()
            trust=await perform_operation({'operation':'trust_status','device_id':SERIAL},sdk)
            self.assertEqual(queries,[])
            result=await perform_operation({'operation':'prepare_device','device_id':SERIAL},sdk)
            self.assertEqual(queries,[{'plane':'IODeviceTree','name':'chosen'}])
            self.assertEqual(result['device']['ram_total_bytes'],8*1024**3)
            self.assertNotIn('PRIVATE',json.dumps(result))
            self.assertFalse(result['performance_ready'])
            self.assertNotIn('service_connect',sdk.calls)
        asyncio.run(run())

    def test_failure_keeps_preparation_available_and_closes_owned_service(self):
        async def run():
            sdk=FakeSDK();service=SimpleNamespace(connect=AsyncMock(),close=AsyncMock(),ioregistry=AsyncMock(side_effect=PermissionError()))
            sdk.diagnostics=lambda client:service
            result=await perform_operation({'operation':'prepare_device','device_id':SERIAL},sdk)
            self.assertIsNone(result['device']['ram_total_bytes'])
            self.assertTrue(result['paired'])
            service.close.assert_awaited_once()
        asyncio.run(run())

    def test_sdk_value_error_never_returns_tree_text(self):
        async def run():
            service=SimpleNamespace(connect=AsyncMock(),close=AsyncMock(),ioregistry=AsyncMock(side_effect=ValueError('PRIVATE_WHOLE_TREE')))
            result=await prepare_ram(object(),lambda client:service)
            self.assertIsNone(result['value'])
            self.assertNotIn('PRIVATE_WHOLE_TREE',json.dumps(result))
        asyncio.run(run())

    def test_timeout_is_single_read_and_closes_service(self):
        async def run():
            async def slow(**kwargs):await asyncio.sleep(1)
            service=SimpleNamespace(connect=AsyncMock(),close=AsyncMock(),ioregistry=AsyncMock(side_effect=slow))
            result=await prepare_ram(object(),lambda client:service,timeout=.01)
            self.assertIsNone(result['value']);self.assertEqual(result['query_count'],1)
            self.assertEqual(result['reason'],'TimeoutError')
            service.close.assert_awaited_once()
        asyncio.run(run())

if __name__=='__main__':unittest.main()
