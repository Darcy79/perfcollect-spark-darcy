"""Offline regressions using saved, read-only M2 SDK payloads; no phone access."""
import asyncio
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src'),str(ROOT/'tests')]
from frame_m2_runtime_worker import INPUT
from perfcollectios.frame_trace_runtime import FrameFault
from perfcollectios.frame_trace_identity import target_stackshot_identity
from perfcollectios.frame_trace_messages import control_kind,MessageLimits
from perfcollectios.frame_trace_decode import TraceDecodeError
from perfcollectios.transport import TransportError
from test_frame_trace_source import source,Metadata,Tap,Limits
from tools.analyze_frame_trace import analyze_trace


def saved():
    raw=(INPUT/'trace.bin').read_bytes()
    refs=[json.loads(s) for s in (INPUT/'chunks.jsonl').read_text(encoding='utf-8').splitlines()]
    return raw,refs


class M2EvidenceTests(unittest.TestCase):
    def test_native_control_shapes_and_embedded_v3_exact_storage(self):
        raw,refs=saved()
        for seq in (0,2,5,6,7,8,10,11,13,14):
            r=refs[seq];info=control_kind(raw[r['offset']:r['offset']+r['length']],MessageLimits())
            self.assertIn('kind',info)
            if seq==5:
                embedded=info['embedded_stream'];begin=r['offset']+embedded['control_payload_offset']
                payload=raw[begin:begin+embedded['bytes']]
                self.assertEqual(hashlib.sha256(payload).hexdigest(),embedded['sha256'])
                self.assertEqual(payload[:4],bytes.fromhex('0003aa55'))
                self.assertEqual(embedded['status'],'unsupported')

    def test_real_primary_analysis_partial_and_target_snapshot_no_source_promotion(self):
        before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in INPUT.iterdir() if p.is_file()}
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            report=analyze_trace(INPUT,Path(d)/'analysis')
            self.assertEqual(report['analysis_status'],'partial_unsupported')
            self.assertEqual(report['decoder']['decoded_events'],5578)
            self.assertFalse(report['format_coverage']['complete'])
            self.assertEqual(len(report['format_coverage']['unsupported_embedded_streams']),1)
            identity=report['derived_identity_observations'][0]
            self.assertEqual(identity['target_task']['pid'],2644)
            self.assertEqual(identity['target_task']['ts_p_start_sec'],1793232306)
            self.assertEqual(len(identity['threads']),73)
            self.assertFalse(identity['attribution_usable'])
            raw,_=saved()
            for row in identity['threads']:
                ref=row['native_tid_field'];data=raw[ref['offset']:ref['offset']+ref['length']]
                self.assertEqual(hashlib.sha256(data).hexdigest(),ref['sha256'])
                self.assertEqual(struct.unpack('<Q',data)[0],row['tid'])
            self.assertIsNone(report['target']['process_instance'])
        after={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in INPUT.iterdir() if p.is_file()}
        self.assertEqual(before,after)

    def test_target_thread_budget_and_damaged_container_rejected(self):
        raw,refs=saved();ref=refs[1];block=raw[ref['offset']:ref['offset']+ref['length']]
        with self.assertRaises(TraceDecodeError):target_stackshot_identity(block,ref,target_pid=2644,max_threads=2)
        damaged=bytearray(block);offset=0
        while offset<len(damaged):
            kind,n,flags=struct.unpack_from('<IIQ',damaged,offset)
            if kind==0x14:
                struct.pack_into('<Q',damaged,offset+8,flags^1);break
            offset+=16+n
        with self.assertRaises(TraceDecodeError):target_stackshot_identity(bytes(damaged),ref,target_pid=2644)

    def test_first_guard_failure_survives_eof_and_restore(self):
        class Budget:
            error=None
            def reject(self,reason,evidence=None):
                self.error=TransportError('budget_exceeded',reason,evidence=evidence);return self.error
        budget=Budget();old=budget.reject;fault=FrameFault(budget)
        budget.reject('handler8');fault.observe(EOFError(),'process_map')
        error=fault.exception()
        self.assertEqual(error.code,'budget_exceeded');self.assertEqual(error.evidence['stage'],'dtx_guard')
        self.assertEqual(error.evidence['secondary_errors'][0]['stage'],'process_map')
        fault.restore();self.assertEqual(budget.reject,old)

    def test_slow_fsync_keeps_raw_without_false_ack(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            instance=source(Path(d)/'out',Metadata(),Tap([b'retained'],hang=True),limits=Limits(stage_s=.02))
            def slow(fd):time.sleep(.025)
            with patch('perfcollectios.frame_trace_runtime.os_fsync',side_effect=slow):
                result=asyncio.run(instance.run(lambda r:{'durable':True},threading.Event()))
            self.assertEqual(result['status'],'failed');self.assertEqual(result['first_error']['code'],'timeout')
            self.assertEqual(result['chunks'],1);self.assertEqual(result['consumer_acknowledged_chunks'],0)
            self.assertEqual((Path(d)/'out/trace.bin').read_bytes(),b'retained')


class M2SchedulingTests(unittest.TestCase):
    def replay(self,mode):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            result=subprocess.run([sys.executable,str(ROOT/'tests/frame_m2_runtime_worker.py'),mode,str(Path(d)/'out')],
                cwd=ROOT,capture_output=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace')[-3000:])
            report=json.loads((Path(d)/'out/replay-result.json').read_text(encoding='utf-8'))
            if mode!='baseline':
                self.assertTrue(report['raw_prefix_matches'])
                self.assertTrue(report['reader_hook_restored'])
            self.assertFalse(report['device_commands'])
            return report,result.stderr.decode(errors='replace')

    def test_before_reproduces_guard_then_process_map_eof(self):
        r,stderr=self.replay('baseline')
        self.assertGreater(r['chunks'],0);self.assertEqual(r['ack'],r['chunks'])
        self.assertEqual(r['first_error']['stage'],'process_map')
        self.assertIn('in-flight handlers exceed 8',r['dtX_error'])
        self.assertIn('CancelledError',stderr)

    def test_repaired_burst_during_metadata_poll(self):
        r,stderr=self.replay('repaired')
        self.assertEqual(r['status'],'complete');self.assertEqual(r['chunks'],27);self.assertEqual(r['ack'],27)
        self.assertLessEqual(r['handler_peak'],1);self.assertGreaterEqual(r['pipeline']['metadata_poll_attempts'],1)
        self.assertIsNone(r['dtX_error']);self.assertNotIn('Exception in callback',stderr)

    def test_slow_consumer_retains_ordered_complete_prefix(self):
        r,stderr=self.replay('slow_disk')
        self.assertEqual(r['status'],'complete');self.assertEqual(r['ack'],27)
        self.assertLessEqual(r['pipeline']['peak_pending_messages'],8)
        self.assertLessEqual(r['pipeline']['peak_pending_bytes'],16*1024**2)
        self.assertNotIn('Exception in callback',stderr)

    def test_stop_acknowledged_prefix(self):
        r,_=self.replay('stop')
        self.assertEqual(r['status'],'cancelled');self.assertEqual(r['ack'],4);self.assertEqual(r['chunks'],4)

    def test_overload_bounded_failure_preserves_first_error(self):
        r,stderr=self.replay('overload')
        self.assertEqual(r['status'],'failed');self.assertEqual(r['first_error']['code'],'budget_exceeded')
        self.assertLessEqual(r['handler_peak'],1)
        self.assertLessEqual(r['pipeline']['peak_pending_messages'],8)
        self.assertEqual(r['chunks'],r['ack']);self.assertNotIn('Exception in callback',stderr)


if __name__=='__main__':unittest.main()
