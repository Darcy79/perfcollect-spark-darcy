import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import plistlib
import struct
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src'),str(ROOT/'tests')]
from perfcollectios.frame_trace_decode import KdebugV2Decoder,DecodeLimits,OnlineCandidateSummary,TraceDecodeError
from perfcollectios.frame_trace_messages import CoreProfileV2Stream,MessageLimits,STACKSHOT,control_kind,bounded_plist
from perfcollectios.frame_trace_source import FrameTraceSource,Limits
from test_frame_trace_decode import make_trace,record,codes,config
from tools.analyze_frame_trace import analyze_trace


def ack(status=0,notice='synthetic ACK',*,keyed=False):
    value={'status':status,'notice':notice}
    if keyed:
        from bpylist2 import archiver
        return archiver.archive(value)
    return plistlib.dumps(value,fmt=plistlib.FMT_BINARY)


def stackshot():
    return struct.pack('<IIQ',0x59A25807,0,0)+struct.pack('<IIQ',0xF19158ED,0,0)


def references(blocks):
    offset=0
    for seq,block in enumerate(blocks):
        yield {'seq':seq,'offset':offset,'length':len(block),'sha256':hashlib.sha256(block).hexdigest(),
               'host_received_monotonic_ns':100+seq}
        offset+=len(block)


def six_trace():
    return make_trace([record(0x03100000,100+i,tid=7) for i in range(6)])


def decode_messages(blocks,limits=None):
    messages=[];mapping=[]
    stream=CoreProfileV2Stream(trace_codes=codes([(0x03100000,'CA_submit')]),time_config=config(),limits=limits,
                              on_message=messages.append,on_mapping=mapping.append)
    events=[]
    for block,ref in zip(blocks,references(blocks)):
        events.extend(stream.iter_message(block,ref))
    terminal=stream.finish()
    return stream,events,terminal,messages,mapping


def assert_refs(test,events,physical):
    for event in events:
        data=b''.join(physical[p['offset']:p['offset']+p['length']] for p in event['raw']['fragments'])
        test.assertEqual(len(data),64)
        test.assertEqual(hashlib.sha256(data).hexdigest(),event['raw']['sha256'])
        test.assertEqual(event['raw']['offset_space'],'logical_kdebug_v2_not_trace_bin')


class CrossMetadata:
    def __init__(self,dvt,**kw): self.pid=kw['pid'];self.app=kw['app_id']
    async def open(self): pass
    async def close(self): pass
    async def codes(self): return '0x03100000 CA_submit\n'
    async def time_config(self): return {'numer':125,'denom':3,'mach_absolute_time':2**63+11}
    async def snapshot(self):
        return {'bundle_pid':self.pid,'processes':[{'pid':self.pid,'app_id':self.app,'name':'SyntheticApp',
                'process_instance':{'native_unique':2**63+123},'threads':None,'threads_reason':'unavailable'}]}


class CrossTap:
    def __init__(self,blocks,stop): self.blocks=list(blocks);self.stop=stop;self.index=0;self.closes=0
    async def start(self): pass
    async def read(self):
        if self.index==len(self.blocks): raise EOFError('synthetic EOF')
        block=self.blocks[self.index];self.index+=1
        return block
    async def close(self): self.closes+=1


async def cross_capture(directory,blocks,*,online=True,stop_after=None,source_limits=None):
    stop=threading.Event();tap=CrossTap(blocks,stop)
    events=[];messages=[];consumer=None
    source=FrameTraceSource(object(),directory,app_id='com.example.app',pid=42,mode='capture',
        filters=[{'class':3,'subclass':16,'reason':'Synthetic-only candidate fixture'}],review='synthetic',
        execution='synthetic',limits=source_limits or Limits(),metadata_factory=CrossMetadata,
        tap_factory=lambda *a,**kw:tap)
    def emit(ref):
        nonlocal consumer
        if online:
            if consumer is None:
                consumer=CoreProfileV2Stream(trace_codes=codes([(0x03100000,'CA_submit')]),time_config=config(),on_message=messages.append)
            with (directory/'trace.bin').open('rb') as stream:
                stream.seek(ref['offset']);block=stream.read(ref['length'])
            events.extend(consumer.iter_message(block,ref))
        if stop_after is not None and ref['seq']+1>=stop_after: stop.set()
        return {'durable':True}
    manifest=await source.run(emit,stop)
    return manifest,events,messages,tap


