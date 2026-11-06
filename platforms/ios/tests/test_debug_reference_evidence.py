"""Retain the reference assertion and rejected prefix on the saved failure."""
import hashlib
import json
from pathlib import Path
import unittest

from perfcollectios import native_activity_decoder as native
from perfcollectios.activity_long_capture import StreamDecoder
from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap
from test_native_activity_decoder import push,op

SOURCE=Path(__file__).resolve().parents[3].joinpath('collector/output/ios/20261104_081448/ios-fps-native/source/activity-long')


class DebugReferenceTests(unittest.TestCase):
    def test_debug_assert_matches_SDK_and_failure_is_sticky(self):
        prefix=b''.join(push(bytes([i]))[0] for i in range(35))
        bad=push((70).to_bytes(2,'little'))[0]+op(0x6b,1)
        sdk=ActivityTraceTap(None);sdk._set_current_message(prefix+bad)
        with self.assertRaises(AssertionError):list(sdk._parse())
        self.assertEqual(len(sdk.stack),36)
        with native.Decoder(5137) as d:
            d.feed(prefix)
            with self.assertRaises(native.NativeError):d.feed(bad,373)
            first=d.metrics();self.assertEqual(first['error_code'],14)
            self.assertEqual((first['error_actual'],first['error_limit']),(36,70))
            with self.assertRaises(native.NativeError):d.feed(op(0x64),376)
            self.assertEqual(d.metrics(),first)

    def test_correct_debug_consumes_marker_without_changing_stack(self):
        blob=push(b'abc')[0]+push(b'\x01')[0]+op(0x6b,1)
        sdk=ActivityTraceTap(None);sdk._set_current_message(blob);list(sdk._parse())
        self.assertEqual(len(sdk.stack),1)
        with native.Decoder(5137) as d:
            d.feed(blob);d.finish();self.assertEqual(d.metrics()['error_code'],0)

    def test_saved_original_fails_at_exact_reference_and_retains_through_376(self):
        confirmed=0;failure=None;seqs=[];events=[]
        with StreamDecoder(5137,events.append) as d,(SOURCE/'payloads.bin').open('rb') as raw,(SOURCE/'payloads.jsonl').open('rb') as index:
            for line in index:
                row=json.loads(line)
                if row['kind']!='data':continue
                ref=row['raw_ref'];self.assertEqual(ref['offset'],confirmed)
                payload=raw.read(ref['length']);confirmed+=len(payload);seqs.append(row['seq'])
                self.assertEqual(hashlib.sha256(payload).hexdigest(),ref['sha256'])
                try:d.feed(payload,row['seq'])
                except native.NativeError:
                    if failure is None:
                        failure=d.metrics()
                        self.assertEqual((row['seq'],failure['opcode_offset']),(373,4))
                    else:self.assertEqual(d.metrics(),failure)
            self.assertEqual(len(seqs),186);self.assertEqual(seqs[-1],376)
            self.assertEqual(confirmed,17525584)
            self.assertEqual((failure['error_code'],failure['error_actual'],failure['error_limit']),(14,4959,4993))
            self.assertEqual(failure['selected_rows'],0);self.assertEqual(events,[])


if __name__=='__main__':unittest.main()
