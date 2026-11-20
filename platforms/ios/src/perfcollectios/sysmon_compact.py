"""Compact Sysmon NSKeyedArchive extraction. Unsupported packets keep the SDK path."""
import ctypes as ct
from hashlib import sha256
from pathlib import Path
import struct

ABI = 1
DLL = Path(__file__).resolve().parents[2] / 'native/sysmon_compact/build/sysmon_compact.dll'
DLL_SHA256 = 'c9d4913f2b4ac3b4bac0c1fc89daef9a6735032d3a1de34be5338af6323eb4ea'
RECORDS = 16384
MAX_BYTES = 4 * 1024**2
NULL, BOOL, INT, NEG, REAL32, REAL64, DATA, ASCII, UTF16, LIST, MUTABLE_LIST, DICT = range(12)


class _Record(ct.Structure):
    _fields_ = [('kind', ct.c_uint32), ('count', ct.c_uint32), ('value', ct.c_uint64)]


class CompactSysmon:
    """One decoder per Sysmon worker. It retains no payloads between calls."""
    def __init__(self, pids, *, dll=DLL, digest=None):
        pids = tuple(dict.fromkeys(pids))
        self.reason = None
        self.native_packets = 0
        self.fallback_packets = 0
        self._project = None
        if not 1 <= len(pids) <= 18 or any(type(pid) is not int or not 0 < pid < 2**32 for pid in pids):
            self.reason = 'unsupported_pid_binding'
            return
        try:
            dll = Path(dll).resolve()
            if sha256(dll.read_bytes()).hexdigest() != (digest if digest is not None else DLL_SHA256):
                self.reason = 'native_artifact_hash_mismatch'
                return
            lib = ct.CDLL(str(dll))
            lib.ios_sysmon_abi.argtypes = []
            lib.ios_sysmon_abi.restype = ct.c_uint32
            if lib.ios_sysmon_abi() != ABI:
                self.reason = 'native_abi_mismatch'
                return
            self._pids = (ct.c_uint32 * len(pids))(*pids)
            self._records = (_Record * RECORDS)()
            self._lib = lib
            project = lib.ios_sysmon_project
            project.argtypes = [ct.c_char_p, ct.c_size_t, ct.POINTER(ct.c_uint32), ct.c_uint32,
                                ct.POINTER(_Record), ct.c_uint32]
            project.restype = ct.c_uint32
            self._project = project
        except (OSError, AttributeError):
            self.reason = 'native_artifact_unavailable'

    def receipt(self):
        return {'enabled': self._project is not None, 'abi': ABI,
                'native_packets': self.native_packets, 'fallback_packets': self.fallback_packets,
                'disabled_reason': self.reason}

    def project(self, wire):
        if self._project is not None and type(wire) is bytes and 0 < len(wire) <= MAX_BYTES:
            used = self._project(wire, len(wire), self._pids, len(self._pids), self._records, RECORDS)
            if 0 < used <= RECORDS:
                try:
                    packet = self._materialize(wire, used)
                except (ValueError, UnicodeError):
                    pass
                else:
                    self.native_packets += 1
                    return packet
        self.fallback_packets += 1
        return None

    def _materialize(self, wire, used):
        from pymobiledevice3.dtx.ns_types import NSMutableArray

        offset = 0

        def value(depth):
            nonlocal offset
            if offset >= used or depth > 32:
                raise ValueError('Sysmon native record shape')
            kind, size, raw = self._records[offset].kind, self._records[offset].count, self._records[offset].value
            offset += 1
            if kind == NULL:
                return None
            if kind == BOOL:
                return bool(raw)
            if kind == INT:
                return raw
            if kind == NEG:
                return raw - 2**64
            if kind in (REAL32, REAL64):
                fmt = '>f' if kind == REAL32 else '>d'
                return struct.unpack(fmt, raw.to_bytes(4 if kind == REAL32 else 8, 'big'))[0]
            if kind in (DATA, ASCII, UTF16):
                if raw > len(wire) or size > len(wire) - raw:
                    raise ValueError('Sysmon native record range')
                content = wire[raw:raw + size]
                if kind == DATA:
                    return content
                return content.decode('ascii' if kind == ASCII else 'utf-16-be')
            if kind in (LIST, MUTABLE_LIST):
                items = [value(depth + 1) for _ in range(size)]
                return NSMutableArray(items) if kind == MUTABLE_LIST else items
            if kind == DICT:
                result = {}
                for _ in range(size):
                    key = value(depth + 1)
                    if type(key) not in (int, str) or key in result:
                        raise ValueError('Ambiguous Sysmon dictionary')
                    result[key] = value(depth + 1)
                return result
            raise ValueError('Unknown Sysmon native record')

        result = value(0)
        if offset != used or not isinstance(result, (dict, list)):
            raise ValueError('Incomplete Sysmon native record stream')
        return result