class MessageReassemblyTests(unittest.TestCase):
    def test_plain_and_keyed_ack_before_legal_v2_has_physical_references(self):
        raw=six_trace()
        for keyed in (False,True):
            blocks=[ack(keyed=keyed),raw[:287],raw[287:]]
            stream,events,end,logs,mapping=decode_messages(blocks)
            self.assertEqual(end['decoded_events'],6)
            self.assertEqual(logs[0]['kind'],'control_status_zero')
            self.assertEqual(events[0]['raw']['offset'],4096)
            self.assertEqual(events[0]['raw']['fragments'][0]['offset'],len(blocks[0])+4096)
            assert_refs(self,events,b''.join(blocks))
            self.assertEqual(stream.summary()['logical_kdebug_bytes'],len(raw))

    def test_arbitrary_v2_splits_and_bytewise_within_explicit_count_budget(self):
        raw=six_trace()
        cuts=set(range(0,len(raw)+1,17))|{1,2,3,4,287,288,319,4095,4096,4097,4159,4160}
        for cut in cuts:
            _,events,end,_,_=decode_messages([raw[:cut],raw[cut:]])
            self.assertEqual(end['decoded_events'],6)
            assert_refs(self,events,raw)
        _,events,end,_,_=decode_messages([bytes([b]) for b in raw],limits=MessageLimits(messages=8192))
        self.assertEqual(end['decoded_events'],6)
        self.assertEqual(len(events[0]['raw']['fragments']),64)

    def test_control_and_stackshot_between_records_and_cross_chunk_record(self):
        raw=six_trace()
        blocks=[raw[:4096+64],ack(),stackshot(),raw[4096+64:4096+64+17],raw[4096+64+17:]]
        stream,events,end,logs,mapping=decode_messages(blocks)
        self.assertEqual(end['decoded_events'],6)
        self.assertEqual(len(events[1]['raw']['fragments']),2)
        self.assertEqual(stream.summary()['classifications']['stackshot_envelope'],1)
        assert_refs(self,events,b''.join(blocks))
        self.assertTrue(all(p['chunk_seq'] not in (1,2) for e in events for p in e['raw']['fragments']))

    def test_nonzero_native_notice_exact_error_not_guessed_permission(self):
        for keyed in (False,True):
            logs=[];stream=CoreProfileV2Stream(on_message=logs.append)
            block=ack(7,'kperf is owned',keyed=keyed)
            with self.assertRaises(TraceDecodeError) as ctx:
                list(stream.iter_message(block,next(references([block]))))
            self.assertEqual(ctx.exception.code,'source_notice_error')
            self.assertEqual(ctx.exception.evidence['native_status'],7)
            self.assertEqual(ctx.exception.evidence['notice'],'kperf is owned')
            self.assertEqual(logs[-1]['kind'],'message_error')
            self.assertIn('raw_message_ref',ctx.exception.evidence)

    def test_unknown_control_no_magic_scan_v3_and_partial_stackshot_fail(self):
        cases=[(plistlib.dumps({'other':'unknown'},fmt=plistlib.FMT_BINARY),'unsupported'),
               (b'UNKNOWN'+six_trace(),'unsupported'),(b'\x00\x03\xaa\x55','unsupported'),
               (stackshot()[:-1],'truncated'),(ack()[:-1],'integrity_error'),
               (ack()+six_trace(),'integrity_error')]
        for block,expected in cases:
            with self.subTest(block=block[:10]):
                stream=CoreProfileV2Stream()
                with self.assertRaises(TraceDecodeError) as ctx:
                    list(stream.iter_message(block,next(references([block]))));stream.finish()
                self.assertEqual(ctx.exception.code,expected)
                self.assertFalse(stream.summary()['unknown_messages_skipped'])

    def test_control_at_partial_record_is_unsupported_not_spliced_away(self):
        blocks=[six_trace()[:4097],ack()]
        stream=CoreProfileV2Stream()
        list(stream.iter_message(blocks[0],next(references(blocks))))
        with self.assertRaises(TraceDecodeError) as ctx:
            list(stream.iter_message(blocks[1],list(references(blocks))[1]))
        self.assertEqual(ctx.exception.code,'unsupported')

    def test_truncated_v2_after_controls_retains_logical_tail_evidence(self):
        blocks=[ack(),six_trace()[:-1]]
        stream=CoreProfileV2Stream()
        for block,ref in zip(blocks,references(blocks)): list(stream.iter_message(block,ref))
        with self.assertRaises(TraceDecodeError) as ctx: stream.finish()
        self.assertEqual(ctx.exception.code,'truncated')
        parts=stream.raw_fragments(ctx.exception.evidence['raw_offset'],ctx.exception.evidence['trailing_bytes'])
        self.assertEqual(sum(p['length'] for p in parts),63)

    def test_missing_reordered_corrupt_chunk_rejected(self):
        raw=six_trace();ref=next(references([raw]))
        for bad in ({**ref,'seq':1},{**ref,'offset':1},{**ref,'sha256':'0'*64},{**ref,'length':len(raw)-1}):
            with self.assertRaises(TraceDecodeError) as ctx:
                list(CoreProfileV2Stream().iter_message(raw,bad))
            self.assertEqual(ctx.exception.code,'integrity_error')

    def test_message_control_and_stackshot_budgets(self):
        block=ack()
        with self.assertRaises(TraceDecodeError): control_kind(block,MessageLimits(control_bytes=8))
        broken=bytearray(block);broken[-24:-16]=(2**32).to_bytes(8,'big')
        with self.assertRaises(TraceDecodeError): bounded_plist(bytes(broken),MessageLimits())
        blocks=[b'',b'']
        stream=CoreProfileV2Stream(limits=MessageLimits(messages=1))
        list(stream.iter_message(blocks[0],list(references(blocks))[0]))
        with self.assertRaises(TraceDecodeError):list(stream.iter_message(blocks[1],list(references(blocks))[1]))

    def test_source_consumer_reassembly_analysis_attribution_end_to_end(self):
        raw=six_trace();blocks=[ack(),raw[:4096+64],stackshot(),raw[4096+64:4200],raw[4200:]]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source_dir=root/'source'
            m,online,logs,tap=asyncio.run(cross_capture(source_dir,blocks))
            self.assertEqual(m['consumer_acknowledged_chunks'],len(blocks))
            self.assertEqual(len(online),6)
            before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in source_dir.iterdir()}
            with patch.object(KdebugV2Decoder,'feed',side_effect=AssertionError('Analyzer must stream, not build a whole-feed list')):
                report=analyze_trace(source_dir,root/'analysis')
            after={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in source_dir.iterdir()}
            self.assertEqual(before,after)
            self.assertEqual(report['decoder']['decoded_events'],6)
            self.assertEqual(report['attribution']['attribution_counts']['unknown'],6)
            self.assertFalse(report['attribution']['app_metrics_eligible'])
            self.assertEqual(report['analysis_status'],'parsed_incomplete_input') # Source EOF was explicit.
            assert_refs(self,online,(source_dir/'trace.bin').read_bytes())
            self.assertTrue((root/'analysis/messages.jsonl').is_file())

    def test_source_early_stop_budget_and_error_notice_keep_prefix_and_diagnostics(self):
        raw=six_trace();blocks=[ack(),raw[:4160],raw[4160:]]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            m,events,_,_=asyncio.run(cross_capture(root/'stop',blocks,stop_after=2))
            self.assertEqual((m['status'],m['consumer_acknowledged_chunks'],len(events)),('cancelled',2,1))
            report=analyze_trace(root/'stop',root/'stop-analysis')
            self.assertEqual(report['decoder']['decoded_events'],1)
            self.assertEqual(report['analysis_status'],'parsed_incomplete_input')
            m,events,_,_=asyncio.run(cross_capture(root/'budget',blocks,source_limits=Limits(total_bytes=len(blocks[0])+len(blocks[1]))))
            self.assertEqual(m['first_error']['code'],'budget_exceeded')
            self.assertEqual(m['consumer_acknowledged_chunks'],2)
            report=analyze_trace(root/'budget',root/'budget-analysis')
            self.assertEqual(report['decoder']['decoded_events'],1)
            bad=[raw[:4160],ack(13,'synthetic denied')]
            m,events,logs,_=asyncio.run(cross_capture(root/'notice',bad))
            self.assertEqual((m['chunks'],m['consumer_acknowledged_chunks']),(2,1))
            with self.assertRaises(TraceDecodeError):analyze_trace(root/'notice',root/'notice-analysis')
            persisted=json.loads((root/'notice-analysis/analysis.json').read_text())
            self.assertEqual(persisted['error']['code'],'source_notice_error')
            self.assertEqual(persisted['decoder']['decoded_events'],1)

    def test_unsupported_analysis_persists_diagnostic_and_truncation_maps_tail(self):
        for name,blocks,code in [('unknown',[b'UNKNOWN'],'unsupported'),('tail',[ack(),six_trace()[:-1]],'truncated'),
                                  ('v3',[b'\x00\x03\xaa\x55'],'unsupported')]:
            with self.subTest(name=name),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                asyncio.run(cross_capture(root/'source',blocks,online=False))
                with self.assertRaises(TraceDecodeError):analyze_trace(root/'source',root/'analysis')
                report=json.loads((root/'analysis/analysis.json').read_text())
                self.assertEqual(report['error']['code'],code)
                self.assertFalse(report['attribution']['app_metrics_eligible'])
                if code=='truncated':self.assertEqual(sum(p['length'] for p in report['error']['evidence']['physical_fragments']),63)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            asyncio.run(cross_capture(root/'source',[six_trace()],online=False))
            with patch('tools.analyze_frame_trace.MAX_OUTPUT_BYTES',4096),self.assertRaises(TraceDecodeError):
                analyze_trace(root/'source',root/'analysis')
            report=json.loads((root/'analysis/analysis.json').read_text())
            self.assertEqual(report['error']['code'],'budget_exceeded')
            self.assertIn('derived_summary_omitted',report)


