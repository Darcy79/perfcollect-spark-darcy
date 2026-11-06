"""Replaceable device boundary. No real SDK/phone commands in the I2 delivery."""
from dataclasses import dataclass
from typing import Protocol


class TransportError(RuntimeError):
    def __init__(self, code, message, *, evidence=None):
        super().__init__(message)
        self.code = code
        self.evidence = evidence


@dataclass(frozen=True)
class RawBatch:
    # Entire bounded evidence retained verbatim; no silently clipped stdout.
    raw: str
    source: str
    source_version: str
    provenance: str  # synthetic or device_capture
    host_received_monotonic_ns: int
    host_received_utc: str


class CaptureHandle(Protocol):
    def read_batch(self, stop_event, timeout_s: float) -> RawBatch | None:
        """Return at most 10 normalized rows, None at EOF; respect time/byte budgets.

        No background/unbounded producer. Do not change pairing, settings, or target.
        The future SDK implementation must establish real cancellation bounds.
        """
        ...

    def close(self):
        """Stop production and release owned resources, even after partial open."""
        ...


class Transport(Protocol):
    execution: str
    def discover(self, stop_event, timeout_s: float) -> dict: ...
    def preflight(self, device_id: str, app_id: str | None, stop_event, timeout_s: float) -> dict: ...
    def apps(self, device_id: str, stop_event, timeout_s: float) -> dict: ...
    def create_capture(self, request) -> CaptureHandle:
        """Construct a fresh handle without I/O; read opens, close handles partial failure."""
        ...


class UnavailableTransport:
    """Safe default; never substitutes a simulated device for a real request."""
    execution = "unavailable"

    def _result(self, stop_event):
        code = "cancelled" if stop_event.is_set() else "tool_unavailable"
        return {"ok": False, "execution": self.execution, "code": code,
                "reason": "Real iOS transport is not implemented/validated in offline I2",
                "real_device_support": False}

    def discover(self, stop_event, timeout_s):
        return {**self._result(stop_event), "devices": []}

    def preflight(self, device_id, app_id, stop_event, timeout_s):
        return self._result(stop_event)

    def apps(self, device_id, stop_event, timeout_s):
        return {**self._result(stop_event), "apps": [], "resolving": False}

    def create_capture(self, request):
        raise TransportError("tool_unavailable", "No validated real iOS transport configured")

