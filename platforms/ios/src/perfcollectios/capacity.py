"""Finite worker-local capacities for explicit single-point and short-window profiles."""
from dataclasses import dataclass, asdict, replace

BOUNDED_PROFILE = "sdk_standard_paced_bounded"
WINDOW_PROFILE = "sdk_standard_paced_bounded_window"
WINDOW_MAX_BATCHES = 3

@dataclass(frozen=True)
class Capacity:
    message: int = 256*1024
    fragment: int = 256*1024
    assembly: int = 512*1024
    decoded: int = 256*1024
    nodes: int = 20000
    native: int = 512*1024
    envelope: int = 1024*1024
    ipc: int = 1024*1024
    event: int = 8*1024*1024
    journal_record: int = 8*1024*1024
    journal_total: int = 64*1024*1024

    def describe(self): return asdict(self)

DEFAULT_CAPACITY = Capacity()
BOUNDED_CAPACITY = Capacity(message=1024*1024,fragment=128*1024,assembly=2*1024*1024,
    decoded=4*1024*1024,nodes=200000,native=4*1024*1024,envelope=5*1024*1024,
    ipc=8*1024*1024,event=32*1024*1024,journal_record=40*1024*1024,journal_total=128*1024*1024)
WINDOW_CAPACITY = replace(BOUNDED_CAPACITY,journal_total=160*1024*1024)

def capacity(profile="minimal"):
    if profile in ("sdk_standard_paced_stream","sdk_sysmon_graphics_combined_30s","sdk_sysmon_graphics_network_15s","sdk_sysmon_graphics_network_30s"): return replace(BOUNDED_CAPACITY,event=1024*1024)
    if profile == WINDOW_PROFILE: return WINDOW_CAPACITY
    return BOUNDED_CAPACITY if profile == BOUNDED_PROFILE else DEFAULT_CAPACITY

def transport_capacity(transport):
    return capacity(getattr(getattr(transport,"factory",None),"sysmon_profile","minimal"))
