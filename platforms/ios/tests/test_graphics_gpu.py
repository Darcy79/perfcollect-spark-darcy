import math
import unittest
from perfcollectios.graphics_gpu import utilization_metrics
from perfcollectios.graphics_source import graphics_observation

class GPUInterpretationTests(unittest.TestCase):
    def test_zero_percent_and_invalid_values_keep_native_evidence_without_guessing(self):
        for value,expected in ((0,0),(1,1),(.5,.5),(100,100),(101,None),(-1,None),(True,None),(None,None),(float('nan'),None)):
            raw=graphics_observation({"Device Utilization %":value},0,1,{"ref":1},warmup=False)
            candidate=raw["metrics"]
            result=utilization_metrics(candidate,synthetic=False,source_version="pymobiledevice3/11.32.0")
            with self.subTest(value=value):
                metric=result["gpu.device_utilization"]
                self.assertEqual(metric["value"],expected)
                self.assertEqual(metric["semantic_status"],"source_defined_unverified")
                self.assertEqual(metric["scope"],"device")
                self.assertEqual(result["gpu.tiler_utilization"]["availability"],"unsupported")

if __name__=="__main__": unittest.main()
