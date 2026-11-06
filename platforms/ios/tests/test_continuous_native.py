import unittest
from perfcollectios.continuous_native import ContinuousDecoder,verify_artifacts
from perfcollectios.native_activity_decoder import NativeError
from long_activity_fixture import ContinuousData
from test_native_activity_decoder import op


class ContinuousNativeTests(unittest.TestCase):
    def test_input_quota_and_forbidden_reset(self):
        with ContinuousDecoder(3040,input_quota=100,selected_quota=1000000,on_row=lambda row:None) as decoder:
            decoder.feed(op(5)*40,1)
            with self.assertRaises(NativeError) as raised:decoder.feed(op(5)*11,2)
            self.assertEqual(raised.exception.evidence['error_code'],3)
            with self.assertRaises(RuntimeError):decoder.reset()

    def test_explicit_quota_validation_does_not_wrap_uint32(self):
        for value in (0,-1,True,2**32):
            with self.assertRaises(ValueError):ContinuousDecoder(3040,input_quota=1024,selected_quota=value,on_row=lambda row:None)
        for value in (0,-1,True,2**53):
            with self.assertRaises(ValueError):ContinuousDecoder(3040,input_quota=value,selected_quota=1,on_row=lambda row:None)

    def test_selected_row_limit_still_fails_strictly(self):
        data=ContinuousData()
        with ContinuousDecoder(3040,input_quota=1024**3,selected_quota=10,on_row=lambda row:None) as decoder:
            with self.assertRaises(NativeError) as raised:
                for seq,payload in enumerate(data.packet(0),1):decoder.feed(payload,seq)
            self.assertEqual(raised.exception.evidence['error_code'],11)
            self.assertEqual(decoder.metrics()['selected_rows'],10)

    def test_more_than_old_selected_row_quota_same_VM(self):
        data=ContinuousData();count=0;seq=0
        def row(value):
            nonlocal count
            count+=1
        with ContinuousDecoder(3040,input_quota=1024**3,selected_quota=1000000,on_row=row) as decoder:
            for frame in range(600):
                for payload in data.packet(frame):seq+=1;decoder.feed(payload,seq)
            decoder.finish();metrics=decoder.metrics()
            self.assertGreater(metrics['selected_rows'],32768)
            self.assertEqual(metrics['selected_rows'],count)
            self.assertEqual(metrics['error_code'],0)
            self.assertLessEqual(metrics['peak_live_bytes'],64*1024**2)

    def test_input_beyond_old_384MiB_quota_same_VM(self):
        packet=op(5)*(512*1024)
        with ContinuousDecoder(3040,input_quota=400*1024**2,selected_quota=1000000,on_row=lambda row:None) as decoder:
            for seq in range(385):decoder.feed(packet,seq+1)
            decoder.finish();metrics=decoder.metrics()
            self.assertEqual(metrics['input_bytes'],385*1024**2)
            self.assertEqual(metrics['error_code'],0)
            self.assertLessEqual(metrics['peak_live_bytes'],64*1024**2)


if __name__=='__main__':unittest.main()
