"""Explicit opt-in deterministic fixtures. Not a parser for real iOS SDK output."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from .core import MAX_BYTES, encoded
from .transport import RawBatch, TransportError

DEVICE = "SYNTHETIC-IOS-ONLY"
APP = "invalid.perfcollect.synthetic"


class SyntheticTransport:
    execution = "synthetic"

    def __init__(self, fixture, *, clock=None):
        self.fixture = Path(fixture)
        self.clock = clock or (lambda: (time.monotonic_ns(), datetime.now(timezone.utc).isoformat()))

    def _check(self, stop_event, device_id=DEVICE, app_id=APP):
        if stop_event.is_set():
            return {"ok": False, "code": "cancelled", "reason": "stop requested", "execution": "synthetic"}
        if device_id != DEVICE:
            return {"ok": False, "code": "device_unavailable", "reason": "Unknown synthetic device", "execution": "synthetic"}
        if app_id is not None and app_id != APP:
            return {"ok": False, "code": "target_disappeared", "reason": "Unknown synthetic application", "execution": "synthetic"}
        return {"ok": True, "execution": "synthetic", "real_device_support": False}

    def discover(self, stop_event, timeout_s):
        result = self._check(stop_event)
        return {**result, "devices": [{"device_id": DEVICE, "serial": DEVICE, "platform": "ios",
                                     "model": "Synthetic iOS fixture (no phone)", "state": "synthetic",
                                     "transport": "fixture", "execution": "synthetic"}] if result["ok"] else []}

    def preflight(self, device_id, app_id, stop_event, timeout_s):
        return self._check(stop_event, device_id, app_id)

    def apps(self, device_id, stop_event, timeout_s):
        result = self._check(stop_event, device_id)
        return {**result, "apps": [{"app_id": APP, "pkg": APP, "label": "Synthetic target", "foreground": None}]
                if result["ok"] else [], "resolving": False}

    def create_capture(self, request):
        return _FixtureHandle(self.fixture, request, self.clock)


class _FixtureHandle:
    def __init__(self, fixture, request, clock):
        self.fixture, self.request, self.clock = fixture, request, clock
        self.data = None
        self.index = 0
        self.closed = False

    def read_batch(self, stop_event, timeout_s):
        if self.closed:
            raise TransportError("device_unavailable", "Fixture handle closed")
        if stop_event.is_set():
            return None
        if self.data is None:
            # Bounded local fixture loading; no SDK, subprocess, sockets or output directory.
            with self.fixture.open("rb") as stream:
                content = stream.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise TransportError("budget_exceeded", "Fixture file exceeds 8MiB")
            self.data = json.loads(content)
            if self.data.get("format") != "perfcollectios-synthetic-v1" or self.data.get("provenance") != "synthetic":
                raise TransportError("invalid_batch", "Synthetic transport accepts only synthetic fixture format")
        batches = self.data["batches"]
        if self.index == len(batches):
            return None
        batch = batches[self.index]
        self.index += 1
        if "error" in batch:
            raise TransportError(batch["error"], batch.get("reason", "synthetic injected failure"))
        rows = []
        for item in batch["samples"]:
            metric = copy.deepcopy(self.data["metric"])
            metric.update(value=item.get("footprint_bytes"), reason=item.get("reason"))
            if metric["value"] is None:
                metric.update(availability="temporarily_unavailable", quality="missing")
            else:
                metric.update(availability="supported", quality="synthetic")
            rows.append({"target": {"device_id": DEVICE, "device_id_source": "synthetic_fixture",
                                     "device_id_stability": "fixture constant; not a hardware identity",
                                     "app_id": APP, "target_generation": self.request.target_generation,
                                     "process_id": None,
                                     "process_instance": {"value": "unknown", "reason": "No real process in synthetic fixture"}},
                         "source_timestamp": {"value": item["time"], "unit": "s",
                                              "clock_domain": "synthetic.fixture.relative",
                                              "source_origin": {"value": 0, "unit": "s", "reason": "fixture-defined origin"}},
                         "metrics": {"memory.footprint_bytes": metric}})
        raw = encoded({"provenance": "synthetic", "format": "perfcollectios-normalized-v1", "samples": rows}).decode("utf-8")
        monotonic, utc = self.clock()
        return RawBatch(raw, "synthetic_fixture", "fixture-v1", "synthetic", monotonic, utc)

    def close(self):
        self.closed = True
        self.data = None

