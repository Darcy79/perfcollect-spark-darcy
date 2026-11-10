import copy
import sys
from pathlib import Path
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from ios_temperature import project, validate_payload, KIND, KEY
import test_ios_continuous_backend as fixture


def observation(seq=0,value=32.5):
    return {'format':'perfcollectios-temperature-observation-v1','point_seq':seq,
            'host_observed_perf_ns':1000000000+seq*10000000000,
            'metrics':{KEY:{'value':value,'unit':'c','scope':'device','source':'synthetic_fixture',
                            'semantic_status':'synthetic_only','quality':'synthetic'}}}


class TemperatureProjectionTests(unittest.TestCase):
    def test_missing_and_invalid_values(self):
        target={'device_id':'synthetic','app_id':'com.synthetic.test','target_generation':0,'process_id':1}
        point=observation(); before=copy.deepcopy(point)
        sample=project(point,'run',target)
        self.assertIsNone(sample['target']['process_id']);self.assertEqual(point,before)
        point['metrics']={}
        self.assertIsNone(project(point,'run',target)['metrics'][KEY]['value'])
        for value in (True,float('nan'),float('inf'),201):
            with self.assertRaises(ValueError):project(observation(value=value),'run',target)
        payload={'kind':KIND,'observation':before,'samples':[sample]}
        self.assertEqual(validate_payload(payload,'run',target,0,None),1000000000)
        with self.assertRaises(ValueError):validate_payload(payload,'run',target,0,1000000000)
        with self.assertRaises(ValueError):validate_payload(payload,'run',target,1,None)


class TemperatureBridgeTests(unittest.TestCase):
    def test_auxiliary_durable_points_preserve_native_ack_counts(self):
        case=fixture.ContinuousBackendTests()
        case.setUp()
        try:
            worker=case.worker
            def injected(*args,**kwargs):
                callback=kwargs.get('on_point')
                if callback:
                    done=False
                    def point(value):
                        nonlocal done
                        result=callback(value)
                        if not done:
                            before=case.receiver.count
                            kwargs['on_temperature'](observation())
                            self.assertEqual(case.receiver.count,before)
                            self.assertEqual(case.receiver.temperature_count,1)
                            done=True
                        return result
                    kwargs['on_point']=point
                return worker(*args,**kwargs)
            case.backend._continuous_worker=injected
            rows=case.collect()
            self.assertEqual(rows[-1]['payload']['status'],'complete')
            self.assertEqual(rows[-1]['payload']['sample_count'],5)
            aux=[r for r in rows if r.get('event')=='diagnostic']
            self.assertEqual(len(aux),1)
            self.assertEqual(aux[0]['payload']['samples'][0]['metrics'][KEY]['value'],32.5)
        finally:
            case.tearDown()
