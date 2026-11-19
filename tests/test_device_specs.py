import sys
import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
import device_specs as specs

class DeviceSpecsTests(unittest.TestCase):
    def test_android_explicit_capacity_only(self):
        for raw,expected in [('8GB',8),('8192MB',8),(' 12G ',12)]:
            self.assertEqual(specs.android_ddr_ram(raw)['ram_nominal_gb'],expected)
        for raw in ['', '8', '4915MB', '8+8GB', '7.2GB', '0GB']:
            self.assertEqual(specs.android_ddr_ram(raw),{})
        from device_info import parse_device_info
        self.assertEqual(parse_device_info('__PDDEV__'*9+'8GB')['ram_nominal_gb'],8)
    def test_i4_ram_not_storage_or_ambiguous(self):
        self.assertEqual(specs.parse_i4_ram('<li>运行内存 <b>8GB</b></li><li>机身容量 256GB</li>'),8)
        self.assertIsNone(specs.parse_i4_ram('运行内存 8GB / 12GB 机身容量 256GB'))
        self.assertIsNone(specs.parse_i4_ram('机身容量 256GB'))
    def test_exact_platform_model_offline_cache(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'specs.json';p.write_text(json.dumps({'harmonyos:MODEL-A':{'ram_gb':16,'source':'https://example.test/spec'}}))
            with patch.object(specs,'CATALOG',p),patch.object(specs.urllib.request,'urlopen',side_effect=AssertionError('No network')):
                self.assertEqual(specs.nominal_ram('harmonyos','MODEL-A')['ram_nominal_gb'],16)
                self.assertEqual(specs.nominal_ram('android','MODEL-A'),{})
                self.assertEqual(specs.nominal_ram('harmonyos','MODEL'),{})
    def test_i4_fetch_then_cache(self):
        from unittest.mock import MagicMock
        response=MagicMock();response.__enter__.return_value=response
        response.geturl.return_value='https://www.i4.cn/firmware_device-iPhone99%2C99.html'
        response.read.return_value='运行内存 8GB 机身容量 256GB'.encode()
        with tempfile.TemporaryDirectory() as d,patch.object(specs,'CATALOG',Path(d)/'specs.local.json'),patch.object(specs,'_ATTEMPTED',set()),patch.object(specs.urllib.request,'urlopen',return_value=response) as fetch:
            self.assertEqual(specs.nominal_ram('ios','iPhone99,99')['ram_nominal_gb'],8)
            self.assertEqual(specs.nominal_ram('ios','iPhone99,99')['ram_nominal_gb'],8)
            self.assertEqual(fetch.call_count,1)
    def test_failure_does_not_block_or_repeat(self):
        with patch.object(specs,'CATALOG',Path('missing-fixture-spec.json')),patch.object(specs,'_ATTEMPTED',set()),patch.object(specs.urllib.request,'urlopen',side_effect=OSError('offline')) as fetch:
            self.assertEqual(specs.nominal_ram('ios','iPhone99,98'),{})
            self.assertEqual(specs.nominal_ram('ios','iPhone99,98'),{})
            self.assertEqual(fetch.call_count,1)
