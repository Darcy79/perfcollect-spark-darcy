import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src'),str(ROOT/'tests')]
from perfcollectios.frame_trace_domains import DomainPolicy,DomainAudit,DomainLimits,DomainError
from perfcollectios.frame_trace_attribution import FrameAttributor
from perfcollectios.frame_trace_decode import KdebugV2Decoder
from test_frame_trace_decode import make_trace,record
import test_frame_trace_decode as decoder_tests
from tools.review_frame_domains import review

TARGET={'pid':42,'app_id':'synthetic.app','process_instance':'native-instance-a'}

def event(debugid=0x31800318,ticks=100,*,cpuid=0,tid=7,args=(1,3398,100,0),seq=0):
    raw=record(debugid,ticks,tid=tid,args=args,cpuid=cpuid)
    dec=KdebugV2Decoder();value=dec.feed(make_trace([raw]))[0];dec.finish()
    value['record_seq']=seq;value['host_received_monotonic_ns']=10
    value['raw']['fragments']=[{'file':'trace.bin','offset':4096,'length':64,'chunk_seq':0,
                              'chunk_sha256':hashlib.sha256(raw).hexdigest()}]
    return value

def mapping(instance='native-instance-a',threads=(7,)):
    return {'snapshots':[{'host_monotonic_ns':0,'processes':[{'pid':42,'app_id':'synthetic.app',
            'process_instance':instance,'threads':list(threads)}]}],'covers_entire_capture_window':False}

def evaluator(policy=None,**kwargs):
    return FrameAttributor(mapping(),TARGET,source_domains=policy or DomainPolicy.synthetic(),execution='synthetic',**kwargs)


class DomainGateTests(unittest.TestCase):
    def test_equal_numeric_tid_across_domains_cannot_join(self):
        normal=event(cpuid=0);foreign=event(cpuid=20)
        self.assertEqual(normal['pid'],foreign['pid'])
        self.assertEqual(evaluator().evaluate(normal)['category'],'direct_process')
        self.assertEqual(evaluator().evaluate(foreign)['category'],'unknown')
        self.assertFalse(foreign['source_domain']['threadmap_join_allowed'])

    def test_missing_domain_definition_and_legacy_cpuid_are_explicit(self):
        value=event();plain=FrameAttributor(mapping(),TARGET)
        self.assertEqual(plain.evaluate(value)['reason'],'source_domain_not_reviewed_for_threadmap_join')
        legacy=event();legacy.pop('raw_cpuid');legacy.pop('raw_tid');legacy.pop('raw_args')
        self.assertEqual(evaluator().evaluate(legacy)['category'],'direct_process')

    def test_unverified_domain_blocks_pre_attached_render_correlation(self):
        value=event(cpuid=20)
        value['render_correlation']={'status':'verified','render_object_id':3398,'target_pid':42,
            'target_process_instance':'native-instance-a','start_native_ticks':0,'end_native_ticks':1000}
        value['source_domain']={'threadmap_join_allowed':True}
        self.assertEqual(evaluator().evaluate(value)['category'],'unknown')

    def test_raw_fields_are_preserved_and_conflicting_aliases_fail_closed(self):
        value=event();original=copy.deepcopy(value)
        evaluator().evaluate(value)
        for key in ('cpuid','tid','args','raw_cpuid','raw_tid','raw_args','raw'):
            self.assertEqual(value[key],original[key])
        value['raw_args']=[99,0,0,0]
        self.assertEqual(evaluator().evaluate(value)['category'],'unknown')

    def test_unknown_record_format_does_not_authorize_threadmap(self):
        value=event();value['raw']['format']='unknown'
        self.assertEqual(evaluator().evaluate(value)['category'],'unknown')

    def test_missing_identity_and_thread_mapping_still_block_known_cpu(self):
        value=event()
        for rows in (mapping(instance=None),mapping(threads=[])):
            e=FrameAttributor(rows,TARGET,source_domains=DomainPolicy.synthetic(),execution='synthetic')
            self.assertEqual(e.evaluate(value)['category'],'unknown')

    def test_synthetic_definition_cannot_be_used_for_device_capture(self):
        with self.assertRaises(ValueError):FrameAttributor(mapping(),TARGET,source_domains=DomainPolicy.synthetic())
        with self.assertRaises(DomainError):DomainPolicy(DomainPolicy.synthetic().description,execution='device_capture')

    def test_invalid_cpu_counts_duplicates_bool_and_budget(self):
        base=DomainPolicy.synthetic().description
        for change in ({'cpu_ids':[0,0]},{'cpu_ids':[True]},{'physical_cpus':2},{'cpu_ids':list(range(257))},
                       {'rule':'assume_all_large_cpu_ids_are_dcp'}):
            with self.assertRaises(DomainError):DomainPolicy({**base,**change},execution='synthetic')

    def test_observed_count_and_indices_do_not_certify_domain(self):
        desc={'schema':'frame-cpu-domains-v1','rule':'observed_cpu_indices_v1','cpu_ids':[0],
              'physical_cpus':1,'evidence':[{'file':'trace.bin','offset':9,'length':4,'sha256':'a'*64}]}
        self.assertFalse(DomainPolicy(desc).classify(event())['threadmap_join_allowed'])

    def test_reviewed_native_definition_requires_exact_applicable_scope(self):
        scope={'device_model':'fixture-model','os_version':'fixture-version'}
        desc={'schema':'frame-cpu-domains-v1','rule':'reviewed_native_cpu_ids_v1','format':'kdebug_v2_kd_buf',
            'cpu_ids':[0],'capture_scope':scope,'definition':{'status':'reviewed','source':'synthetic review of native-schema contract','sha256':'a'*64},
            'evidence':[{'file':'trace.bin','offset':9,'length':4,'sha256':'b'*64}]}
        with self.assertRaises(DomainError):DomainPolicy(desc,capture_scope={'device_model':'different'})
        with self.assertRaises(DomainError):DomainPolicy(desc,capture_scope=scope)
        policy=DomainPolicy(desc,capture_scope=scope,reviewed_native_authorized=True)
        self.assertTrue(policy.classify(event())['threadmap_join_allowed'])
        self.assertFalse(policy.classify(event(cpuid=20))['threadmap_join_allowed'])


