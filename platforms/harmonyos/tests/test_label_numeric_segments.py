"""Synthetic labels using the minimal shape of the saved real bm response.

No real installed-app inventory or private labels are embedded here.
"""
from dataclasses import asdict
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'src'),str(ROOT/'tools')]
from perfcollectharmony.app_labels import parse_label_details,diagnose_label_response,label_projection,is_label_bundle_name
from perfcollectharmony.hdc import CommandResult,build_pid_stream_command
from perfcollectharmony.sampling import PACKAGE_RE,build_command,SamplingError
from inspect_app_labels import inspect_saved_response


def saved(rows,**flags):
    return CommandResult(('synthetic-no-device','bm dump -a -l'),0,json.dumps(rows,ensure_ascii=False),'',**flags)


class LabelNumericSegmentTests(unittest.TestCase):
    def test_numeric_segments_coexist_with_regular_wechat_literal(self):
        rows=[{'bundleName':'cn.authbox.2fa','label':'合成数字段名称'},
              {'bundleName':'com.atomicservice.123456789','label':'合成原子服务名称'},
              {'bundleName':'com.tencent.wechat','label':'微信'}]
        result=diagnose_label_response(saved(rows))
        self.assertEqual(('resolved',3,3),(result['status'],result['record_count'],result['resolved_count']))
        app=label_projection([{'package':'com.tencent.wechat'}],result['labels'],diagnostics=result)[0]
        self.assertEqual('微信',app['display_name'])
        self.assertEqual('合成数字段名称',result['labels']['cn.authbox.2fa'])

    def test_readonly_inspector_matches_numeric_segment_package(self):
        payload={'evidence':{'labels':asdict(saved([{'bundleName':'cn.authbox.2fa','label':'合成数字段名称'}]))}}
        result=inspect_saved_response(payload,'cn.authbox.2fa')
        self.assertEqual('合成数字段名称',result['package_result']['label'])
        self.assertTrue(is_label_bundle_name('com.atomicservice.123456789'))
        with self.assertRaises(ValueError):inspect_saved_response(payload,'cn.authbox.2fa;id')

    def test_invalid_duplicate_and_bounded_response_still_fail_as_a_whole(self):
        for package in ('cn.authbox.2fa;id','cn.authbox.$(id)','cn.authbox.`id`','cn.authbox.2fa&x',
                        'cn.authbox.2fa x','cn.authbox.2fa\n','cn.authbox..2fa','cn.authbox/2fa',
                        'cn.authbox.2fa\x00','cn.'+'a'*255,None,42):
            with self.subTest(package=package):
                self.assertFalse(is_label_bundle_name(package))
                with self.assertRaises(ValueError):parse_label_details(saved([
                    {'bundleName':'com.tencent.wechat','label':'微信'},
                    {'bundleName':package,'label':'合成坏输入'}]).stdout)
        row={'bundleName':'cn.authbox.2fa','label':'合成名称'}
        for rows in ([row,row],[row]*4097):
            with self.assertRaises(ValueError):parse_label_details(saved(rows).stdout)

    def test_resources_and_bad_label_encoding_remain_null(self):
        rows=[{'bundleName':'org.example.1','label':'$string:app_name'},
              {'bundleName':'org.example.2','labelId':1234},
              {'bundleName':'org.example.3','label':'坏\ufffd名'},
              {'bundleName':'org.example.4','label':'坏\x00名'},
              {'bundleName':'org.example.5','label':'  '},
              {'bundleName':'com.tencent.wechat','label':'微信'}]
        result=diagnose_label_response(saved(rows))
        self.assertEqual(('partial',1),(result['status'],result['resolved_count']))
        for index,reason in enumerate(('unresolved_resource_reference','unresolved_resource_id',
                'label_contains_replacement_character','label_contains_control_character','label_empty'),1):
            package='org.example.'+str(index)
            self.assertIsNone(result['labels'][package]);self.assertEqual(reason,result['issues'][package]['reason'])

    def test_command_target_validation_remains_stricter_and_rejects_injection(self):
        for package in ('cn.authbox.2fa','com.atomicservice.123456789'):
            self.assertTrue(is_label_bundle_name(package));self.assertIsNone(PACKAGE_RE.fullmatch(package))
            with self.assertRaises(SamplingError):build_command(package,5)
            with self.assertRaises(ValueError):build_pid_stream_command(123,5,include_fps=True,package=package)
        for package in ('com.example.app;id','com.example.$(id)'):
            with self.assertRaises(SamplingError):build_command(package,5)

    def test_complete_looking_numeric_labels_never_override_bad_transport(self):
        for flags in ({'timed_out':True},{'output_limited':True},{'output_complete':False}):
            result=diagnose_label_response(saved([{'bundleName':'cn.authbox.2fa','label':'合成名称'}],**flags))
            self.assertEqual({},result['labels']);self.assertEqual(0,result['resolved_count'])
