"""Bounded native selection for complete kd_buf blocks. Python owns framing and timestamps."""
import ctypes as ct
from hashlib import sha256
from pathlib import Path

from .frame_trace_decode import RECORD_SIZE

ABI = 1
DLL = Path(__file__).resolve().parents[2] / 'native/coreprofile_graphics/build/graphics_filter.dll'
DLL_SHA256 = '4db2e3be800e1101d7f29bdc421216780a2dbc09f62f384261d834dd50328da4'
MIN_RECORDS = 64
MAX_RECORDS = 1024


class GraphicsRecordFilter:
    """One per source owner, reused across device trace restarts."""
    def __init__(self, event, lost, *, dll=DLL, digest=None):
        self.event = event
        self.lost = lost
        self.native_blocks = self.native_records = 0
        self.python_blocks = self.python_records = 0
        self._filter = None
        try:
            dll = Path(dll).resolve()
            if sha256(dll.read_bytes()).hexdigest() != (DLL_SHA256 if digest is None else digest):
                self.reason = 'native_artifact_hash_mismatch'
                return
            library = ct.CDLL(str(dll))
            library.ios_graphics_filter_abi.argtypes = []
            library.ios_graphics_filter_abi.restype = ct.c_uint32
            if library.ios_graphics_filter_abi() != ABI:
                self.reason = 'native_abi_mismatch'
                return
            scan = library.ios_graphics_filter
            scan.argtypes = [ct.c_void_p, ct.c_size_t, ct.c_uint32, ct.c_uint32,
                             ct.POINTER(ct.c_uint16), ct.c_uint32]
            scan.restype = ct.c_int32
            self._positions = (ct.c_uint16 * MAX_RECORDS)()
            self._filter = scan
            self.reason = None
        except (OSError, AttributeError):
            self.reason = 'native_artifact_unavailable'

    def select(self, buffer, complete):
        count = complete // RECORD_SIZE
        if self._filter is not None and MIN_RECORDS <= count <= MAX_RECORDS:
            # from_buffer borrows the bytearray only during this synchronous
            # call. The owner can consume or resize it after select returns.
            raw = (ct.c_ubyte * complete).from_buffer(buffer)
            used = self._filter(raw, complete, self.event, self.lost, self._positions, MAX_RECORDS)
            if 0 <= used <= count:
                self.native_blocks += 1
                self.native_records += count
                return self._positions[:used]
        self.python_blocks += 1
        self.python_records += count
        return None

    def receipt(self):
        return {'abi': ABI, 'enabled': self._filter is not None, 'disabled_reason': self.reason,
                'native_blocks': self.native_blocks, 'native_records': self.native_records,
                'python_blocks': self.python_blocks, 'python_records': self.python_records}