class DomainAuditTests(unittest.TestCase):
    def audit(self,**kw):
        rows=[];instance=DomainAudit(DomainPolicy.synthetic(),target_pid=42,on_ledger=rows.append,
            event_loss={'status':'known'},input_complete=True,**kw)
        return instance,rows

    def test_lifecycle_birth_exit_reuse_retains_each_raw_edge(self):
        audit,rows=self.audit()
        for seq,(code,args) in enumerate(((0x07000004,(9,42,0,1)),(0x0700000c,(9,0,0,0)),(0x07000004,(9,99,0,2)))):
            audit.observe(event(code,100+seq,args=args,seq=seq))
        self.assertEqual(rows[-1]['generation'],1)
        self.assertEqual(rows[-1]['reason'],'tid_reuse_or_repeated_birth')
        self.assertIsNotNone(rows[-1]['previous_evidence']['fragments'])
        self.assertTrue(all(not row['eligible_for_attribution'] for row in rows))

    def test_conflicting_active_owner_and_exit_pid(self):
        audit,rows=self.audit()
        for seq,(code,tid,args) in enumerate(((0x07000004,7,(9,42,0,0)),(0x07000004,7,(9,99,0,0)),
                                             (0x07000010,9,(42,0,0,0)))):
            audit.observe(event(code,100+seq,tid=tid,args=args,seq=seq))
        issues=audit.finish()['issues']
        self.assertEqual(issues['conflicting_active_tid_owner'],1);self.assertEqual(issues['exit_pid_conflict'],1)

    def test_exec_is_instance_boundary_not_invented_pid_identity(self):
        audit,rows=self.audit()
        for seq in range(2):audit.observe(event(0x07000008,100+seq,args=(42,0,0,0),seq=seq))
        self.assertEqual(audit.process_generations[42],2)
        self.assertTrue(all(row['reason']=='exec_requires_new_native_instance_evidence' for row in rows))

    def test_unknown_source_and_qualifier_keep_uninterpreted_native_refs(self):
        audit,rows=self.audit()
        audit.observe(event(0x07000004,cpuid=20,args=(9,42,0,0)))
        audit.observe(event(0x07000005,ticks=101,args=(9,42,0,0),seq=1))
        self.assertFalse(rows[0]['state_transition_applied']);self.assertEqual(rows[0]['subject_raw_tid_candidate'],9)
        self.assertEqual(rows[1]['status'],'uninterpreted_string_or_qualifier')
        self.assertEqual(audit.finish()['lifecycle']['tracked_subjects'],0)

    def test_loss_order_regression_and_unknown_pre_history(self):
        audit,rows=self.audit()
        audit.observe(event(0x0700000c,args=(9,0,0,0)))
        self.assertEqual(rows[0]['reason'],'exit_without_observed_birth')
        audit.observe(event(0x07020008,ticks=101,seq=1))
        audit.observe(event(ticks=90,seq=0))
        result=audit.finish()
        self.assertTrue(result['quality_poisoned']);self.assertFalse(result['lifecycle']['full_window_coverage'])
        self.assertEqual(result['issues']['observed_loss_notification'],1)
        self.assertEqual(result['issues']['record_order_regression'],1)

    def test_pairs_do_not_cross_domains_or_establish_semantic_objects(self):
        audit,rows=self.audit()
        audit.observe(event(0x31800001,args=(1,2,3,4)))
        audit.observe(event(0x31800002,ticks=101,cpuid=20,args=(1,2,3,4),seq=1))
        audit.observe(event(0x31800002,ticks=102,args=(1,2,3,4),seq=2))
        pairs=[r for r in rows if r['kind']=='exact_argument_start_end_pair']
        self.assertEqual(len(pairs),1);self.assertFalse(pairs[0]['verified_object_edge'])
        self.assertEqual(audit.finish()['verified_app_object_binding_edges'],0)

    def test_ambiguous_starts_and_pair_capacity_are_visible(self):
        audit,rows=self.audit(limits=DomainLimits(pending_pairs=1))
        for seq,(code,args) in enumerate(((0x31800001,(1,2,3,4)),(0x31800001,(1,2,3,4)),
                                         (0x31800001,(9,2,3,4)),(0x31800002,(1,2,3,4)))):
            audit.observe(event(code,100+seq,args=args,seq=seq))
        issues=audit.finish()['issues']
        self.assertEqual(issues['ambiguous_repeated_exact_start'],1)
        self.assertEqual(issues['pair_tracking_budget_exhausted'],1)
        self.assertFalse(any(r['kind']=='exact_argument_start_end_pair' for r in rows))

    def test_numeric_argument_matches_have_refs_and_cannot_name_pid_or_context(self):
        audit,rows=self.audit()
        audit.observe(event());audit.observe(event(0x31800100,ticks=101,cpuid=20,seq=1))
        matches=[r for r in rows if r['kind']=='equal_raw_argument_value']
        self.assertEqual(len(matches),2)
        self.assertTrue(all(r['raw']['fragments'] and not r['verified_object_edge'] for r in matches))
        self.assertEqual([r['debugid'] for r in matches],[0x31800318,0x31800100])

    def test_cross_source_tuple_edges_are_bounded_and_never_verified_objects(self):
        audit,rows=self.audit(limits=DomainLimits(argument_groups=1))
        audit.observe(event())
        audit.observe(event(0x318004a0,ticks=101,cpuid=20,seq=1))
        audit.observe(event(ticks=102,args=(9,3398,100,0),seq=2))
        edges=[r for r in rows if r['kind']=='cross_source_equal_argument_tuple']
        self.assertEqual(len(edges),1);self.assertFalse(edges[0]['verified_object_edge'])
        self.assertEqual(edges[0]['other_evidence']['raw']['fragments'],event()['raw']['fragments'])
        self.assertEqual(audit.finish()['issues']['argument_group_tracking_budget_exhausted'],1)

    def test_event_key_value_state_and_ledger_limits(self):
        for limits,events in ((DomainLimits(events=1),[event(),event(ticks=101,seq=1)]),
            (DomainLimits(keys=1),[event(),event(cpuid=20,ticks=101,seq=1)]),
            (DomainLimits(candidate_values=1),[event(),event(ticks=101,args=(2,3398,100,0),seq=1)]),
            (DomainLimits(lifecycle_states=1),[event(0x07000004,args=(9,42,0,0)),event(0x07000004,ticks=101,args=(10,42,0,0),seq=1)]),
            (DomainLimits(ledger_records=1),[event(0x07000004,args=(9,42,0,0)),event(0x07000004,ticks=101,args=(9,42,0,0),seq=1)])):
            audit,_=self.audit(limits=limits)
            with self.assertRaises(DomainError):
                for e in events:audit.observe(e)
        with self.assertRaises(ValueError):DomainLimits(samples=65)

    def test_missing_physical_record_fragments_are_rejected(self):
        audit,_=self.audit();value=event();del value['raw']['fragments']
        with self.assertRaises(DomainError):audit.observe(value)


