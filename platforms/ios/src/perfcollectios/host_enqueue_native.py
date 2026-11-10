"""Optional ABI that routes host Insert and reviewed primary rows in one VM."""
import ctypes as ct
import hashlib
import json

from . import native_activity_decoder as native
from .continuous_native import ContinuousDecoder, ROOT

DIRECTORY = ROOT / 'native/activity_decoder_host_enqueue'
DLL = DIRECTORY / 'build/activity_decoder.dll'
MAX_ENQUEUE_ROWS = 4_000_000


def verify_artifacts():
    pins = json.loads((DIRECTORY / 'artifact-pins.json').read_bytes())
    for name, digest in pins.items():
        if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError('Host enqueue native artifact changed: ' + name)
    return pins


class HostEnqueueDecoder(ContinuousDecoder):
    def __init__(self, pid, *, input_quota, selected_quota, on_row, on_enqueue, enqueue_failed):
        if not 1 <= input_quota <= 2**53 - 1 or not 1 <= selected_quota <= 2**32 - 1:
            raise ValueError('Invalid continuous quota')
        verify_artifacts()
        self.callback_timing = None
        self.feed_callback_ns = self.peak_materialized_per_feed = self.total_materialization_cost = 0
        native.Decoder.__init__(self, pid, capacity=native.Capacity(selected_rows=32768), dll=DLL, on_row=on_row)
        self.close()
        self.input_quota = input_quota
        self.selected_quota = selected_quota
        self._accessors = ct.PyDLL(str(DLL))
        for name in ('ad_kind', 'ad_length', 'ad_bytes', 'ad_child', 'ad_table_name', 'ad_table_columns'):
            original = getattr(self.lib, name)
            accessor = getattr(self._accessors, name)
            accessor.argtypes, accessor.restype = original.argtypes, original.restype
            setattr(self.lib, name, accessor)
        metrics = self._accessors.ad_host_enqueue_metrics
        metrics.argtypes, metrics.restype = [native.PTR, ct.POINTER(native.Metrics)], None
        self.lib.ad_get_metrics = metrics

        def bind(name, args, result):
            fn = getattr(self.lib, name)
            fn.argtypes, fn.restype = args, result
            return fn

        abi = bind('ad_host_enqueue_abi', [], native.U32)
        state_bytes = bind('ad_host_enqueue_state_bytes', [], native.U32)()
        if abi() != 1 or not 64 <= state_bytes <= 8192:
            raise ValueError('Unexpected host enqueue native ABI')
        self._state = (native.U64 * ((state_bytes + 7) // 8))()
        bind('ad_continuous_feed', [native.PTR, native.PTR, native.U64, native.U64], ct.c_int)
        self._disable = bind('ad_host_enqueue_disable', [native.PTR], None)
        self._omitted = bind('ad_host_enqueue_omitted', [native.PTR], native.U64)
        create = bind('ad_host_enqueue_create', [native.U32, native.U64, native.U32, native.U64,
                      native.PTR, native.PTR, native.ROW, native.ROW, native.PTR], native.PTR)

        def enqueue_row(*args):
            primary, materialized = self.on_row, self._materialized
            self.on_row = on_enqueue
            try:
                result = native.Decoder._row(self, *args)
                if result:
                    error = self._callback_error
                    self._callback_error = None
                    enqueue_failed(error)
                return result
            finally:
                self.on_row, self._materialized = primary, materialized

        self._enqueue_callback = native.ROW(enqueue_row)
        self.vm = create(pid, input_quota, selected_quota, MAX_ENQUEUE_ROWS,
                         ct.cast(self._crt.malloc, native.PTR), ct.cast(self._crt.free, native.PTR),
                         self._callback, self._enqueue_callback, ct.cast(self._state, native.PTR))
        if not self.vm:
            raise ValueError('Host enqueue native configuration rejected')

    def enable_queue_reference(self, host, system, on_row, failed):
        enable = self.lib.ad_host_queue_reference_enable
        enable.argtypes = [native.PTR, native.U32, native.U32, native.ROW]
        enable.restype = native.U32
        self.queue_reference_overflow = self.lib.ad_host_queue_reference_overflow
        self.queue_reference_overflow.argtypes = [native.PTR]
        self.queue_reference_overflow.restype = native.U32
        self._disable_reference = self.lib.ad_host_queue_reference_disable
        self._disable_reference.argtypes = [native.PTR]
        self._disable_reference.restype = None

        def reference_row(*args):
            primary, materialized = self.on_row, self._materialized
            self.on_row = on_row
            try:
                result = native.Decoder._row(self, *args)
                if result:
                    error = self._callback_error
                    self._callback_error = None
                    failed(error)
                return result
            finally:
                self.on_row, self._materialized = primary, materialized

        self._reference_callback = native.ROW(reference_row)
        if not enable(self.vm, host, system, self._reference_callback):
            raise ValueError('Host queue reference configuration rejected')

    def disable_queue_reference(self):
        self._disable_reference(self.vm)

    def disable_enqueue(self):
        self._disable(self.vm)

    def enqueue_omitted(self):
        return self._omitted(self.vm)
