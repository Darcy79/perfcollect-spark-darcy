import io
import unittest
from perfcollectios.continuous_native import DLL,ContinuousDecoder,verify_artifacts
from perfcollectios.native_activity_decoder import Capacity,Decoder,NativeError
from long_activity_fixture import ContinuousData
from test_native_activity_decoder import op,push


def definition(name,columns):
    return (op(0x68)*2+push(name.encode()+b'\0')[0]+
        b''.join(push(column.encode()+b'\0')[0] for column in columns)+op(0x69,len(columns))+op(1))


class ContinuousNativeTests(unittest.TestCase):
    def test_long_table_declarations_match_pinned_SDK_row_slots(self):
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap

        definitions=b''.join(definition('table'+str(slot),['value']) for slot in range(256))
        rows=push(b'left')[0]+op(2,0)+push(b'right')[0]+op(2,255)
        # Later definitions differ in both name and width. They cannot alias a
        # live slot, even through repeated SDK stack resets and split feeds.
        raw=definitions+(op(0x68)+op(0x64)+definition('surplus',['a','b'])+rows)*1024
        sdk=ActivityTraceTap.__new__(ActivityTraceTap)
        sdk.stack=[];sdk.tables=[];sdk.generation=0;sdk.background=0
        sdk._message=io.BytesIO(raw);sdk._carry=b''
        reference=[];handle_row=sdk._handle_end_row
        def record_row(word):
            table=sdk.tables[word&255]
            reference.append((table.name,table.columns,sdk.stack[-len(table.columns):]))
            return handle_row(word)
        sdk._handle_end_row=record_row
        self.assertEqual(list(sdk._parse()),[])
        self.assertEqual((len(sdk.tables),sdk.generation,len(reference)),(1280,1024,2048))
        with Decoder(selection=0,dll=DLL,capacity=Capacity(selected_rows=4096)) as decoder:
            for seq,offset in enumerate(range(0,len(raw),117),1):
                decoder.feed(raw[offset:offset+117],seq)
            decoder.finish()
            self.assertEqual([(r['table'],r['columns'],r['values']) for r in decoder.rows],reference)
            self.assertEqual(decoder.metrics()['peak_tables'],256)
            self.assertLess(decoder.metrics()['peak_nodes'],800)

    def test_surplus_validation_and_smaller_table_quota_remain_strict(self):
        simple=definition('test',['value'])
        for cap,raw,actual in (
            (1,simple*2,2),
            (256,simple*256+op(0x68)*4+op(1),1),
            (256,simple+push(b'row')[0]+op(2,1),1),
        ):
            with self.subTest(cap=cap,actual=actual),Decoder(selection=0,dll=DLL,capacity=Capacity(tables=cap)) as decoder:
                with self.assertRaises(NativeError) as raised:decoder.feed(raw,1)
                self.assertEqual(raised.exception.evidence['error_code'],6)
                self.assertEqual(raised.exception.evidence['error_actual'],actual)

    def test_target_frame_rows_are_identical_after_table_saturation(self):
        data=ContinuousData()
        def selected(extra):
            observed=[]
            with ContinuousDecoder(3040,input_quota=8*1024**2,selected_quota=1000,on_row=observed.append) as decoder:
                seq=1
                for index in range(4):
                    if index==1:decoder.feed(extra,seq)
                    seq+=1
                    for payload in data.packet(index):
                        decoder.feed(payload,seq)
                        seq+=1
                decoder.finish()
                return [(r['table'],r['columns'],r['values']) for r in observed],decoder.metrics()['peak_tables']
        baseline,_=selected(b'')
        after,peak=selected(definition('unused',['a','b'])*512)
        self.assertGreater(len(baseline),200)
        self.assertEqual(after,baseline)
        self.assertEqual(peak,256)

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
