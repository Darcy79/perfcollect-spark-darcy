import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "collector"))
from platform_capture import BatchReceiver, read_events, read_report_rows, IOS_BOUNDED_PROFILE, MAX_BYTES
from platform_cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "harmony_adapter_synthetic.jsonl"

class TestPlatformCapture(unittest.TestCase):
    def test_harmony_compressed_roundtrip_and_exports(self):
        from platform_export import render_platform_csv, render_platform_html, export_model
        from platform_capture import history_sample_count
        for event in self.events:
            self.receiver.emit(event)
        rows = list(read_events(self.path))
        self.assertEqual(rows[1:], self.events)
        self.assertIn(b'compressed_event', self.path.read_bytes())
        legacy = Path(self.temp.name) / 'legacy.jsonl'
        legacy.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
        self.assertEqual(read_report_rows(legacy), read_report_rows(self.path))
        self.assertEqual(render_platform_csv(rows), render_platform_csv(list(read_events(legacy))))
        self.assertEqual(export_model(rows), export_model(list(read_events(legacy))))
        self.assertEqual(render_platform_html(rows), render_platform_html(list(read_events(legacy))))
        self.assertEqual(history_sample_count(self.path, self.receiver.session_id), self.receiver.count)

    def test_compressed_record_corruption_and_expansion_bounds(self):
        from platform_capture import storage_record, restore_record, encoded
        event = {'event':'sample_batch','payload':{'text':'x'*10000}}
        record = json.loads(storage_record(event, encoded(event)))
        self.assertEqual(restore_record(record, MAX_BYTES, True), event)
        for replacement in ({'size':1}, {'size':MAX_BYTES+1}, {'data':'!invalid'},
                            {'data':record['data'][:-4]}, {'encoding':'unknown'}):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                restore_record(dict(record, **replacement), MAX_BYTES, True)
        with self.assertRaises(ValueError):
            restore_record(record, MAX_BYTES, False)

    def test_compressed_truncated_tail_preserves_prefix(self):
        for event in self.events:
            self.receiver.emit(event)
        lines = self.path.read_bytes().splitlines(keepends=True)
        index = next(i for i,line in enumerate(lines) if b'compressed_event' in line)
        broken = Path(self.temp.name) / 'broken.jsonl'
        broken.write_bytes(b''.join(lines[:index]) + lines[index][:-5])
        reader = read_events(broken)
        for expected in list(read_events(self.path))[:index]:
            self.assertEqual(next(reader), expected)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            next(reader)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.events = list(read_events(FIXTURE))
        self.path = Path(self.temp.name) / "capture.jsonl"
        self.receiver = BatchReceiver(self.path, self.events[0]["session_id"], "harmonyos")

    def tearDown(self):
        self.receiver.close()
        self.temp.cleanup()

    def test_ios_sidecar_capacity_status_cannot_change_other_platform_state(self):
        self.receiver.emit(self.events[0])
        event=copy.deepcopy(self.events[1])
        event['event']='diagnostic'
        event['payload']={'kind':'ios_sidecar_status_v1','source':'network_state',
                          'availability':'unavailable','reason':'point_limit','point_count':2160}
        with self.assertRaisesRegex(ValueError,'Invalid iOS sidecar'):
            self.receiver.emit(event)
        self.assertEqual(self.receiver.seq,1)

    def test_bounded_ios_large_event_durable_readback_and_replay(self):
        path = Path(self.temp.name) / 'ios.jsonl'
        events = copy.deepcopy(self.events)
        for event in events:
            event['platform'] = 'ios'
            if event['event'] == 'sample_batch':
                event['payload']['samples'] = event['payload']['samples'][:1]
                event['payload']['raw_large_evidence'] = '\\' * (MAX_BYTES // 2 + 100)
            if event['event'] == 'session_end':
                event['payload']['sample_count'] = 1
        receiver = BatchReceiver(path, events[0]['session_id'], 'ios', capacity_profile=IOS_BOUNDED_PROFILE)
        try:
            for event in events:
                receiver.emit(event)
            self.assertEqual(receiver.count, 1)
        finally:
            receiver.close()
        self.assertEqual(list(read_events(path))[1:], events)
        self.assertEqual(read_report_rows(path)[1:], events)
        self.assertEqual(main(['--replay', str(path), '--output', str(Path(self.temp.name)/'replay')]), 0)

    def test_capacity_profile_does_not_relax_ordinary_or_other_platforms(self):
        from platform_capture import event_capacity
        self.assertEqual(event_capacity('ios'), MAX_BYTES)
        with self.assertRaises(ValueError):
            BatchReceiver(Path(self.temp.name)/'bad.jsonl', 's', 'harmonyos', capacity_profile=IOS_BOUNDED_PROFILE)
        large = copy.deepcopy(self.events[0])
        large['payload']['padding'] = 'x' * MAX_BYTES
        with self.assertRaisesRegex(ValueError, 'byte budget'):
            self.receiver.emit(large)
        self.assertEqual(self.receiver.seq, 0)

    def test_bounded_ios_rejects_oversized_line_and_unknown_metadata_policy(self):
        path = Path(self.temp.name)/'oversize.jsonl'
        with path.open('wb') as stream:
            stream.write(json.dumps({'event':'meta','format':'perfcollect-platform-v1','platform':'ios',
                'event_capacity_profile':IOS_BOUNDED_PROFILE}).encode()+b'\n')
            stream.write(b' ' * (32*1024*1024+1)+b'\n')
        with self.assertRaisesRegex(ValueError, 'oversized'):
            list(read_events(path))
        path.write_text(json.dumps({'event':'meta','format':'perfcollect-platform-v1','platform':'ios',
            'event_capacity_profile':'arbitrary'})+'\n',encoding='utf-8')
        with self.assertRaises(ValueError):
            read_report_rows(path)

    def test_real_batch_preserves_every_metric_and_raw_time(self):
        for event in self.events:
            self.receiver.emit(event)
        self.assertEqual(self.receiver.count, 2)
        saved = list(read_events(self.path))
        self.assertEqual(saved[1:], self.events)
        samples = next(e for e in saved if e["event"] == "sample_batch")["payload"]["samples"]
        self.assertEqual([len(s["metrics"]) for s in samples], [193,193])
        self.assertEqual(samples[1]["source_timestamp"]["value"]-samples[0]["source_timestamp"]["value"],998)

    def test_replay_duplicate_does_not_add_samples(self):
        for event in self.events:
            self.receiver.emit(event)
            self.assertTrue(self.receiver.emit(event)["duplicate"])
        self.assertEqual(self.receiver.count,2)
        self.assertEqual(len(list(read_events(self.path))),len(self.events)+1)

    def test_conflicting_event_and_wrong_platform_rejected(self):
        self.receiver.emit(self.events[0])
        changed = copy.deepcopy(self.events[0]);changed["payload"]["extra"] = True
        with self.assertRaises(ValueError): self.receiver.emit(changed)
        wrong = copy.deepcopy(self.events[1]);wrong["platform"]="ios"
        with self.assertRaises(ValueError): self.receiver.emit(wrong)

    def test_bad_late_sample_rejects_entire_batch(self):
        for event in self.events:
            if event["event"] == "sample_batch":
                bad=copy.deepcopy(event)
                bad["payload"]["samples"][-1]["index"]=99
                with self.assertRaises(ValueError): self.receiver.emit(bad)
                self.assertEqual(self.receiver.count,0)
                self.assertFalse(any(r.get("event")=="sample_batch" for r in read_events(self.path)))
                break
            self.receiver.emit(event)

    def test_writer_failure_poison_and_no_success_end(self):
        from unittest.mock import patch
        with patch("platform_capture.os.fsync",side_effect=OSError("disk full")):
            with self.assertRaises(OSError): self.receiver.emit(self.events[0])
        with self.assertRaises(RuntimeError): self.receiver.emit(self.events[0])
        self.assertFalse(self.receiver.ended)

    def test_truncated_input_not_silently_read_as_success(self):
        p=Path(self.temp.name)/"truncated.jsonl";p.write_text('{"event":"sample_batch"')
        with self.assertRaises(ValueError): list(read_events(p))

    def test_cli_offline_complete_run(self):
        root=Path(self.temp.name)/"out"
        self.assertEqual(main(["--replay",str(FIXTURE),"--output",str(root)]),0)
        files=list(root.glob("harmonyos/*/*.jsonl"))
        self.assertEqual(len(files),1)
        self.assertEqual(list(read_events(files[0]))[0]["platform"],"harmonyos")

    def test_ten_points_are_stored_in_one_batch(self):
        for event in self.events:
            if event["event"]=="sample_batch":
                event=copy.deepcopy(event); original=event["payload"]["samples"][0]
                samples=[]
                for index in range(10):
                    item=copy.deepcopy(original);item["index"]=index
                    item["sample_id"]="synthetic-"+str(index)
                    item["source_timestamp"]["value"]+=index*1000
                    samples.append(item)
                event["payload"]["samples"]=samples
            elif event["event"]=="session_end":
                event=copy.deepcopy(event);event["payload"]["sample_count"]=10
            self.receiver.emit(event)
        self.assertEqual(self.receiver.count,10)
        self.assertEqual(len(next(r for r in read_events(self.path) if r.get("event")=="sample_batch")["payload"]["samples"]),10)

    def test_clock_rollback_and_false_terminal_count_rejected(self):
        for event in self.events:
            if event["event"]=="sample_batch":
                bad=copy.deepcopy(event)
                bad["payload"]["samples"][1]["source_timestamp"]["value"]=0
                with self.assertRaises(ValueError):self.receiver.emit(bad)
            if event["event"]=="session_end":
                bad=copy.deepcopy(event);bad["payload"]["sample_count"]=999
                with self.assertRaises(ValueError):self.receiver.emit(bad)
            self.receiver.emit(event)
        self.assertEqual(self.receiver.count,2)

    def test_backend_receives_stop_event_and_failed_end_is_nonzero(self):
        from types import ModuleType
        from unittest.mock import patch
        adapter=ModuleType("perfcollectharmony.adapter")
        core=ModuleType("perfcollectharmony.core")
        hdc=ModuleType("perfcollectharmony.hdc")
        source_events=self.events
        class Request:
            def __init__(self,session_id,*args):self.session_id=session_id
            def validate(self):pass
        class Adapter:
            def __init__(self,client):pass
            def collect(self,request,emit,stop):
                self_stop=stop
                for event in source_events:
                    event=copy.deepcopy(event);event["session_id"]=request.session_id
                    if event["event"]=="session_end":event["payload"]["status"]="failed"
                    emit(event)
                assert not self_stop.is_set()
        adapter.HarmonyAdapter=Adapter;core.CaptureRequest=Request;hdc.HdcClient=lambda exe:object()
        with patch.dict(sys.modules,{adapter.__name__:adapter,core.__name__:core,hdc.__name__:hdc}):
            self.assertEqual(main(["--harmony-source",self.temp.name,"--device","fake","--package","fake.app",
                "--output",str(Path(self.temp.name)/"fake-device-output")]),1)

    def test_ios_stream_profiles_keep_single_point_caps(self):
        from platform_capture import IOS_STREAM_PROFILE,IOS_GRAPHICS_PROFILE
        for profile,limit in ((IOS_STREAM_PROFILE,120),(IOS_GRAPHICS_PROFILE,16)):
            with self.subTest(profile=profile):
                path=Path(self.temp.name)/(profile+'.jsonl')
                info=copy.deepcopy(next(e for e in self.events if e['event']=='session_info'))
                point=copy.deepcopy(next(e for e in self.events if e['event']=='sample_batch'))
                receiver=BatchReceiver(path,info['session_id'],'ios',capacity_profile=profile)
                try:
                    info['platform']='ios';info['event_seq']=0;receiver.emit(info)
                    for i in range(limit+1):
                        e=copy.deepcopy(point);e.update(platform='ios',event_seq=i+1)
                        e['payload']['batch_id']='point-'+str(i)
                        sample=copy.deepcopy(point['payload']['samples'][0])
                        sample.update(sample_id='s-'+str(i),index=0)
                        sample['source_timestamp']['value']+=i*1000
                        e['payload']['samples']=[sample]
                        if i<limit:receiver.emit(e)
                        else:
                            with self.assertRaisesRegex(ValueError,str(limit)):receiver.emit(e)
                    self.assertEqual(receiver.count,limit)
                finally:receiver.close()

    def test_unknown_sparse_mode_rejected_before_persisting_sample(self):
        for event in self.events:
            if event['event']=='sample_batch':
                bad=copy.deepcopy(event)
                bad['payload']['samples'][0]['observation_mode']='fill_forward'
                with self.assertRaisesRegex(ValueError,'observation mode'):self.receiver.emit(bad)
                self.assertEqual(self.receiver.count,0)
                break
            self.receiver.emit(event)
