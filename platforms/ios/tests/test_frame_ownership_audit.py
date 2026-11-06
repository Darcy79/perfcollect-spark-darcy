from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from perfcollectios import frame_ownership_audit as m
from perfcollectios.display_frame_evidence import SAMPLE_FORMAT,FRAME_FORMAT

SOURCE=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')
INSERT='ID is queue ID. surfaceID=%{public, name=surfaceID}#x time=%{public, name=time}f sampleGeneration=%{public, name=sampleGeneration}u flags=%{public, name=flags}#x'
META="Signpost ID is Shared Image Queue ID\nName: '%{public, name=name}@'\nHeight (points): %{public, name=Height, units=pixels}llu\nWidth: (points): %{public, name=Width, units=pixels}llu\nPixel format: %{public, name=PixelFormat}#llx\n%{public, signpost.description:begin_time}llu %{public, signpost.description:end_time}llu"

def argument(value,kind='uint64'):return {'type':kind,'value':value}

def observation(pid=100,surface=65,*,queue=b'\xb1\x01\0\0',name='ImageQueueInsert',generation=0,order=1,path=None,scope='50726f6365737300'):
 if name=='ImageQueueSample':
  fmt=SAMPLE_FORMAT;args=[argument(surface),argument(.1,'fixed-decimal'),argument(5),argument(generation)]+[
   argument(v) for v in (surface,117,178,100,18,100)]
 elif name=='CAMetalLayerMetadata':
  fmt=META;args=[argument('View','string'),argument(10),argument(20),argument(80)]
 else:fmt=INSERT;args=[argument(surface),argument(.1,'fixed-decimal'),argument(generation),argument(1)]
 spec=m.SPECS[name];symbols=spec[:2]+(name,);fields,status=m.fields(symbols,fmt,args)
 return {'pid':pid,'path':path or '/Applications/App'+str(pid),'scope_hex':scope,'identifier':{'length':len(queue),'hex':queue.hex()},
  'symbols':symbols,'event_type':'Event','row_order':order,'row_in_payload':order,'payload_ref':{'file':'payloads.bin','seq':1,'offset':0,'length':3,'sha256':hashlib.sha256(b'raw').hexdigest()},
  'raw_time':m.raw_value(order.to_bytes(8,'little')),'native_process':m.raw_value([pid,b'raw']),
  'native_thread':m.raw_value([1]),'process_image_path_raw':m.raw_value((path or '/Applications/App'+str(pid)).encode()),
  'identity_complete':True,'format':fmt,'format_sha256':m.digest(fmt.encode()),'fields':fields,'field_status':status}

def audit(rows,limits=None):
 a=m.Audit(100,limits or m.Limits())
 for row in rows:a.discover(row)
 for row in rows:a.observe(row)
 return a,a.matrix(True)

def fixture(root):
 source=root/'source';source.mkdir()
 ref={'file':'payloads.bin','seq':1,'offset':0,'length':3,'sha256':hashlib.sha256(b'raw').hexdigest(),'identity':'original_DTX_DATA_payload'}
 index=m.encoded({'seq':1,'kind':'data','raw_ref':ref})
 for name,raw in [('payloads.bin',b'raw'),('payloads.jsonl',index),('events.jsonl',b'')]: (source/name).write_bytes(raw)
 manifest={'status':'failed','capture_status':'completed','derivation_status':'failed','raw_bytes':3,
  'counts':{'rows':0,'emitted_rows':0},'durability':{'schema':'activity-durability-v2','confirmed_source_messages':1,
  'confirmed_index_bytes':len(index),'confirmed_DATA_bytes':3,'confirmed_event_bytes':0}}
 (source/'manifest.json').write_bytes(m.encoded(manifest))
 return source


