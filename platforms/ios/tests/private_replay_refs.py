"""Resolve local archived test case references without publishing their names."""
import json
from functools import lru_cache
from pathlib import Path

@lru_cache(None)
def private_reference(key):
    file = Path(__file__).resolve().parents[1] / 'docs-local/private_test_refs.json'
    return json.loads(file.read_text(encoding='utf-8')).get(key, key) if file.is_file() else key

def load_recording(path):
    if not path.is_file():
        from unittest import SkipTest
        raise SkipTest('local-device-fixture: ' + path.name)
    return json.loads(path.read_bytes())
