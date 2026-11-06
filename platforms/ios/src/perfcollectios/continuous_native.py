"""ABI-2 cumulative quotas with accepted core/resident/stream semantics."""
import ctypes as ct
from dataclasses import asdict
import hashlib
import json
import time
from pathlib import Path
from . import native_activity_decoder as native

ROOT=Path(__file__).resolve().parents[2]
DIRECTORY=ROOT/'native/activity_decoder_continuous'
DLL=DIRECTORY/'build/activity_decoder.dll'


def verify_artifacts():
    pins=json.loads((DIRECTORY/'artifact-pins.json').read_bytes())
    for name,digest in pins.items():
        if hashlib.sha256((ROOT/name).read_bytes()).hexdigest()!=digest:raise ValueError('Continuous native artifact changed: '+name)
    return pins


class ContinuousDecoder(native.Decoder):
    def __init__(self,pid,*,input_quota,selected_quota,on_row):
        if type(input_quota) is not int or not 1<=input_quota<=2**53-1:raise ValueError('Explicit JSON-safe input quota required')
        if type(selected_quota) is not int or not 1<=selected_quota<=2**32-1:raise ValueError('Explicit uint32 selected-row quota required')
        self.callback_timing=None;self.feed_callback_ns=0;verify_artifacts()
        capacity=native.Capacity(selected_rows=32768)
        super().__init__(pid,capacity=capacity,dll=DLL,on_row=on_row)
        # These pinned accessors only read a value/VM field (O(1), no callback,
        # allocation or I/O). CDLL would release/reacquire the GIL for every
        # scalar/edge while another source serializes its full process list.
        # Keep that tiny read in the current callback; feed/finish/destroy
        # remain CDLL calls and release the GIL for actual native work.
        self._accessors=ct.PyDLL(str(DLL.resolve()))
        for name in ('ad_kind','ad_length','ad_bytes','ad_child','ad_table_name','ad_table_columns','ad_get_metrics'):
            original=getattr(self.lib,name);accessor=getattr(self._accessors,name)
            accessor.argtypes=original.argtypes;accessor.restype=original.restype
            setattr(self.lib,name,accessor)
        self.lib.ad_continuous_abi_version.argtypes=[];self.lib.ad_continuous_abi_version.restype=native.U32
        self.lib.ad_continuous_create.argtypes=[ct.POINTER(native.Config),native.U64,native.U64,native.PTR,native.PTR,native.ROW,native.PTR]
        self.lib.ad_continuous_create.restype=native.PTR
        self.lib.ad_continuous_feed.argtypes=[native.PTR,native.PTR,native.U64,native.U64];self.lib.ad_continuous_feed.restype=ct.c_int
        if self.lib.ad_continuous_abi_version()!=2:self.close();raise ValueError('Continuous ABI mismatch')
        self.lib.ad_destroy(self.vm);self.vm=None
        config=native.Config(**asdict(capacity),target_pid=pid,selection=1)
        self.vm=self.lib.ad_continuous_create(ct.byref(config),input_quota,selected_quota,
            ct.cast(self._crt.malloc,native.PTR),ct.cast(self._crt.free,native.PTR),self._callback,None)
        if not self.vm:raise ValueError('Continuous native configuration rejected')
        self.input_quota=input_quota;self.selected_quota=selected_quota
        self.peak_materialized_per_feed=0;self.total_materialization_cost=0

    def feed(self,blob,seq=1):
        if type(blob) is not bytes or len(blob)>self.capacity.message_bytes:raise ValueError('Bounded original DATA bytes required')
        self._materialized=0;self.feed_callback_ns=0;self._row_base=self.metrics()['rows']
        try:
            if not self.lib.ad_continuous_feed(self.vm,blob,len(blob),seq):
                if self._callback_error is not None:raise self._callback_error
                raise native.NativeError(self.metrics())
        finally:
            self.peak_materialized_per_feed=max(self.peak_materialized_per_feed,self._materialized)
            self.total_materialization_cost+=self._materialized

    def _row(self,*args):
        if self.callback_timing is None:return super()._row(*args)
        start=time.perf_counter_ns();cpu=time.thread_time_ns();result=super()._row(*args)
        elapsed=time.perf_counter_ns()-start;self.feed_callback_ns+=elapsed
        try:self.callback_timing(elapsed,time.thread_time_ns()-cpu,start)
        except BaseException as exc:self._callback_error=exc;return 1
        return result

    def reset(self):raise RuntimeError('A continuous session never resets its protocol VM')