class AuditTests(unittest.TestCase):
 def test_describe_no_sdk_and_no_device(self):
  code="import sys;from perfcollectios.frame_ownership_audit import describe;assert not any(n.startswith('pymobiledevice3') for n in sys.modules);assert describe()['app_fps']=='not_proven'"
  r=subprocess.run([sys.executable,'-B','-c',code],capture_output=True,text=True,timeout=10)
  self.assertEqual(r.returncode,0,r.stderr)
  r=subprocess.run([sys.executable,'-B','tools/analyze_frame_ownership_audit.py'],capture_output=True,text=True,timeout=10)
  self.assertEqual(json.loads(r.stdout)['mode'],'describe')

 def test_joint_format_type_width_and_float_bool_rejection(self):
  symbols=m.SPECS['ImageQueueInsert'][:2]+('ImageQueueInsert',)
  args=[argument(65),argument(.1,'fixed-decimal'),argument(0),argument(1)]
  self.assertEqual(m.fields(symbols,INSERT,args)[1],'exact_profile_fields')
  for arg in (argument(65.0,'fixed-decimal'),argument(True),argument(-1),argument(2**32),argument(65,'string')):
   self.assertEqual(m.fields(symbols,INSERT,[arg]+args[1:])[1],'field_type_or_width')
  self.assertEqual(m.fields(symbols,INSERT+' ',args)[1],'unregistered_format')
  self.assertEqual(m.fields(('different',symbols[1],symbols[2]),INSERT,args)[1],'unregistered_format')
  self.assertEqual(m.fields(symbols,INSERT,args[:-1])[1],'argument_layout')

 def test_same_number_other_pid_refutes_exclusive_observation_only(self):
  rows=[observation(),observation(200,order=2),observation(70,name='ImageQueueSample',order=3)]
  a,result=audit(rows)
  predicate=next(x for x in result['matrix'] if x['hypothesis']=='value_has_only_target_client_observations')
  self.assertEqual(predicate['result'],'refuted')
  self.assertEqual(predicate['counterexamples'][0]['pid'],200)
  self.assertEqual(result['candidates'][0]['status'],'unproven_candidate')
  self.assertFalse(result['candidates'][0]['independent_shared_namespace_verified'])

 def test_unrelated_namespace_identifier_collision_does_not_destroy_surface_candidate(self):
  other=observation(200,order=3);other.update(symbols=('other','namespace','unrelated'),fields={},field_status='unregistered_symbol')
  a,result=audit([observation(),observation(70,name='ImageQueueSample',order=2),other])
  predicates=[x for x in result['matrix'] if x['hypothesis']=='raw_identifier_selects_single_observed_emitter_namespace']
  self.assertEqual(predicates[0]['result'],'refuted')
  self.assertEqual(result['candidates'][0]['status'],'unproven_candidate')

 def test_one_queue_many_surfaces_refutes_unique_drawable_not_queue(self):
  a,result=audit([observation(surface=65),observation(surface=18,order=2)])
  predicate=next(x for x in result['matrix'] if x['hypothesis']=='raw_queue_identifier_selects_single_surface_or_drawable')
  self.assertEqual(predicate['result'],'refuted')
  self.assertEqual({x['value'] for x in predicate['examples']},{18,65})

 def test_same_pid_different_queue_or_generation_remains_lifecycle_unknown(self):
  for second in (observation(queue=b'other',order=2),observation(generation=1,order=2)):
   a,result=audit([observation(),second,observation(70,name='ImageQueueSample',order=3)])
   self.assertTrue(any(x['hypothesis']=='surface_alone_selects_one_observed_queue_generation_context' and x['result']=='refuted' for x in result['matrix']))
   self.assertTrue(all(not c['lifecycle_verified'] for c in result['candidates']))

 def test_different_path_and_scope_retained_without_instance_binding(self):
  a,result=audit([observation(),observation(path='/OtherImage',scope='6f74686572',order=2),observation(70,name='ImageQueueSample',order=3)])
  self.assertEqual(len(a.processes),3)
  self.assertTrue(all(not c['actual_presentation_verified'] for c in result['candidates']))

 def test_no_other_client_is_coverage_insufficient(self):
  a,result=audit([observation(),observation(70,name='ImageQueueSample',order=2)])
  self.assertEqual(next(x for x in result['matrix'] if x['hypothesis']=='value_has_only_target_client_observations')['result'],'coverage_insufficient')
  self.assertEqual(result['candidates'][0]['status'],'unproven_candidate')

 def test_shared_metadata_full_9_bytes_not_truncated(self):
  a,result=audit([observation(),observation(name='CAMetalLayerMetadata',queue=b'\xb1\x01\0\0abcdX',order=2)])
  self.assertEqual(result['target_identifiers'][1]['identifier']['length'],9)
  p=next(x for x in result['matrix'] if x['hypothesis']=='queue_and_shared_metadata_have_identical_full_identifier_bytes')
  self.assertEqual(p['result'],'refuted')
  self.assertFalse(result['independent_connection_fields']['recognized_shared_namespace_bridge'])

 def test_legitimate_shared_values_never_upgrade_presentation_or_generation_bridge(self):
  a,result=audit([observation(generation=7),observation(70,name='ImageQueueSample',generation=7,order=2)])
  self.assertFalse(result['candidates'][0]['actual_presentation_verified'])
  self.assertIn('not equated',result['candidates'][0]['generation_bridge'])

 def test_invalid_fields_do_not_create_objects(self):
  row=observation();row.update(fields={},field_status='field_type_or_width')
  a,result=audit([row])
  self.assertEqual(result['target_surface_values'],[])
  self.assertTrue(a.omitted['unsupported_profile_rows'])

 def test_object_pid_id_and_format_quotas_make_coverage_insufficient(self):
  cases=[m.Limits(objects=1),m.Limits(pids=1),m.Limits(candidate_ids=1),m.Limits(formats=1),m.Limits(contexts=1),m.Limits(target_surfaces=1)]
  rows=[observation(surface=65),observation(surface=18,queue=b'new',order=2),observation(70,name='ImageQueueSample',order=3)]
  for limits in cases:
   with self.subTest(limits=limits):
    a,result=audit(rows,limits);self.assertTrue(a.omitted)
    self.assertTrue(any(x['result']=='coverage_insufficient' for x in result['matrix']))

 def test_out_of_order_is_not_sorted_or_made_into_lifecycle(self):
  a,result=audit([observation(order=2),observation(order=1)])
  self.assertEqual(a.omitted['source_order_anomaly'],1)

 def test_reader_hash_and_module_cache_restored(self):
  with patch.object(m,'READER_SHA','0'*64),self.assertRaises(m.AuditError):
   with m.reviewed_reader():pass
  sentinel=object();key='perfcollectios._ownership_reviewed_reader'
  with patch.dict(sys.modules,{key:sentinel}):
   with m.reviewed_reader() as reader:self.assertIsNot(reader,sentinel)
   self.assertIs(sys.modules[key],sentinel)

 def test_existing_output_and_invalid_pid_rejected(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);source=fixture(root);out=root/'out';out.mkdir()
   with self.assertRaises(ValueError):m.analyze(source,100,out)
   with self.assertRaises(ValueError):m.analyze(source,True,root/'new')

 def test_two_pass_mismatch_and_source_mutation_fail(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);source=fixture(root)
   with patch.object(m,'replay',side_effect=[iter([observation()]),iter([observation(surface=18)])]):r=m.analyze(source,100,root/'mismatch')
   self.assertEqual(r['error']['code'],'replay_mismatch')
   def replay(*args):
    (source/'payloads.bin').write_bytes(b'changed');yield observation()
   with patch.object(m,'replay',replay):r=m.analyze(source,100,root/'changed')
   self.assertEqual(r['error']['code'],'source_changed')

 def test_scan_limit_and_summary_survive_details_budget(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);source=fixture(root)
   with patch.object(m,'replay',side_effect=lambda *args:iter([observation()])):
    r=m.analyze(source,100,root/'scan',limits=m.Limits(scan_rows=1))
   self.assertEqual(r['analysis_status'],'coverage_insufficient')
   with patch.object(m,'replay',side_effect=lambda *args:iter([observation()])):
    r=m.analyze(source,100,root/'bytes',limits=m.Limits(output_bytes=4096,reserve_bytes=4096))
   self.assertEqual(r['analysis_status'],'coverage_insufficient')
   self.assertTrue(r['source_files_unchanged'])
   self.assertLessEqual(sum(p.stat().st_size for p in (root/'bytes').iterdir()),4096)

 def test_wrong_ref_digest_and_noncontinuous_extent_rejected(self):
  for corrupt in ('sha','extent'):
   with self.subTest(corrupt=corrupt),tempfile.TemporaryDirectory() as temp:
    root=Path(temp);source=fixture(root)
    entry=json.loads((source/'payloads.jsonl').read_bytes())
    if corrupt=='sha':entry['raw_ref']['sha256']='0'*64
    else:entry['raw_ref']['offset']=1
    index=m.encoded(entry);(source/'payloads.jsonl').write_bytes(index)
    manifest=json.loads((source/'manifest.json').read_bytes());manifest['durability']['confirmed_index_bytes']=len(index)
    (source/'manifest.json').write_bytes(m.encoded(manifest))
    result=m.analyze(source,100,root/'out')
    self.assertEqual(result['analysis_status'],'error')

 def test_real_raw_all_pids_candidates_counterexamples_refs_no_connection(self):
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  with tempfile.TemporaryDirectory() as temp,patch.object(Tap,'_service_ref',side_effect=AssertionError('No connection')) as connect:
   output=Path(temp)/'out';r=m.analyze(SOURCE,3040,output);connect.assert_not_called()
   self.assertEqual(r['passes'],[23879,23879]);self.assertEqual(r['analysis_status'],'completed')
   self.assertEqual(r['pass_fingerprints'][0],r['pass_fingerprints'][1])
   self.assertEqual(len({p['pid'] for p in r['processes']}),55)
   a=json.loads((output/'audit.json').read_bytes());self.assertEqual(a['target_surface_values'],[18,65,178])
   self.assertEqual(len(a['candidates']),6);self.assertEqual(a['supported_other_client_emitter_count'],0)
   self.assertIn('event_type',a['object_groups'][0]['samples'][0])
   self.assertTrue(any(x['identifier']['length']==9 and x['pid'] not in (70,3040) for x in a['raw_identifier_contexts']))
   self.assertEqual(r['counts']['empty_contributors'],595)
   self.assertTrue(any(x['result']=='refuted' and x.get('surface_values')==[18,65,178] for x in a['matrix']))
   self.assertEqual(r['source_status']['derivation_status'],'failed');self.assertTrue(r['source_files_unchanged'])
   checked=set()
   def refs(value):
    if isinstance(value,list):
     for item in value:refs(item)
    elif isinstance(value,dict):
     if 'payload_ref' in value:
      ref=value['payload_ref'];key=(ref['offset'],ref['length'],ref['sha256'])
      if key not in checked:
       with (SOURCE/'payloads.bin').open('rb') as stream:stream.seek(ref['offset']);raw=stream.read(ref['length'])
       self.assertEqual(hashlib.sha256(raw).hexdigest(),ref['sha256']);checked.add(key)
     for item in value.values():refs(item)
   refs(a);refs(r);self.assertTrue(checked)
   self.assertLessEqual(sum(p.stat().st_size for p in output.iterdir()),8*1024**2)


if __name__=='__main__':unittest.main()
