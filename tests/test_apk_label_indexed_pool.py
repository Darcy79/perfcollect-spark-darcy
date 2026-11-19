"""ARSC label lookup decodes only its referenced string, with bounded reads."""
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'collector'))
import apk_label


def pool(strings, utf8=True):
    offsets, parts, cursor = [], [], 0
    for text in strings:
        raw = text.encode('utf-8' if utf8 else 'utf-16le')
        value = (bytes((len(text), len(raw))) + raw + b'\0' if utf8 else
                 struct.pack('<H', len(raw)//2) + raw + b'\0\0')
        offsets.append(cursor)
        parts.append(value)
        cursor += len(value)
    start = 28 + len(strings)*4
    data = b''.join(parts)
    return (struct.pack('<HHIIIIII', 1, 28, start+len(data), len(strings), 0,
                        0x100 if utf8 else 0, start, 0) +
            struct.pack('<'+'I'*len(strings), *offsets) + data)


def arsc(strings, index):
    resource = (struct.pack('<HHIBBHII', 0x201, 20, 40, 1, 0, 0, 1, 24) +
                struct.pack('<IHHI', 0, 8, 0, 0) + struct.pack('<HBBI', 8, 0, 3, index))
    package = struct.pack('<HHII', 0x200, 12, 12+len(resource), 0x7f) + resource
    children = pool(strings) + package
    return struct.pack('<HHI', 2, 8, 8+len(children)) + children


class IndexedPoolTests(unittest.TestCase):
    def test_indexed_values_match_full_pool_in_both_encodings(self):
        for utf8 in (True, False):
            data = pool(['first', '应用名称', 'last-value'], utf8)
            for index, expected in enumerate(apk_label._parse_string_pool(data, 0)):
                self.assertEqual(apk_label._string_pool_at(data, 0, index), expected)

    def test_arsc_decodes_only_target_string(self):
        data = arsc(['unused-value']*10000 + ['目标应用'], 10000)
        with patch.object(apk_label, '_parse_string_pool', side_effect=AssertionError('full pool')), \
                patch.object(apk_label, '_read_uleb', wraps=apk_label._read_uleb) as read:
            self.assertEqual(apk_label.parse_arsc_label(data, 0x7f010000), '目标应用')
            self.assertEqual(read.call_count, 2)

    def test_invalid_index_and_hostile_count_return_none(self):
        data = pool(['first'])
        for index in (-1, 1, 0xffffffff, True):
            self.assertIsNone(apk_label._string_pool_at(data, 0, index))
        hostile = bytearray(data)
        struct.pack_into('<I', hostile, 8, 0xffffffff)
        self.assertIsNone(apk_label._string_pool_at(hostile, 0, 0))
        self.assertIsNone(apk_label.parse_arsc_label(arsc(['first'], 9), 0x7f010000))

    def test_offset_and_string_length_cannot_cross_pool_boundary(self):
        for utf8 in (True, False):
            data = bytearray(pool(['first'], utf8))
            struct.pack_into('<I', data, 28, len(data))
            self.assertIsNone(apk_label._string_pool_at(data+b'extra'*100, 0, 0))
            data = bytearray(pool(['first'], utf8))
            if utf8:
                data[33] = 100
            else:
                struct.pack_into('<H', data, 32, 100)
            self.assertIsNone(apk_label._string_pool_at(data+b'extra'*100, 0, 0))
            self.assertIsNone(apk_label._string_pool_at(data[:20], 0, 0))


if __name__ == '__main__':
    unittest.main()
