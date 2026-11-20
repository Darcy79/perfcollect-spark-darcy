import copy
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from perfcollectios.continuous_contract import COREPROFILE_FRAME_SOURCE,PROJECTION_REF_ENCODING,validate_request
from perfcollectios.continuous_storage import Archive,DeliveryArchive
from perfcollectios.continuous_codec import encode
from perfcollectios.continuous_projection import Projector,Binding
from long_activity_fixture import ContinuousData
from test_native_activity_realtime import notice

ROOT=Path(__file__).resolve().parents[1]


def request():
    value=json.loads((ROOT/'fixtures/continuous_request.json').read_bytes());c=value['continuous']
    c['storage'].update(min_free_bytes=1,segment_max_messages=2,max_segments=1000000)
    return validate_request(value)


def target():return {'device_id':'fixture-device','app_id':'com.synthetic.metrics','process_id':3040,
    'target_generation':0,'process_instance':None}


class StorageTests(unittest.TestCase):
    def backlogged_delivery(self, priority):
        params=request()
        policy=params['continuous']
        policy.update(schema_version=2,frame_source=COREPROFILE_FRAME_SOURCE,delivery_encoding=PROJECTION_REF_ENCODING)
        policy['storage']['segment_max_messages']=64
        times={name:[] for name in ('app_frames','sysmon','network','graphics')}
        order=[]
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',params)
            def emit(point):
                source=point['source']
                self.assertEqual(point['sample']['source_observation_seq'],len(times[source]))
                self.assertEqual(point['sample']['index'],len(order))
                times[source].append((time.perf_counter_ns()-start)/1e6)
                order.append(source)
                time.sleep(.010)
                return True
            delivery=DeliveryArchive(archive,emit)
            self.assertTrue(delivery.prioritize_frames)
            if not priority:delivery.prioritize_frames=False
            try:
                for name in ('network','app_frames','sysmon','graphics'):
                    state=archive.sources[name];state._open()
                    for number in range(12 if name=='app_frames' else 4):
                        point={'format':'fixture','run_id':policy['run_id'],'source':name,'source_seq':number+1,
                               'sample':{'source_timestamp':{'value':time.perf_counter_ns()},'source_observation_seq':number},
                               'evidence_refs':{}}
                        state.append_derived('projections.jsonl',point,number+1)
                        state.observations+=1
                    if name=='network':self.assertIsNone(delivery.deliver_next())
                start=time.perf_counter_ns()
                while delivery.deliver_next() is not None:pass
                delivery.seal()
                self.assertEqual(delivery.ACKs_by_source,{s:len(ts) for s,ts in times.items()})
                self.assertEqual(delivery.ACKs,24)
                return order,times
            finally:
                for state in archive.sources.values():state.close_files()
                delivery.close_files();archive.close()

    def test_compact_coreprofile_alternates_frames_and_fair_resource_turns(self):
        resources=['sysmon','network','graphics']
        for priority in (False, True):
            with self.subTest(priority=priority):
                order,_=self.backlogged_delivery(priority)
                if priority:
                    self.assertEqual(order[::2],['app_frames']*12)
                    self.assertEqual(order[1::2],resources*4)
                else:
                    self.assertEqual(order,(['app_frames']+resources)*4+['app_frames']*8)

    def test_all_sources_rotate_and_delivery_refs_point_to_confirmed_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());binding=Binding(target());points=[]
            source=archive.sources['sysmon'];projector=Projector(source,binding,process_attrs=['pid','uniqueID','cpuUsage','physFootprint'],synthetic=True)
            delivery=DeliveryArchive(archive,lambda point:points.append(point) or True)
            try:
                for i in range(7):
                    packet={'Processes':{3040:[3040,99,i,1000+i]}}
                    source.append_native('plist',None,1000000000+i*1000000000,encoded_payload=encode(packet))
                source.finish_raw()
                while source.derived_seq<source.confirmed_seq:
                    projector.process(source.read_next())
                    while delivery.deliver_next() is not None:pass
                projector.finish()
                while delivery.deliver_next() is not None:pass
                delivery.seal()
                self.assertEqual(source.segment,3);self.assertEqual(source.raw_seals,4);self.assertEqual(source.derived_seals,4)
                self.assertEqual(len(points),7);self.assertEqual(delivery.ACKs,7)
                self.assertEqual([p['sample']['source_observation_seq'] for p in points],list(range(7)))
                self.assertIsNone(points[0]['sample']['metrics']['cpu.process_percent_of_core']['value'])
                self.assertEqual(points[-1]['sample']['metrics']['cpu.process_percent_of_core']['value'],6)
                for point in points:
                    refs=point['evidence_refs']
                    for ref in refs['native']+refs['derived']+[refs['projection']]:
                        path=archive.root/'segments'/ref['source']/f"{ref['segment_id']:06d}"/ref['file']
                        with path.open('rb') as stream:stream.seek(ref['offset']);data=stream.read(ref['length'])
                        self.assertEqual(hashlib.sha256(data).hexdigest(),ref['sha256'])
            finally:source.close_files();delivery.close_files();archive.close()

    def test_C_frames_cross_source_segments_without_VM_reset(self):
        # SDK import is part of warm setup, as it is before real reception.
        from perfcollectios.activity_frame_probe import _make_sdk_session,Limits
        _make_sdk_session(None,Limits(),python_parser=False)
        data=ContinuousData()
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());source=archive.sources['app_frames']
            projector=Projector(source,Binding(target()),synthetic=True);points=[];delivery=DeliveryArchive(archive,lambda p:points.append(p) or True)
            try:
                source.append_native('plist',None,1000000000,encoded_payload=encode(notice({'mach_continuous':1000000000000,
                    'since1970':1793676135.,'numerator':125,'denominator':3})))
                for frame in range(3):
                    for payload in data.packet(frame):source.append_native('data',payload,1000000000+frame*1000000000)
                source.finish_raw()
                while source.derived_seq<source.confirmed_seq:projector.process(source.read_next())
                projector.finish()
                while delivery.deliver_next() is not None:pass
                self.assertEqual(len(points),3);self.assertEqual(projector.frame.decoder.metrics()['error_code'],0)
                self.assertEqual(projector.frame.argument_matches,3*54)
                self.assertEqual(projector.frame.expected,{})
                self.assertEqual(projector.frame.orphans,{})
            finally:projector.close();source.close_files();delivery.close_files();archive.close()

    def test_ack_rejection_keeps_point_and_no_ACK_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());source=archive.sources['graphics']
            projector=Projector(source,Binding(target()),synthetic=True);delivery=DeliveryArchive(archive,lambda point:False)
            try:
                source.append_native('plist',None,100,encoded_payload=encode({'CoreAnimationFramesPerSecond':60}))
                source.finish_raw();projector.process(source.read_next());projector.finish()
                with self.assertRaisesRegex(ValueError,'did not ACK'):delivery.deliver_next()
                self.assertEqual(delivery.count,1);self.assertEqual(delivery.ACKs,0)
                self.assertGreater(delivery.files['points.jsonl'].length,0)
            finally:source.close_files();delivery.close_files();archive.close()

    def test_disk_budget_failure_never_confirms_source_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'capture',request());source=archive.sources['network']
            try:
                with patch.object(archive.budget,'reserve',side_effect=OSError('disk full')):
                    with self.assertRaises(OSError):source.append_native('plist',None,100,encoded_payload=encode({}))
                self.assertEqual(source.confirmed_seq,0)
            finally:source.close_files();archive.close()


if __name__=='__main__':unittest.main()
