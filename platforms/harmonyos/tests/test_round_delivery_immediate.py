from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from test_native_stream_capture import prepared,NativeProducer,PACKAGE


class ImmediateRoundDeliveryTests(unittest.TestCase):
    def test_thirty_single_point_acks_happen_inside_one_transport_read_callback(self):
        adapter=HarmonyAdapter.bounded('synthetic-no-hdc');apps,help_response=prepared()
        request=adapter.prepare_app_window(apps,'immediate','PHONE',PACKAGE,connection_generation='g1')
        state={'reading':False,'sample_count':0,'calls':0};native=NativeProducer();terminals=[]
        def runner(*args,**kwargs):
            state['calls']+=1
            self.assertIn('-N 30 -PID 123',args[0][-1])
            callback=kwargs['on_chunk']
            def read(stream,data,stamp):
                state['reading']=True
                try:callback(stream,data,stamp)
                finally:state['reading']=False
            kwargs['on_chunk']=read
            return native(*args,**kwargs)
        def emit(event):
            if event['event']=='sample_batch':
                self.assertTrue(state['reading'])
                self.assertEqual(1,len(event['payload']['samples']))
                self.assertEqual(state['sample_count'],event['payload']['samples'][0]['seq'])
                state['sample_count']+=1
            if event['event']=='session_end':terminals.append(event)
            return {'durable':True}
        result=adapter.collect_app_window(request,emit,apps_response=apps,help_response=help_response,
            authorized=True,allow_unverified_remote_stop=True,runner=runner)
        self.assertEqual(('complete',30),(result.status,result.sample_count))
        self.assertEqual((1,30,1),(state['calls'],state['sample_count'],len(terminals)))
