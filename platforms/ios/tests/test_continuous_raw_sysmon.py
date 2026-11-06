"""Original DATA retention and semantic compatibility at real 633-process size."""
import ctypes as ct
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from perfcollectios import continuous_codec as codec
from perfcollectios.continuous_native import ContinuousDecoder,DLL
from perfcollectios.continuous_projection import Projector,Binding
from perfcollectios.continuous_storage import Archive
from test_continuous_storage import request,target
from long_activity_fixture import ContinuousData

FIXTURE=Path(__file__).resolve().parents[1]/'fixtures/sysmon-full-633.json'


class RawSysmonTests(unittest.TestCase):
    def test_original_data_is_lossless_and_projects_same_metrics_as_legacy_snapshot(self):
        from bpylist2 import archiver
        # Decode legacy evidence into Python builtins then re-archive it. This
        # is a semantic fixture; the original phone binary was not retained.
        fixture=json.loads(FIXTURE.read_bytes());packet=codec.decode(fixture['decoded_payload'])
        self.assertEqual(len(next(row for row in packet if 'Processes' in row)['Processes']),633)
        wire=archiver.archive(packet)
        results=[]
        for snapshot in (fixture['decoded_payload'],codec.encode(wire)):
            with tempfile.TemporaryDirectory() as directory:
                archive=Archive(Path(directory)/'capture',request());source=archive.sources['sysmon']
                selected={**target(),'process_id':fixture['pid']}
                projector=Projector(source,Binding(selected),process_attrs=fixture['attributes'])
                try:
                    entry=source.append_native('data',wire,123456,encoded_payload=snapshot)
                    read=source.read_next();stored=json.loads(read['_payload'])
                    self.assertEqual(entry['native_ref']['file'],'native-packets.jsonl')
                    if type(codec.decode(snapshot)) is bytes:
                        self.assertEqual(codec.decode(stored['decoded_payload']),wire)
                    projector.process(read)
                    point=json.loads(next(source.directory(0).glob('projections.jsonl')).read_bytes())
                    results.append(point['sample'])
                    self.assertEqual(source.confirmed_seq,source.derived_seq)
                    source.finish_raw();projector.finish()
                finally:source.close_files();archive.close()
        self.assertEqual(results[0],results[1])

    def test_malformed_original_data_retained_but_never_produces_metric_or_derived_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());source=archive.sources['sysmon']
            projector=Projector(source,Binding(target()),process_attrs=['pid'])
            try:
                wire=b'not-an-archive'
                source.append_native('data',wire,1,encoded_payload=codec.encode(wire))
                entry=source.read_next()
                self.assertEqual(codec.decode(json.loads(entry['_payload'])['decoded_payload']),wire)
                with self.assertRaises(Exception):projector.process(entry)
                self.assertEqual(source.observations,0);self.assertEqual(source.derived_seq,0)
            finally:source.close_files();archive.close()

    def test_validation_retains_type_node_and_depth_limits_without_tagged_copy(self):
        for value in (object(),[[[[[1]]]]],list(range(8))):
            with patch.object(codec,'NODES',4):
                with self.assertRaises(ValueError):codec.validate_native(value)
                with self.assertRaises(ValueError):codec.encode(value)
        codec.validate_native({'k':[1,True,None,float('nan'),b'x']})

    def test_readonly_GIL_accessors_preserve_rows_and_native_feed_releases_GIL(self):
        outputs=[]
        for hold_GIL in (False,True):
            rows=[]
            decoder=ContinuousDecoder(3040,input_quota=16*1024**2,selected_quota=32768,on_row=rows.append)
            try:
                self.assertFalse(decoder.lib.ad_continuous_feed._flags_ & ct._FUNCFLAG_PYTHONAPI)
                self.assertTrue(decoder.lib.ad_get_metrics._flags_ & ct._FUNCFLAG_PYTHONAPI)
                if not hold_GIL:
                    lib=ct.CDLL(str(DLL.resolve()))
                    for name in ('ad_kind','ad_length','ad_bytes','ad_child','ad_table_name','ad_table_columns','ad_get_metrics'):
                        old=getattr(decoder.lib,name);fn=getattr(lib,name)
                        fn.argtypes=old.argtypes;fn.restype=old.restype;setattr(decoder.lib,name,fn)
                data=ContinuousData()
                for i in range(3):
                    for payload in data.packet(i):decoder.feed(payload,i+1)
                decoder.finish();outputs.append(rows)
            finally:decoder.close()
        self.assertEqual(outputs[0],outputs[1])


if __name__=='__main__':unittest.main()