class DomainToolTests(unittest.TestCase):
    def test_readonly_exclusive_output_and_integrity_failure(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            root=Path(d);source=decoder_tests.AnalyzerContractTests().make_fixture(root)
            before={p.name:p.read_bytes() for p in source.iterdir()}
            result=review(source,root/'out',cpu_description=DomainPolicy.synthetic().description)
            self.assertEqual(result['attribution']['attribution_counts']['direct_process'],2)
            self.assertEqual(before,{p.name:p.read_bytes() for p in source.iterdir()})
            with self.assertRaises(ValueError):review(source,root/'out')
            path=source/'trace.bin';path.write_bytes(path.read_bytes()+b'bad')
            with self.assertRaises(Exception):review(source,root/'rejected')
            self.assertFalse((root/'rejected').exists())

    def test_import_does_not_load_device_sdk_and_unknown_mapping_stays_unknown(self):
        command='import sys;sys.path[:0]=[".","src"];import tools.review_frame_domains;assert not any(x.startswith("pymobiledevice3") for x in sys.modules)'
        result=subprocess.run([sys.executable,'-c',command],cwd=ROOT,capture_output=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))

    def test_metadata_reference_sha_is_verified_before_output(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            root=Path(d);source=decoder_tests.AnalyzerContractTests().make_fixture(root)
            desc={'schema':'frame-cpu-domains-v1','rule':'observed_cpu_indices_v1','cpu_ids':[0],
                'evidence':[{'file':'trace.bin','offset':0,'length':4,'sha256':'a'*64}]}
            with self.assertRaises(DomainError):review(source,root/'bad',cpu_description=desc)
            self.assertFalse((root/'bad').exists())


if __name__=='__main__':unittest.main()
