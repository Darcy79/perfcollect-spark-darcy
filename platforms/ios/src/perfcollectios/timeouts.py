"""Configurable local deadlines; defaults are recommendations, never measurements."""
from dataclasses import dataclass, asdict
import math
import asyncio
import time
from .transport import TransportError


async def bounded_cleanup(action,timeout):
    """Bound the call and cancellation settlement separately; worker owns stragglers."""
    task=asyncio.ensure_future(action())
    try:
        done,_=await asyncio.wait((task,),timeout=timeout)
        if task not in done: raise TimeoutError("Owned cleanup action deadline elapsed")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait((task,),timeout=.05)
        if task.done() and not task.cancelled(): task.exception()
        elif not task.done(): task.add_done_callback(lambda value: None if value.cancelled() else value.exception())


def host_gate(system, build):
    if system != "Windows" or type(build) is not int or build < 19045:
        raise TransportError("unsupported_version", "Production route requires Windows NT build >=19045; other hosts unreviewed")


def seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 60:
        raise ValueError("Timeout must be finite in (0,60] seconds")
    return value


@dataclass(frozen=True)
class TimeoutPolicy:
    discover: float = 10
    apps: float = 15
    preflight: float = 30
    first_batch: float = 30
    read: float = 30
    startup: float = 10
    usb: float = 8
    rsd: float = 20
    dvt: float = 10
    tap_start: float = 5
    first_sample: float = 10
    next_sample: float = 10

    def __post_init__(self):
        for value in asdict(self).values(): seconds(value)

    def as_dict(self): return asdict(self)


class Stages:
    """One deadline per phase, shared by all awaits within that phase."""
    def __init__(self, request):
        self.policy = TimeoutPolicy(**request.get("timeout_policy", {}))
        self.path = request.get("cancel_path")
        self.enter("usb")

    def enter(self, phase):
        self.phase = phase
        self.limit = getattr(self.policy, phase)
        self.deadline = time.monotonic() + self.limit
        if self.path:
            from pathlib import Path
            Path(self.path + ".phase").write_text(phase, encoding="ascii")

    async def run(self, awaitable):
        try:
            async with asyncio.timeout(max(0, self.deadline - time.monotonic())):
                return await awaitable
        except TimeoutError as exc:
            raise TransportError("timeout", "DVT phase deadline elapsed: " + self.phase,
                                 evidence={"phase": self.phase, "phase_timeout_s": self.limit,
                                           "budget_basis": "configured_not_measured"}) from exc
