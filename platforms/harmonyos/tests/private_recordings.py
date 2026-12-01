"""Access local device evidence only from an explicitly evidence-dependent test."""
import json
from pathlib import Path
from collections.abc import Mapping
from functools import cached_property
from unittest import SkipTest

def local_recording(name):
    path = Path(__file__).resolve().parent / 'fixtures' / name
    if not path.is_file():
        raise SkipTest('local-device-fixture: ' + name)
    return path

class LocalRecording(Mapping):
    def __init__(self, name):
        self.name = name

    @cached_property
    def record(self):
        return json.loads(local_recording(self.name).read_bytes())

    def __getitem__(self, key):
        return self.record[key]

    def __iter__(self):
        return iter(self.record)

    def __len__(self):
        return len(self.record)

def fixture_pid(role):
    aliases = Path(__file__).resolve().parents[1] / 'docs-local/private_test_pids.json'
    defaults = {'host':101, 'worker_a':102, 'worker_b':103, 'other':104}
    return json.loads(aliases.read_text(encoding='utf-8')).get(role, defaults[role]) if aliases.is_file() else defaults[role]

def fixture_pid_text(template):
    for role in ('host','worker_a','worker_b','other'):
        template = template.replace('<'+role+'>', str(fixture_pid(role)))
    return template


def assert_updated_smartperf_mapping(test, historical, current):
    """Keep the original fixture intact and check only the explicit migration."""
    new_fields = {
        'gpu_load': ('gpuLoad', '%'),
        'gpu_cur_freq': ('gpuFrequency', 'Hz'),
        'therm_battery_c': ('Battery', 'C'),
        'net_up_delta': ('networkUp', 'bytes/s'),
        'net_down_delta': ('networkDown', 'bytes/s'),
    }
    removed = {'therm_gpu_c', 'therm_cluster0_c', 'therm_npu_c', 'raw_gpu', 'raw_cluster0', 'raw_npu_thermal'}
    changed = new_fields.keys() | removed | {'frame_intervals_ns', 'power_battery_pct', 'cluster0'}
    before = historical['metrics']
    actual = current['metrics']
    test.assertEqual({k: v for k, v in before.items() if k not in changed},
                     {k: v for k, v in actual.items() if k not in changed})
    test.assertNotIn('power_battery_pct', actual)
    test.assertNotIn('cluster0', actual)
    test.assertTrue(removed.isdisjoint(actual))
    source = historical['raw_fields']
    for key, (field, unit) in new_fields.items():
        metric = actual[key]
        text = source.get(field)
        value = (float(text) if text is not None and text != 'NA' else None)
        test.assertEqual((value, text, 'SP_daemon.' + field, unit, 'device', 'unknown'),
                         tuple(metric[k] for k in ('value', 'raw', 'source', 'unit', 'scope', 'source_version')))
        test.assertEqual('huawei_smartperf_guidelines', metric['semantic_source'])
        if key in ('net_up_delta', 'net_down_delta'):
            test.assertEqual('native_rate', metric['statistic'])
    test.assertEqual({**before['frame_intervals_ns'], 'semantic_source': 'huawei_smartperf_guidelines'},
                     actual['frame_intervals_ns'])
