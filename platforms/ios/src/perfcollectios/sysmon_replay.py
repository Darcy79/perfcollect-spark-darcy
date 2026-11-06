"""Explicit synthetic-only provider for the sysmon envelope protocol."""
import json
from pathlib import Path
from .transport import TransportError


class SysmonReplayFactory:
    execution = "synthetic"
    def __init__(self, path):
        with Path(path).open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("replay file exceeds 1MiB")
        self.fixture = json.loads(raw)
        if self.fixture.get("provenance") != "synthetic" or self.fixture.get("format") != "perfcollectios-sysmon-replay-v1":
            raise ValueError("Only explicit synthetic sysmon replay fixtures are accepted")

    def preflight(self, device_id, app_id, stop_event, timeout_s):
        if stop_event.is_set():
            return {"ok": False, "code": "cancelled", "reason": "synthetic stop"}
        ok = device_id == self.fixture["device_id"] and app_id == self.fixture["app_id"]
        return {"ok": ok, "execution": "synthetic", "code": None if ok else "target_disappeared", "reason": "synthetic target binding"}

    def create_capture(self, request, interval_ms, batch_size):
        fixture = self.fixture
        class Handle:
            def __init__(self):
                self.index = 0
                self.closed = False
            def read_batch(self, stop, timeout):
                if self.closed:
                    raise TransportError("device_unavailable", "synthetic provider closed")
                if stop.is_set() or self.index >= len(fixture["packets"]):
                    return None
                packet = fixture["packets"][self.index]
                self.index += 1
                if packet.get("action") == "cancel":
                    stop.set()
                    return None
                if "error" in packet:
                    raise TransportError(packet["error"], "synthetic provider failure")
                return json.dumps(packet, ensure_ascii=False, allow_nan=False)
            def close(self):
                self.closed = True
        return Handle()
