"""Long-session requests must not inherit fixed short-probe assumptions."""
import copy
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from ios_continuous_contract import PROFILE, validate_request, parent_deadline_seconds


def request():
    return {'profile':PROFILE,'continuous':{
        'schema_version':1,'run_id':'test-long-1','mode':'capture','duration_s':3600,
        'startup_timeout_s':20,'stop_grace_s':5,'derive_grace_s':10,
        'finalize_grace_s':10,'parent_reap_grace_s':5,
        'sources':{s:{'enabled':True,'required':s in ('app_frames','sysmon'),
                      'interval_ms':None if s=='app_frames' else 1000}
                   for s in ('app_frames','sysmon','network','graphics')},
        'storage':{'max_archive_bytes':16*1024**3,'max_data_bytes':12*1024**3,
            'min_free_bytes':2*1024**3,'finalization_reserve_bytes':16*1024**2,
            'segment_max_data_bytes':64*1024**2,'segment_max_messages':4096,
            'segment_target_duration_s':60,'max_segments':512},
        'limits':{'max_source_messages':2000000,'max_wire_bytes':16*1024**3,
            'max_wire_fragments':4000000,'max_selected_rows':1000000,
            'max_native_event_rows':1000000,'max_windows':100000,'max_points':120000},
        'freshness':{'warn_observation_to_ack_s':2,'max_observation_to_ack_s':5,
            'max_oldest_pending_age_s':5,'max_backlog_data_bytes':64*1024**2,'violation_grace_s':1}}}


class ContinuousContractTests(unittest.TestCase):
    def test_deadline_tracks_duration_and_all_cleanup_phases(self):
        value=request()
        self.assertEqual(parent_deadline_seconds(value),3650)
        value['continuous']['duration_s']=1800
        self.assertEqual(parent_deadline_seconds(value),1850)
        value['continuous']['stop_grace_s']=9
        self.assertEqual(parent_deadline_seconds(value),1854)

    def test_owned_copy_round_trips_without_changing_source(self):
        value=request();result=validate_request(json.loads(json.dumps(value)))
        result['continuous']['sources']['sysmon']['interval_ms']=2000
        self.assertEqual(value['continuous']['sources']['sysmon']['interval_ms'],1000)

    def test_fps_only_and_disabled_required_sources_are_not_multi_metric_ready(self):
        for source in ('app_frames','sysmon'):
            for field in ('enabled','required'):
                value=request();value['continuous']['sources'][source][field]=False
                with self.subTest(source=source,field=field),self.assertRaises(ValueError):validate_request(value)

    def test_non_finite_boolean_negative_and_unknown_limits_fail_before_capture(self):
        for bad in (True,0,-1,1.5,float('inf'),2**53):
            value=request();value['continuous']['limits']['max_points']=bad
            with self.subTest(bad=bad),self.assertRaises(ValueError):validate_request(value)
        for bad in (True,float('nan'),float('inf'),-1):
            value=request();value['continuous']['freshness']['max_oldest_pending_age_s']=bad
            with self.subTest(bad=bad),self.assertRaises(ValueError):validate_request(value)
        value=request();value['continuous']['limits']['hidden_limit']=1
        with self.assertRaises(ValueError):validate_request(value)

    def test_native_row_limit_respects_actual_c_field_width(self):
        value=request();value['continuous']['limits']['max_selected_rows']=2**32
        with self.assertRaisesRegex(ValueError,'native field width'):validate_request(value)

    def test_storage_and_point_budgets_are_consistent_across_sources_and_segments(self):
        cases=(('limits','max_points',10),('storage','max_segments',1),
            ('storage','max_archive_bytes',12*1024**3),('limits','max_wire_bytes',1),
            ('storage','segment_max_messages',3000000),('storage','segment_max_data_bytes',13*1024**3))
        for section,name,bad in cases:
            value=request();value['continuous'][section][name]=bad
            with self.subTest(name=name),self.assertRaises(ValueError):validate_request(value)

    def test_frames_are_event_driven_and_optional_sources_can_explicitly_disable(self):
        value=request();value['continuous']['sources']['app_frames']['interval_ms']=1000
        with self.assertRaisesRegex(ValueError,'event-driven'):validate_request(value)
        value=request();value['continuous']['sources']['graphics']['enabled']=False
        self.assertFalse(validate_request(value)['continuous']['sources']['graphics']['enabled'])

    def test_schema_identity_and_freshness_cannot_be_ambiguous(self):
        for field,bad in (('schema_version',True),('run_id','../escape'),('mode','retry')):
            value=request();value['continuous'][field]=bad
            with self.subTest(field=field),self.assertRaises(ValueError):validate_request(value)
        value=request();value['continuous']['freshness']['warn_observation_to_ack_s']=6
        with self.assertRaisesRegex(ValueError,'warning'):validate_request(value)


if __name__ == '__main__':unittest.main()
