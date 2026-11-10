"""Metadata projected only from already observed Lockdown values."""
import copy
import unittest
from perfcollectios.projection import device_info
from fake_dvt_sdk import FakeDvtSDK
import test_production_dvt as production_tests

class DeviceMetadataTests(unittest.TestCase):
    def test_raw_chip_and_dimensions_keep_source_without_scale_conversion(self):
        values={'HardwarePlatform':' t-synthetic ', 'ScreenWidth':1234,'ScreenHeight':2345,'ScreenScaleFactor':3}
        before=copy.deepcopy(values)
        result=device_info('synthetic',values,'USB')
        self.assertEqual(result['cpu_hardware'],'t-synthetic')
        self.assertEqual(result['screen_resolution'],'1234×2345')
        self.assertIsNone(result['ram_total_bytes'])
        self.assertEqual(result['fields']['cpu_hardware']['source'],'lockdown.HardwarePlatform')
        self.assertEqual(values,before)
        self.assertEqual(result['transport'],'usb')

    def test_existing_domain_snapshot_dimensions(self):
        result=device_info('synthetic',{'com.apple.mobile.iTunes':{'ScreenWidth':1000,'ScreenHeight':2000}},'Network')
        self.assertEqual(result['screen_resolution'],'1000×2000')
        self.assertIn('com.apple.mobile.iTunes',result['fields']['screen_resolution']['source'])
        self.assertEqual(result['transport'],'network')

    def test_missing_and_model_do_not_infer_hardware(self):
        result=device_info('synthetic',{'ProductType':'iPhone99,99','HardwareModel':'board99','CPUArchitecture':'arm64'},'USB')
        for field in ('ram_total_bytes','cpu_hardware','screen_resolution'):
            self.assertIsNone(result[field])
            self.assertEqual(result['fields'][field]['availability'],'unknown')
            self.assertTrue(result['fields'][field]['reason'])

    def test_disk_storage_never_becomes_ram(self):
        values={key:256*1024**3 for key in ('TotalDiskCapacity','TotalDataCapacity','TotalSystemCapacity',
            'TotalSystemAvailable','AmountDataAvailable','NonVolatileRAM','PhysicalMemory')}
        result=device_info('synthetic',values,'USB')
        self.assertIsNone(result['ram_total_bytes'])

    def test_malformed_optional_fields_stay_empty(self):
        for width,height,chip in [(True,100,' '),(1.5,100,[]),('100',100,False),(-1,100,{}),
                                  (100,None,12),(65536,100,'x'*257)]:
            with self.subTest(width=width,height=height):
                result=device_info('synthetic',{'ScreenWidth':width,'ScreenHeight':height,'HardwarePlatform':chip},'USB')
                self.assertIsNone(result['screen_resolution'])
                self.assertIsNone(result['cpu_hardware'])

    def test_preflight_optional_metadata_adds_no_sdk_calls(self):
        harness=production_tests.ProductionAPITests()
        plain=FakeDvtSDK()
        harness.run_api(plain,operation='dvt_preflight')
        populated=FakeDvtSDK()
        populated.client.all_values.update(HardwarePlatform='t-synthetic',ScreenWidth=1000,ScreenHeight=2000)
        result=harness.run_api(populated,operation='dvt_preflight')
        self.assertEqual(populated.calls,plain.calls)
        device=result['readiness']['device']
        self.assertEqual(device['cpu_hardware'],'t-synthetic')
        self.assertEqual(device['screen_resolution'],'1000×2000')
        self.assertIsNone(device['ram_total_bytes'])

if __name__=='__main__':unittest.main()
