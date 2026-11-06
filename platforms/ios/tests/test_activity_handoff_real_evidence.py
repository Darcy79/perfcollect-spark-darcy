"""Frozen real failure is incomplete input, not a body to invent or repair."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import unittest
from perfcollectios.activity_long_capture import StreamDecoder
from perfcollectios.receive_audit import fingerprint

ROOT=Path(__file__).resolve().parents[3].joinpath('collector/output/ios/20261104_093459/ios-fps-native')


class RealHandoffEvidenceTests(unittest.TestCase):
    def test_exact_one_real_tap_get_missing_and_all_archives_have_get(self):
        events=[json.loads(line) for line in (ROOT/'receive-audit/receive-events.jsonl').read_bytes().splitlines()]
        gets=[row for row in events if row['event']=='tap_get']
        observed=Counter((r['kind'],r['length'],r['sha256']) for r in gets);saved=Counter()
        with (ROOT/'source/activity-long/payloads.bin').open('rb') as raw,(ROOT/'source/activity-long/payloads.jsonl').open('rb') as index:
            count=0
            for line in index:
                row=json.loads(line);count+=1
                if row['kind']=='data':
                    ref=row['raw_ref'];self.assertEqual(raw.tell(),ref['offset']);value=raw.read(ref['length'])
                    self.assertEqual(hashlib.sha256(value).hexdigest(),ref['sha256'])
                    saved[('data',len(value),ref['sha256'])]+=1
                else:
                    fp=fingerprint('plist',row['decoded_payload']);saved[('plist',fp['length'],fp['sha256'])]+=1
        self.assertEqual((len(gets),count),(214,213));self.assertFalse(saved-observed)
        missing=observed-saved
        self.assertEqual(missing,Counter({('data',101304,'4c04545249e21bb33749309332b50a93ec76923b2416e7187e41a654825a16d2'):1}))
        self.assertEqual(next(r for r in gets if r['sha256']==next(iter(missing))[2])['message'],'m183')
        first=next(r for r in events if r['event']=='anomaly')
        self.assertEqual((first['message'],first['seq']),('m183',175))

    def test_unrecoverable_real_original_still_strictly_fails_same_debug(self):
        source=ROOT/'source/activity-long';manifest=json.loads((source/'manifest.json').read_bytes())
        failure=None
        with StreamDecoder(manifest['target_pid'],lambda row:None) as decoder,(source/'payloads.bin').open('rb') as raw,(source/'payloads.jsonl').open('rb') as index:
            for line in index:
                row=json.loads(line)
                if row['kind']!='data':continue
                ref=row['raw_ref'];raw.seek(ref['offset']);value=raw.read(ref['length'])
                self.assertEqual(hashlib.sha256(value).hexdigest(),ref['sha256'])
                if failure is not None:continue
                try:decoder.feed(value,row['seq'])
                except Exception:failure=decoder.metrics()
        self.assertIsNotNone(failure)
        self.assertEqual((failure['error_code'],failure['seq'],failure['opcode_offset'],failure['error_actual'],failure['error_limit']),(14,176,4,2035,2347))
        self.assertEqual(failure['selected_rows'],0)


if __name__=='__main__':unittest.main()
