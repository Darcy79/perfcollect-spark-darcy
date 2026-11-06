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