class StreamingMemoryTests(unittest.TestCase):
    def test_eight_mib_iterator_has_bounded_allocation_and_compatibility_list_cap(self):
        # Input allocation occurs before measurement, matching a preexisting SDK feed.
        events=(8*1024**2-4096)//64
        raw=make_trace([record(0x03100000,1)]*events)
        self.assertEqual(len(raw),8*1024**2)
        decoder=KdebugV2Decoder();summary=OnlineCandidateSummary()
        tracemalloc.start();started=time.perf_counter_ns()
        try:
            for event in decoder.iter_feed(raw):summary.observe(event)
            current,peak=tracemalloc.get_traced_memory()
        finally:tracemalloc.stop()
        self.assertEqual(decoder.finish()['decoded_events'],events)
        self.assertLess(peak,4*1024**2)
        print(json.dumps({'measurement':'8MiB preallocated input decoder iterator plus bounded candidate summary',
                          'input_bytes':len(raw),'events':events,'peak_python_allocated_bytes':peak,
                          'wall_time_ns':time.perf_counter_ns()-started,'phone_cost':False}))
        with self.assertRaises(TraceDecodeError) as ctx:
            KdebugV2Decoder(limits=DecodeLimits(list_events=2)).feed(six_trace())
        self.assertEqual(ctx.exception.code,'budget_exceeded')

    def test_abandoned_event_iterator_cannot_silently_resume(self):
        decoder=KdebugV2Decoder();iterator=decoder.iter_feed(six_trace())
        next(iterator);iterator.close()
        with self.assertRaises(TraceDecodeError):decoder.finish()
        with self.assertRaises(TraceDecodeError):decoder.feed(b'')


if __name__=='__main__':unittest.main()
