"""Real-time pairing over decoded Activity rows, without a device or native DLL."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from perfcollectios import frame_presented_stats as stats
from perfcollectios.continuous_projection import Frames
from test_frame_presented_stats import record


class FramePairingTests(unittest.TestCase):
    def setUp(self):
        archive=SimpleNamespace(config={
            'schema_version':2,'storage':{'max_data_bytes':4096},
            'limits':{'max_selected_rows':1000,'max_native_event_rows':1000,'max_windows':100},
        },budget=Mock())
        self.source=SimpleNamespace(archive=archive,append_derived=Mock(return_value={'ref':'test'}))
        self.projector=SimpleNamespace(source=self.source,meter=None,current={'source_seq':1},
            binding=SimpleNamespace(target={'process_id':100}),publish=Mock())
        with patch('perfcollectios.continuous_projection.ContinuousDecoder'):
            self.frames=Frames(self.projector)

    def feed(self,row):
        self.frames.collector.records.append(row)
        self.frames.selected({'role':'record','native':row})
        self.frames.collector.records.clear()
        for i,item in enumerate(row['raw_scalar_items']):
            argument={**row,'argument_index':i,'raw_value':stats.raw([item])}
            self.frames.selected({'role':'argument','native':argument})
        self.assertFalse(self.frames.expected)
        self.assertFalse(self.frames.orphans)

    def metadata(self,fingerprint):
        row=record('Begin',0)
        self.frames.selected({'role':'metadata','native':{
            **row,'format_verified':True,'raw_arguments':[fingerprint],
        }})

    def assert_no_point(self):
        self.source.append_derived.assert_not_called()
        self.projector.publish.assert_not_called()

    def test_consecutive_begins_remain_ambiguous_until_end(self):
        rows=[record('Begin',10),record('Begin',11),record('Begin',12),record('End',20)]
        self.assertEqual(stats.analyze_windows(rows,stats.Limits())['windows'],[])
        for row in rows:self.feed(row)
        self.assert_no_point()

    def test_orphan_end_cannot_open_a_window(self):
        self.feed(record('End',10))
        self.feed(record('End',20))
        self.assert_no_point()

    def test_next_clean_pair_recovers_after_ambiguous_end(self):
        for event,tick in [('Begin',10),('Begin',11),('End',20),('End',25)]:
            self.feed(record(event,tick))
        self.assert_no_point()
        normal=[record('Begin',30),record('End',40)]
        for row in normal:self.feed(row)
        expected=stats.analyze_windows(normal,stats.Limits())['windows'][0]
        self.projector.publish.assert_called_once()
        self.assertEqual(self.projector.publish.call_args.kwargs['native_window'],expected)
        metric=next(iter(self.projector.publish.call_args.args[0].values()))
        self.assertEqual(metric['value'],expected['conditional_Frames_per_second_candidate']['approximation'])

    def test_descriptor_change_blocks_pairing_with_a_late_old_end(self):
        self.metadata('old')
        self.feed(record('Begin',10))
        self.metadata('new')
        for event,tick in [('Begin',15),('End',20),('End',25)]:
            self.feed(record(event,tick))
        self.assert_no_point()
        self.feed(record('Begin',30))
        self.metadata('new')  # Repeated identical metadata is not a new generation.
        self.feed(record('End',40))
        self.projector.publish.assert_called_once()
        self.assertEqual(self.source.append_derived.call_args.args[1]['descriptor_epoch'],1)


if __name__=='__main__':
    unittest.main()
