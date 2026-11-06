"""Offline-only backend fixture. Never invokes ADB/HDC."""
import copy
from pathlib import Path
import json

PACKAGE = "com.example.game"

class FakeBackend:
    def devices(self):
        return [{"serial":"FAKE-HARMONY", "state":"device", "transport":"unknown", "model":"模拟Harmony"}]
    def prepare(self, serial):
        if serial != "FAKE-HARMONY": raise ValueError("unknown fixture device")
        return serial
    def apps(self, serial):
        return {"ok":True,"apps":[{"pkg":PACKAGE,"label":"离线模拟游戏"}],"resolving":False}
    def collect(self, session_id, serial, package, emit, stop):
        events=[json.loads(line) for line in (Path(__file__).parent/'fixtures/harmony_adapter_synthetic.jsonl').read_text(encoding='utf-8').splitlines()]
        for event in events[:-1]:
            event=copy.deepcopy(event);event['session_id']=session_id
            emit(event)
        stop.wait(15)
        event=copy.deepcopy(events[-1]);event['session_id']=session_id
        emit(event)
