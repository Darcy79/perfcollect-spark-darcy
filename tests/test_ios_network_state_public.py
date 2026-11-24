import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from ios_network_state import validate,device_state
import test_ios_continuous_backend as fixture

def observation():
    return {'format':'perfcollectios-network-state-observation-v1','point_seq':0,'scope':'device',
            'state':'wifi','clock_domain':'host.perf_counter','unit':'ns','attempt_finished_perf_ns':1000,
            'observed_host_perf_ns':1000,'availability':'supported','source':'synthetic','basis':'synthetic','reason':None}

class NetworkStateTests(unittest.TestCase):
    def test_invalid_and_unknown_are_not_cellular(self):
        point=observation();self.assertEqual(validate(point,0),1000)
        with self.assertRaises(ValueError):validate(point,1)
        with self.assertRaises(ValueError):validate(point,0,1000)
        point.update(state='unknown',availability='temporarily_unavailable',observed_host_perf_ns=None)
        self.assertEqual(device_state(point)['state'],'unknown')
        self.assertEqual(validate(point,0),1000)
        point['state']='cellular'
        with self.assertRaises(ValueError):validate(point,0)

    def test_unconfirmed_cellular_scan_preserves_wifi_observation(self):
        scan=dict(observation(),state='unknown',basis='cellular_traffic_with_wifi_unassociated',
                  reason='cellular_probe_framed_byte_limit',availability='unknown')
        self.assertEqual(device_state(scan)['state'],'wifi_not_associated')
        confirmed=device_state(dict(observation(),state='cellular'))
        self.assertEqual(device_state(scan,confirmed),confirmed)
        self.assertEqual(device_state(dict(scan,observed_host_perf_ns=None),confirmed),confirmed)

    def test_network_durable_event_preserves_metric_count(self):
        case=fixture.ContinuousBackendTests();case.setUp()
        try:
            worker=case.worker
            def injected(*args,**kwargs):
                callback=kwargs.get('on_point');done=False
                def point(value):
                    nonlocal done
                    result=callback(value)
                    if not done:
                        count=case.receiver.count
                        for seq,state in enumerate(('wifi','cellular','wifi')):
                            obs=observation()
                            obs.update(point_seq=seq,state=state,attempt_finished_perf_ns=1000+seq,observed_host_perf_ns=1000+seq)
                            kwargs['on_network_state'](obs)
                        self.assertEqual(case.receiver.count,count)
                        self.assertEqual(case.receiver.network_count,3);done=True
                    return result
                if callback:kwargs['on_point']=point
                return worker(*args,**kwargs)
            case.backend._continuous_worker=injected;rows=case.collect()
            self.assertEqual(rows[-1]['payload']['status'],'complete')
            self.assertEqual(rows[-1]['payload']['sample_count'],5)
            aux=[r for r in rows if r.get('event')=='diagnostic']
            self.assertEqual(aux[0]['payload']['observation'],observation())
            self.assertEqual([r['payload']['observation']['state'] for r in aux],['wifi','cellular','wifi'])
        finally:case.tearDown()

    def test_worker_does_not_repeat_prepared_connection_network_query(self):
        from unittest.mock import Mock
        case=fixture.ContinuousBackendTests();case.setUp()
        try:
            backend=case.backend
            worker=Mock()
            backend._continuous_worker=worker
            callback=Mock()
            backend.adapter.transport.connection_type='USB'
            for state in ('cellular','wifi_associated','unknown'):
                backend._device_info['example']={'network_state':{'state':state}}
                backend._run_continuous('example','example.app',case.root,case.stop,on_network_state=callback)
                self.assertIsNone(worker.call_args.kwargs['on_network_state'])
            for state in ('wifi_not_associated','wifi_link_inactive'):
                backend._device_info['example']={'network_state':{'state':state}}
                backend._run_continuous('example','example.app',case.root,case.stop,on_network_state=callback)
                self.assertIs(worker.call_args.kwargs['on_network_state'],callback)
        finally:
            case.tearDown()
