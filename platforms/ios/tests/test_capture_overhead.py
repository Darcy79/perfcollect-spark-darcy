import copy
import unittest
from perfcollectios.capture_overhead import SysmonOverhead,PipelineOverhead

ATTRS=['pid','uniqueID','cpuUsage','physFootprint','memResidentSize']
REF={'file':'native-packets.jsonl','source':'sysmon','source_seq':1}
BINDING={'pid':42,'role':'collector_service','label':'explicit-fixture-service','instance':{'uniqueID':99},'identity_ref':REF}


class OverheadTests(unittest.TestCase):
    def extract(self,reader,row):return reader.extract(row,ATTRS,observed_host_perf_ns=100,packet_ref=REF)

    def test_explicit_service_identity_cpu_warmup_and_memory_reuse(self):
        reader=SysmonOverhead([BINDING]);row={'Processes':{42:[42,99,125,1234,2345]}}
        first=self.extract(reader,row)['processes'][0]
        self.assertIsNone(first['cpu']['value']);self.assertEqual(first['phys_footprint_bytes']['value'],1234)
        self.assertEqual(self.extract(reader,row)['processes'][0]['cpu']['value'],125)
        row['Processes'][42][1]=100
        changed=self.extract(reader,row)['processes'][0]
        self.assertEqual(changed['identity_status'],'identity_changed_or_unavailable')
        self.assertIsNone(changed['phys_footprint_bytes']['value'])

    def test_no_service_guessing_no_new_request_and_no_temperature_zero(self):
        result=self.extract(SysmonOverhead(),{'Processes':{42:[42,99,125,1234,2345]}})
        self.assertEqual(result['processes'],[]);self.assertEqual(result['additional_device_requests'],0)
        self.assertIsNone(result['device_temperature']['value'])
        self.assertEqual(result['service_identification']['bound_services'],0)

    def test_system_negative_sentinel_and_unknown_denominator_not_percent(self):
        reader=SysmonOverhead();row={'SystemCPUUsage':{'CPU_TotalLoad':0,'CPU_UserLoad':-1,'CPU_SystemLoad':-1},'CPUCount':6}
        result=self.extract(reader,row)['system_cpu']
        self.assertEqual(result['status'],'warming_up');self.assertIsNone(result['fields']['CPU_TotalLoad']['value'])
        row['SystemCPUUsage']={'CPU_TotalLoad':.42,'CPU_UserLoad':.22,'CPU_SystemLoad':.2,'CPU_NiceLoad':0}
        result=self.extract(reader,row)['system_cpu']
        self.assertEqual(result['fields']['CPU_TotalLoad']['value'],.42)
        self.assertIsNone(result['fields']['CPU_TotalLoad']['normalised_percent'])
        self.assertFalse(result['process_cpu_comparable'])

    def test_unrelated_system_packet_does_not_fabricate_missing_process_point(self):
        result=self.extract(SysmonOverhead([BINDING]),{'SystemCPUUsage':{}})
        self.assertEqual(result['processes'],[])

    def test_missing_or_ambiguous_pid_not_counted_as_zero(self):
        reader=SysmonOverhead([BINDING])
        for processes in ({},{42:[42,99,0,0,0],'42':[42,99,0,0,0]}):
            result=self.extract(reader,{'Processes':processes})['processes'][0]
            self.assertIsNone(result['cpu']['value']);self.assertNotEqual(result['identity_status'],'matched')

    def test_identity_evidence_and_original_packet_required(self):
        bad=copy.deepcopy(BINDING);bad['identity_ref']={}
        with self.assertRaises(ValueError):SysmonOverhead([bad])
        with self.assertRaises(ValueError):SysmonOverhead([BINDING]*18)
        with self.assertRaises(ValueError):SysmonOverhead().extract({},ATTRS,observed_host_perf_ns=1,packet_ref=None)

    def test_actual_rate_excludes_unmeasured_first_batch_and_backlog_survives_catchup(self):
        meter=PipelineOverhead()
        meter.progress('sysmon',received=3,archived=2,derived=1,received_bytes=300,archived_bytes=200,
            derived_bytes=100,observed_host_perf_ns=1000000000,oldest_pending_age_ns=100)
        meter.progress('sysmon',received=5,archived=5,derived=5,received_bytes=500,archived_bytes=500,
            derived_bytes=500,observed_host_perf_ns=3000000000,oldest_pending_age_ns=0)
        state=meter.snapshot()['sources']['sysmon']
        self.assertEqual(state['actual_message_hz'],1);self.assertEqual(state['actual_payload_bytes_per_s'],100)
        self.assertEqual(state['backlog_bytes_peak'],200);self.assertEqual(state['oldest_pending_age_peak_ns'],100)
        self.assertIsNone(state['ingress_messages_peak'])

    def test_regressions_do_not_partially_mutate_state(self):
        meter=PipelineOverhead();kwargs=dict(received=1,archived=1,derived=1,received_bytes=100,archived_bytes=100,
            derived_bytes=100,observed_host_perf_ns=10)
        meter.progress('network',**kwargs);before=meter.snapshot()['sources']['network']
        with self.assertRaises(ValueError):meter.progress('network',**{**kwargs,'received':2,'archived_bytes':0,'derived_bytes':0})
        self.assertEqual(before,meter.snapshot()['sources']['network'])

    def test_fixed_timing_keys_and_failed_stage_measured(self):
        meter=PipelineOverhead()
        with self.assertRaisesRegex(RuntimeError,'fixture'):
            with meter.span('sysmon','serialize',1):raise RuntimeError('fixture')
        result=meter.snapshot()
        self.assertEqual(result['wall']['stages']['sysmon.serialize']['count'],1)
        self.assertEqual(result['thread_cpu']['stages']['sysmon.serialize']['count'],1)
        with self.assertRaises(ValueError):
            with meter.span('sysmon','unbounded-name'):pass
        self.assertEqual(result['device_overhead_conclusion'],'not_measured')

    def test_observation_rate_separate_from_control_message_rate(self):
        meter=PipelineOverhead();meter.observation('graphics',0,1000000000);meter.observation('graphics',1,2000000000)
        state=meter.snapshot()['sources']['graphics']
        self.assertEqual(state['actual_observation_hz'],1);self.assertIsNone(state['actual_message_hz'])
        with self.assertRaises(ValueError):meter.observation('graphics',1,3000000000)
        with self.assertRaises(ValueError):meter.observation('graphics',2,1000000000)


if __name__=='__main__':unittest.main()
