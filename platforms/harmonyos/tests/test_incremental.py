from pathlib import Path
import sys
import threading
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.incremental import IncrementalRounds,IncrementalError,preview_stream
from perfcollectharmony.parser import parse_rounds
from test_session import chunk


class Source:
    def __init__(self,chunks): self.chunks=iter(chunks);self.closed=0;self.reads=0
    def __iter__(self): return self
    def __next__(self): self.reads+=1;return next(self.chunks)
    def close(self): self.closed+=1


class IncrementalTests(unittest.TestCase):
    def test_all_byte_splits_match_complete_parser_and_are_provisional(self):
        text=chunk(1000,2).replace('com.example.app','com.example.中文')
        data=text.encode('utf-8')
        for size in (1,2,3,7,127,len(data)):
            source=Source(data[i:i+size] for i in range(0,len(data),size));raw=[];items=[]
            result=preview_stream(source,raw_sink=raw.append,on_round=items.append,stop_event=threading.Event())
            self.assertEqual(data,b''.join(raw));self.assertEqual(parse_rounds(text),[r['fields'] for r in items])
            self.assertTrue(all(r['status']=='provisional' for r in items))
            self.assertEqual('preview_complete',result['status']);self.assertEqual(1,source.closed)

    def test_truncated_end_marker_never_finishes_and_always_closes(self):
        for raw in (b'order:0 fps=60\n',b'order:0 fps=60\ncommand exec finish',b''):
            source=Source([raw])
            with self.assertRaises(IncrementalError):
                preview_stream(source,raw_sink=lambda b:None,on_round=lambda r:None,stop_event=threading.Event())
            self.assertEqual(1,source.closed)

    def test_cancel_before_read_and_after_received_chunk(self):
        stop=threading.Event();stop.set();source=Source([b'x'])
        result=preview_stream(source,raw_sink=lambda b:None,on_round=lambda r:self.fail('cancel published'),stop_event=stop)
        self.assertEqual(0,source.reads);self.assertEqual(1,source.closed);self.assertEqual('cancelled',result['status'])
        stop.clear();source=Source([b'order:0 fps=60\n']);raw=[]
        def sink(data): raw.append(data);stop.set()
        result=preview_stream(source,raw_sink=sink,on_round=lambda r:self.fail('cancel published'),stop_event=stop)
        self.assertTrue(raw);self.assertEqual('cancelled',result['status']);self.assertEqual(1,source.closed)

    def test_limits_duplicate_order_utf8_and_post_finish_errors(self):
        for raw,budgets in ((b'order:0 a=1\norder:1 a=2\n',{}),
                            (b'order:0 a=1\norder:3 b=2\n',{}),
                            (b'\xff\n',{}),(b'x'*20,{'max_line_bytes':10}),
                            (b'order:0 fps=60\n',{'max_bytes':3}),
                            (b'order:0 fps=60\n',{'max_round_bytes':5}),
                            (b'order:0 a=1\ncommand exec finished!\nnoise\n',{})):
            source=Source([raw]);saved=[]
            with self.assertRaises(IncrementalError):
                preview_stream(source,raw_sink=saved.append,on_round=lambda r:None,stop_event=threading.Event(),**budgets)
            self.assertEqual([raw],saved);self.assertEqual(1,source.closed)

    def test_callback_and_source_errors_close_owned_resource(self):
        source=Source([chunk(1000,1).encode()])
        def fail(_):raise OSError('sink full')
        with self.assertRaises(OSError):preview_stream(source,raw_sink=fail,on_round=lambda r:None,stop_event=threading.Event())
        self.assertEqual(1,source.closed)
        class BrokenSource(Source):
            def __next__(self):raise OSError('transport read failed')
        source=BrokenSource([])
        with self.assertRaises(OSError):preview_stream(source,raw_sink=lambda b:None,on_round=lambda r:None,stop_event=threading.Event())
        self.assertEqual(1,source.closed)
        source=Source([chunk(1000,1).encode()])
        with self.assertRaises(OSError):preview_stream(source,raw_sink=lambda b:None,on_round=fail,stop_event=threading.Event())
        self.assertEqual(1,source.closed)

    def test_no_final_newline_and_single_round(self):
        decoder=IncrementalRounds();items=decoder.feed(b'order:0 fps=60\ncommand exec finished!')+decoder.finish()
        self.assertEqual([{'status':'provisional','fields':{'fps':'60'}}],items)
