"""Schema 2 retention, direct derivation and SDK-free permanent verification."""
import copy
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from perfcollectios.continuous_contract import DEFAULT_RAW_RETENTION_BYTES,PROJECTION_REF_ENCODING,validate_request
from perfcollectios.continuous_lean import LeanArchive,RawWindow
from perfcollectios import continuous_verify
from perfcollectios.continuous_verify import LEAN_FILES,_ReferenceReader,_reference_bytes,iter_delivery_points,verify_archive
from perfcollectios.continuous_storage import SourceArchive
from perfcollectios.continuous_projection import Frames
import test_continuous_sdk as sdk
from test_continuous_storage import request


class ReferenceReaderTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.leaf=self.root/'segments'/'sysmon'/'000000'/'projections.jsonl'
        self.leaf.parent.mkdir(parents=True)
        self.leaf.write_bytes(b'one\ntwo\n')
        self.ref={'run_id':'sample','source':'sysmon','segment_id':0,'file':self.leaf.name,
                  'source_seq':1,'offset':0,'length':4,'sha256':hashlib.sha256(b'one\n').hexdigest()}

    def read(self,reader,**overrides):
        return _reference_bytes(reader,'sample',self.ref|overrides,LEAN_FILES,True)

    def test_reuses_handle_but_validates_each_reference_and_releases_on_error(self):
        with self.assertRaisesRegex(ValueError,'physical SHA'), closing(_ReferenceReader(self.root)) as reader:
            self.assertEqual(self.read(reader),b'one\n')
            with patch.object(Path,'open',side_effect=AssertionError('Cached range reopened')):
                self.assertEqual(self.read(reader,offset=4,source_seq=2,
                                           sha256=hashlib.sha256(b'two\n').hexdigest()),b'two\n')
                for fields in ({'file':'../projections.jsonl'},{'offset':-1},{'source_seq':False},
                               {'segment_id':False},{'run_id':'different'}):
                    with self.subTest(fields=fields), self.assertRaises(ValueError):
                        self.read(reader,**fields)
            _,_,_,handle=next(iter(reader.files.values()))
            with self.leaf.open('r+b',buffering=0) as stream:
                stream.seek(4)
                stream.write(b'bad\n')
            self.read(reader,offset=4,source_seq=2,sha256=hashlib.sha256(b'two\n').hexdigest())
        self.assertTrue(handle.closed)

    def test_eviction_closes_handle_and_reopen_rechecks_directory_and_leaf(self):
        sibling=self.leaf.parent/'observations.jsonl'
        sibling.write_bytes(b'one\n')
        with closing(_ReferenceReader(self.root,limit=1)) as reader:
            self.read(reader)
            _,_,_,first=next(iter(reader.files.values()))
            self.read(reader,file=sibling.name)
            self.assertTrue(first.closed)
            self.assertEqual(len(reader.files),1)
            self.leaf.unlink()
            self.leaf.mkdir()
            with self.assertRaisesRegex(ValueError,'Evidence file link'):
                self.read(reader)

    def test_cached_handle_does_not_hide_ancestor_or_leaf_replacement(self):
        original_identity=continuous_verify._path_identity
        (self.leaf.parent/'observations.jsonl').write_bytes(b'one\n')
        for changed in (self.leaf.parent.parent,self.leaf):
            with self.subTest(changed=changed), closing(_ReferenceReader(self.root)) as reader:
                self.read(reader)
                def replacement_identity(path,*,directory=False):
                    device,inode=original_identity(path,directory=directory)
                    return device,inode+1 if path==changed else inode
                with patch.object(continuous_verify,'_path_identity',replacement_identity):
                    with self.assertRaisesRegex(ValueError,'Evidence path changed'):
                        self.read(reader)
                    if changed!=self.leaf:
                        with self.assertRaisesRegex(ValueError,'Evidence directory changed'):
                            self.read(reader,file='observations.jsonl')

    def test_rejects_reparse_directory_even_when_target_contains_the_expected_file(self):
        original=self.leaf.parent
        other=original.with_name('relocated')
        original.rename(other)
        if os.name=='nt':
            result=subprocess.run(['cmd.exe','/d','/c','mklink','/J',str(original),str(other)],
                                  capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode:
                self.skipTest('Junction creation unavailable')
            self.addCleanup(os.rmdir,original)
        else:
            original.symlink_to(other,target_is_directory=True)
        with closing(_ReferenceReader(self.root)) as reader:
            with self.assertRaisesRegex(ValueError,'directory link/reparse'):
                self.read(reader)


class LeanTests(unittest.TestCase):
    def test_contract_keeps_versions_distinct(self):
        original=request()
        for capacity in (DEFAULT_RAW_RETENTION_BYTES,16*1024**2,32*1024**2):
            value=copy.deepcopy(original);value['continuous'].update(schema_version=2,raw_retention_bytes=capacity)
            self.assertEqual(validate_request(value),value)
        for version,capacity,mode in ((1,16*1024**2,'capture'),(2,1,'capture'),(2,True,'capture'),(2,16*1024**2,'receive_diagnostic')):
            value=copy.deepcopy(original);value['continuous'].update(schema_version=version,raw_retention_bytes=capacity,mode=mode)
            with self.assertRaises(ValueError):validate_request(value)
        value=copy.deepcopy(original);value['continuous']['schema_version']=2
        with self.assertRaises(ValueError):validate_request(value)
        value=copy.deepcopy(original);value['continuous']['delivery_encoding']=PROJECTION_REF_ENCODING
        with self.assertRaises(ValueError):validate_request(value)
        value['continuous'].update(schema_version=2,raw_retention_bytes=DEFAULT_RAW_RETENTION_BYTES)
        self.assertEqual(validate_request(value),value)
        value['continuous']['delivery_encoding']='unknown'
        with self.assertRaises(ValueError):validate_request(value)

    def ring(self,path,capacity):
        value=request();value['continuous'].update(schema_version=2,raw_retention_bytes=16*1024**2)
        archive=LeanArchive(path,value);archive.raw_window.close()
        archive.raw_window=RawWindow(archive,capacity)
        return archive

    def test_cross_tail_six_four_six_five_evicts_overlapping_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive=self.ring(Path(tmp)/'capture',10)
            ring=archive.raw_window
            for seq,size in enumerate((6,4,6,5),1):
                raw=bytes([seq])*size
                ring.append('app_frames',seq,'data',seq,raw,hashlib.sha256(raw).hexdigest())
            self.assertFalse((archive.root/'raw-window.bin').exists())
            self.assertEqual([item['source_seq'] for item in ring.entries],[4])
            ring.finalize()
            self.assertLessEqual((archive.root/'raw-window.bin').stat().st_size,10)
            self.assertEqual((archive.root/'raw-window.bin').read_bytes()[:5],bytes([4])*5)
            archive.close()

    def test_variable_record_wrap_keeps_only_valid_physical_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive=self.ring(Path(tmp)/'capture',97);ring=archive.raw_window
            randomizer=random.Random(123)
            for seq in range(2000):
                raw=bytes([seq%256])*randomizer.randint(1,70)
                ring.append('sysmon',seq+1,'data',seq,raw,hashlib.sha256(raw).hexdigest())
                self.assertLessEqual(sum(item['length'] for item in ring.entries),97)
            ring.finalize();raw=(archive.root/'raw-window.bin').read_bytes()
            for item in ring.entries:
                self.assertEqual(hashlib.sha256(raw[item['offset']:item['offset']+item['length']]).hexdigest(),item['sha256'])
            self.assertGreater(ring.written,97)
            self.assertLessEqual(len(raw),97)
            archive.close()

    def scenario(self,*,capacity=16*1024**2,drop_window=False,recover_tail=False,reference_delivery=False):
        original=sdk.request;manifest=sdk.run_continuous_metrics_owned
        observed={};finish=LeanArchive.final_manifest
        def req():
            value=original();value['continuous'].update(schema_version=2,raw_retention_bytes=capacity)
            if reference_delivery:value['continuous']['delivery_encoding']=PROJECTION_REF_ENCODING
            return value
        def final(archive,receipt):
            finish(archive,receipt)
            observed['verified']=verify_archive(archive.root)
            observed['expanded']=list(iter_delivery_points(archive.root))
            if reference_delivery:
                stored=next(archive.root.glob('delivery/*/points.jsonl'))
                self.assertEqual(set(json.loads(stored.read_bytes().splitlines()[0])),{'seq','projection'})
                handles=[]
                original_open=Path.open
                def record_open(path,*args,**kwargs):
                    handle=original_open(path,*args,**kwargs)
                    if path.name=='projections.jsonl' and kwargs.get('buffering')==0:
                        handles.append(handle)
                    return handle
                with patch.object(Path,'open',record_open):
                    with closing(iter_delivery_points(archive.root)) as points:
                        next(points)
                        self.assertTrue(handles)
                        self.assertTrue(all(not handle.closed for handle in handles))
                    self.assertTrue(all(handle.closed for handle in handles))
            observed['schema']={}
            for path in archive.root.glob('segments/*/*/source-status.jsonl'):
                rows=[json.loads(line) for line in path.read_bytes().splitlines()]
                if rows and rows[0]['kind']=='source_schema':observed['schema'][path.parts[-3]]=rows[0]['schema']
            observed['selected_events']=list(archive.root.glob('segments/*/*/selected-events.jsonl'))
            code="import sys;sys.path.insert(0,"+repr(str(Path(__file__).resolve().parents[1]/'src'))+");from perfcollectios.continuous_verify import verify_archive;print(verify_archive("+repr(str(archive.root))+" )['status'])"
            completed=subprocess.run([sys.executable,'-S','-c',code],capture_output=True,check=True,text=True)
            observed['sdk_free']=completed.stdout.strip()
            if drop_window:
                (archive.root/'raw-window.bin').unlink()
                (archive.root/'raw-window-index.json').unlink()
                observed['without_window']=verify_archive(archive.root)
            if recover_tail:
                catalog=archive.root/'segments.jsonl'
                rows=[json.loads(line) for line in catalog.read_bytes().splitlines()]
                last=max(row['segment_id'] for row in rows if row['source']=='delivery')
                rows=[row for row in rows if not (row['source']=='delivery' and row['segment_id']==last)]
                from perfcollectios.continuous_codec import packed
                catalog.write_bytes(b''.join(packed(row) for row in rows))
                with (archive.root/'delivery'/f'{last:06d}'/'acknowledgements.jsonl').open('ab') as stream:stream.write(b'{')
                observed['recovered']=verify_archive(archive.root,expect_complete=False)
                if reference_delivery:
                    path=archive.root/'delivery'/f'{last:06d}'/'points.jsonl'
                    records=path.read_bytes().splitlines(keepends=True)
                    broken=json.loads(records[0]);broken['projection']['sha256']='0'*64
                    path.write_bytes(packed(broken)+b''.join(records[1:]))
                    with self.assertRaisesRegex(ValueError,'physical SHA'):
                        verify_archive(archive.root,expect_complete=False)

        with patch.object(sdk,'request',req),patch.object(LeanArchive,'final_manifest',final), \
             patch.object(SourceArchive,'read_next',side_effect=AssertionError('v2 must not read full raw back')):
            result,points,_=sdk.MultiSDKTests().run_case()
        return result,points,observed

    def test_four_owned_sources_use_permanent_refs_and_sdk_free_verification(self):
        result,points,observed=self.scenario()
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(observed['verified']['ACKs'],len(points))
        self.assertEqual(observed['sdk_free'],'verified_derived_complete')
        self.assertEqual(observed['selected_events'],[])
        for point in points:
            self.assertEqual(point['format'],'ios-continuous-point-v2')
            self.assertIn('observations',point['evidence_refs'])
            self.assertNotIn('native',point['evidence_refs'])
            self.assertTrue(all(ref['file']!='raw-window.bin' for ref in point['evidence_refs']['observations']))
        schema=observed['schema']['sysmon']['tap_config']
        self.assertEqual(schema['sysAttrs'],sdk.SYSTEM_ATTRS)
        self.assertEqual(schema['procAttrs'],sdk.ATTRS)

    def test_default_32_mib_window_is_optional_for_permanent_history(self):
        result,points,observed=self.scenario(capacity=32*1024**2,drop_window=True)
        self.assertEqual(result['status'],'stopped')
        self.assertEqual(observed['without_window']['points'],len(points))
        self.assertEqual(observed['without_window']['raw_window_status'],'not_present')

    def test_unsealed_acknowledged_tail_is_recoverable_with_partial_last_ack(self):
        result,points,observed=self.scenario(recover_tail=True)
        self.assertEqual(result['status'],'stopped')
        self.assertEqual(observed['recovered']['points'],len(points))
        self.assertEqual(observed['recovered']['ACKs'],len(points))
        self.assertGreater(observed['recovered']['confirmed_tail_points_recovered'],0)

    def test_reference_delivery_expands_exact_points_and_recovers_without_raw(self):
        result,points,observed=self.scenario(capacity=DEFAULT_RAW_RETENTION_BYTES,drop_window=True,
            recover_tail=True,reference_delivery=True)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(observed['verified']['raw_retention_bytes'],DEFAULT_RAW_RETENTION_BYTES)
        self.assertEqual(observed['expanded'],[{'seq':seq,'point':point} for seq,point in enumerate(points)])
        self.assertEqual(observed['without_window']['ACKs'],len(points))
        self.assertEqual(observed['recovered']['ACKs'],len(points))
        self.assertGreater(observed['recovered']['confirmed_tail_points_recovered'],0)

    def test_v2_selected_events_skip_serialization_but_keep_argument_validation(self):
        source=types.SimpleNamespace(archive=types.SimpleNamespace(config={'schema_version':2,'limits':{'max_native_event_rows':10}},
            budget=types.SimpleNamespace(count=lambda *args:1)))
        frame=object.__new__(Frames);frame.source=source;frame.projector=types.SimpleNamespace(current={'source_seq':1})
        frame.expected={};frame.orphans={};frame.argument_matches=0;frame.argument_mismatches=0
        with patch('perfcollectios.continuous_projection.packed',side_effect=AssertionError('event serialization')):
            with patch('perfcollectios.continuous_projection.stats.join_key',return_value='key'):
                frame.selected({'role':'argument','native':{'argument_index':1,'raw_value':'raw'}})
        self.assertEqual(frame.orphans,{('key',1):'raw'})

if __name__=='__main__':unittest.main()
