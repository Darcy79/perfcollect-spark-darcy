from copy import deepcopy
from pathlib import Path
import json
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'src'),str(ROOT/'tools')]
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_labels import AppLabelCache
from perfcollectharmony.hdc import HdcClient,CommandResult
from build_bridge_fixtures import fake_runner


OPTIONS={'include_labels':True,'include_installed':True,'connection_scope':'catalog-test',
         'language_scope':'unverified','user_scope':'unverified'}


class InstalledAppCatalogTests(unittest.TestCase):
    def setUp(self):
        self.rows=[{'bundleName':'com.example.app','label':'合成运行应用'},
            {'bundleName':'org.example.closed','label':'合成未运行应用'},
            {'bundleName':'com.atomicservice.123456789','label':'合成数字段应用'}]
        self.commands=[];self.flags={};self.text=None;self.extra_ps='';self.fail_process=False
        def runner(argv,timeout):
            self.commands.append(argv)
            if argv[-1]=='bm dump -a -l':
                return CommandResult(tuple(argv),0,self.text if self.text is not None else json.dumps(self.rows),'',**self.flags)
            if argv[-1]=='ps -ef' and self.fail_process:return CommandResult(tuple(argv),1,'','synthetic ps failure')
            if argv[-1]=='ps -ef':return CommandResult(tuple(argv),0,'u0 123 1 0 0 0 0 com.example.app\n'+self.extra_ps,'')
            if argv[-1]=='aa dump -l':
                return CommandResult(tuple(argv),0,'AbilityRecord ID #1\nbundle name [com.example.app]\nstate #FOREGROUND\n','')
            return fake_runner('online')(argv,timeout)
        self.adapter=HarmonyAdapter(HdcClient('synthetic-no-device',runner=runner))

    def test_union_preserves_running_identity_and_observes_directory_without_extra_commands(self):
        result=self.adapter.apps('PHONE',**OPTIONS)
        self.assertEqual(('running_and_bm_label_catalog',3,1,3),tuple(result[k] for k in
            ('listing_scope','catalog_count','running_count','listed_count')))
        running=result['apps'][0]
        self.assertEqual(('com.example.app',[123],True,True),tuple(running[k] for k in ('package','pids','foreground','running')))
        closed=next(a for a in result['apps'] if a['package']=='org.example.closed')
        self.assertEqual(([],None,False),tuple(closed[k] for k in ('pids','foreground','running')))
        self.assertTrue(closed['capture_identity_supported'])
        numeric=result['apps'][2];self.assertFalse(numeric['capture_identity_supported'])
        self.assertEqual('capture_package_syntax_unsupported',numeric['capture_identity_reason'])
        self.assertEqual(4,len(self.commands));self.assertEqual(1,sum(c[-1]=='bm dump -a -l' for c in self.commands))

    def test_catalog_keeps_null_resource_names_and_nonunique_display_labels(self):
        self.rows += [{'bundleName':'org.example.1','label':'$string:app_name'},
                      {'bundleName':'org.example.2','labelId':123},
                      {'bundleName':'org.example.3','label':'合成未运行应用'}]
        result=self.adapter.apps('PHONE',**OPTIONS)
        self.assertEqual(6,result['catalog_count']);self.assertEqual(6,len(result['apps']))
        for package,reason in (('org.example.1','unresolved_resource_reference'),('org.example.2','unresolved_resource_id')):
            row=next(a for a in result['apps'] if a['package']==package)
            self.assertFalse(row['running']);self.assertIsNone(row['label'])
            self.assertEqual(package,row['display_name']);self.assertEqual(reason,row['label_metadata']['detail_reason'])

    def test_bad_duplicate_timeout_truncated_catalog_falls_back_to_running(self):
        for text,flags in (('{}',{}),(json.dumps([self.rows[0],self.rows[0]]),{}),
                (json.dumps(self.rows),{'output_limited':True}),
                (json.dumps(self.rows),{'timed_out':True}),
                ('warning: dump label failed due to the device not supporting bundle resource!',{})):
            self.text=text;self.flags=flags;result=self.adapter.apps('PHONE',**OPTIONS)
            self.assertEqual('complete',result['status']);self.assertEqual('running_only',result['listing_scope'])
            self.assertIsNone(result['catalog_count']);self.assertEqual(1,result['running_count'])
            self.assertEqual(1,len(result['apps']));self.assertEqual([123],result['apps'][0]['pids'])
            self.assertTrue(result['apps'][0]['running']);self.assertTrue(result['catalog_reason'])

    def test_default_false_keeps_existing_running_only_shape(self):
        options={k:v for k,v in OPTIONS.items() if k!='include_installed'}
        result=self.adapter.apps('PHONE',**options)
        self.assertEqual(1,len(result['apps']));self.assertNotIn('listing_scope',result)
        self.assertNotIn('running',result['apps'][0]);self.assertNotIn('capture_identity_supported',result['apps'][0])
        self.assertEqual([123],result['apps'][0]['pids'])

    def test_invalid_flag_combinations_fail_before_queries(self):
        for options in ({'include_installed':True},{**OPTIONS,'include_labels':False},
                        {**OPTIONS,'include_installed':1}):
            with self.assertRaises(ValueError):self.adapter.apps('PHONE',**options)
        self.assertEqual([],self.commands)

    def test_running_app_absent_from_labels_remains_in_union(self):
        self.extra_ps='u0 456 1 0 0 0 0 org.example.orphan\n'
        result=self.adapter.apps('PHONE',**OPTIONS)
        self.assertEqual((3,2,4),tuple(result[k] for k in ('catalog_count','running_count','listed_count')))
        row=next(a for a in result['apps'] if a['package']=='org.example.orphan')
        self.assertEqual([456],row['pids']);self.assertIsNone(row['foreground']);self.assertTrue(row['running'])
        self.assertEqual('package_not_in_label_response',row['label_metadata']['detail_reason'])

    def test_valid_cached_catalog_uses_same_scope_without_new_bm(self):
        cache=AppLabelCache()
        first=self.adapter.apps('PHONE',**OPTIONS,label_cache=cache)
        second=self.adapter.apps('PHONE',**OPTIONS,label_cache=cache)
        self.assertEqual(first['apps'],second['apps']);self.assertEqual(3,second['catalog_count'])
        self.assertEqual('cache_hit',second['label_query']['state']);self.assertNotIn('labels',second['evidence'])
        self.assertEqual(7,len(self.commands));self.assertEqual(1,sum(c[-1]=='bm dump -a -l' for c in self.commands))

    def test_empty_valid_catalog_is_not_failed_or_unknown_process_query(self):
        self.rows=[];result=self.adapter.apps('PHONE',**OPTIONS)
        self.assertEqual(('running_and_bm_label_catalog',0,1),tuple(result[k] for k in ('listing_scope','catalog_count','running_count')))
        self.assertIsNone(result['catalog_reason'])
        self.fail_process=True;result=self.adapter.apps('PHONE',**OPTIONS)
        self.assertEqual('failed',result['status']);self.assertEqual('unavailable',result['listing_scope'])
        self.assertIsNone(result['catalog_count']);self.assertIsNone(result['running_count'])

