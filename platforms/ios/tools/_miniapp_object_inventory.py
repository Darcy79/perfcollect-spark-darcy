"""Bounded Activity metadata inventory. It retains neither DATA nor message bodies."""
from collections import Counter
import ctypes as ct
import hashlib
import re

from perfcollectios.native_activity_decoder import Capacity, Decoder, NativeError

MAX_GROUPS = 96
MAX_EXAMPLES = 2
MAX_INPUT_BYTES = 6 << 20
MAX_ROWS = 65_536
TERMS = re.compile(rb'remote|context|transaction|commit|layer|surface|drawable|present|vsync|display|iomfb|swap|webgl|canvas|graphics|compositor', re.I)
SYMBOL = re.compile(rb'[A-Za-z][A-Za-z0-9_.:+-]{0,95}\Z')
WEBKIT_MARKERS = re.compile(rb'(?:[A-Za-z_][A-Za-z0-9_]{0,63}::){1,3}[A-Za-z_][A-Za-z0-9_]{0,63}|(?:transaction|layer|context|process|page|queue|surface|connection)(?:Identifier|ID|Id)', re.I)
FORMAT_ARGS = re.compile(rb'%(?:\{([^}]{1,120})\})?(?:[#0 +.-]*[0-9]*)?(?:hh|ll|h|l|z)?[diuoxXfFeEgGaAcsp@]')
OBJECT_LABEL = re.compile(rb'(?:transaction|layer|context|process|page|queue|surface|connection)(?:Identifier|ID|Id)\Z', re.I)
LABELED_ARG = re.compile(rb'\b([A-Za-z][A-Za-z0-9_]{0,47})\s*[:=]\s*\Z')
NAMED_FIELDS = re.compile(rb'\bname=([A-Za-z][A-Za-z0-9_]{0,47})\b')


class ObjectInventory(Decoder):
    def __init__(self, pids, *, frame_stats_only=False):
        self.frame_stats_only = frame_stats_only
        self.pids = set(pids)
        self.counts_by_pid = Counter()
        self.groups = {}
        self.omitted = 0
        self.seq = 0
        self.source_sha256 = None
        self.failure = None
        super().__init__(selection=0, capacity=Capacity(source_bytes=MAX_INPUT_BYTES, value_bytes=MAX_INPUT_BYTES,
                                                         selected_rows=MAX_ROWS))

    def _scalar(self, pointer, limit):
        if pointer and self.lib.ad_kind(pointer) == 1:
            length = self.lib.ad_length(pointer)
            if 0 < length <= limit:
                return ct.string_at(self.lib.ad_bytes(pointer), length)
        return b''

    def _message_shape(self, message):
        if not message:
            return {'kind': None, 'length': 0, 'items': []}
        kind, length = self.lib.ad_kind(message), self.lib.ad_length(message)
        items = []
        if kind == 2:
            for i in range(min(length, 24)):
                item = self.lib.ad_child(message, i)
                if not item or self.lib.ad_kind(item) != 2 or self.lib.ad_length(item) != 2:
                    items.append({'tag': None})
                    continue
                tag = self._scalar(self.lib.ad_child(item, 0), 48).rstrip(b'\0')
                value = self.lib.ad_child(item, 1)
                items.append({'tag': tag.decode('ascii') if SYMBOL.fullmatch(tag) else None,
                              'value_kind': self.lib.ad_kind(value) if value else None,
                              'value_length': self.lib.ad_length(value) if value else 0})
        return {'kind': kind, 'length': length, 'items': items}

    def _named_ids(self, template, message):
        if not message or self.lib.ad_kind(message) != 2 or self.lib.ad_length(message) > 32:
            return {}
        args = []
        for i in range(self.lib.ad_length(message)):
            item = self.lib.ad_child(message, i)
            if not item or self.lib.ad_kind(item) != 2 or self.lib.ad_length(item) != 2:
                return {}
            tag = self._scalar(self.lib.ad_child(item, 0), 48).rstrip(b'\0')
            if tag != b'narrative-text':
                args.append((tag, self.lib.ad_child(item, 1)))
        conversions = list(FORMAT_ARGS.finditer(template))
        if len(args) != len(conversions):
            return {}
        ids = {}
        for conversion, (tag, value) in zip(conversions, args):
            attrs = conversion.group(1) or b''
            flags = {part.strip() for part in attrs.split(b',')}
            if (b'public' not in flags or b'private' in flags
                    or tag not in (b'uint64', b'uint64-hex-lowercase', b'uint64-hex-uppercase')):
                continue
            marker = NAMED_FIELDS.search(attrs) or LABELED_ARG.search(template[:conversion.start()])
            raw = self._scalar(value, 8)
            if marker and OBJECT_LABEL.fullmatch(marker.group(1)) and raw:
                ids[marker.group(1).decode('ascii')] = str(int.from_bytes(raw, 'little'))
        return ids

    def _row(self, user, vm, table, row, n):
        try:
            columns = self.lib.ad_table_columns(vm, table)
            indexes = {self._scalar(self.lib.ad_child(columns, i), 64).split(b'\0', 1)[0]: i for i in range(n)}
            index = indexes.get(b'process')
            if index is None:
                return 0
            process = row[index]
            if process and self.lib.ad_kind(process) == 2 and self.lib.ad_length(process):
                process = self.lib.ad_child(process, 0)
            pid = int.from_bytes(self._scalar(process, 8), 'little')
            if pid not in self.pids:
                return 0
            self.counts_by_pid[pid] += 1

            def scalar(column, limit):
                index = indexes.get(column)
                return self._scalar(row[index], limit) if index is not None else b''

            table_name = self._scalar(self.lib.ad_table_name(vm, table), 96).rstrip(b'\0')
            symbols = tuple(scalar(name, 128).rstrip(b'\0') for name in
                            (b'subsystem', b'category', b'name', b'signpost-name', b'event-name'))
            frame_stats = b'PresentedFrameStats' in symbols[2:]
            if self.frame_stats_only and not frame_stats:
                return 0
            template = scalar(b'format-string', 2048).rstrip(b'\0')
            named = NAMED_FIELDS.findall(template)[:24]
            terms = sorted({term.lower().decode('ascii') for term in TERMS.findall(b' '.join((*symbols, *named)))})
            if not terms:
                return 0
            digest = hashlib.sha256(b'\0'.join((table_name, *symbols, template))).hexdigest()
            key = pid, digest
            if key not in self.groups:
                if len(self.groups) >= MAX_GROUPS:
                    self.omitted += 1
                    return 0
                safe_symbols = [value.decode('ascii') if SYMBOL.fullmatch(value) else None for value in symbols]
                self.groups[key] = {'pid': pid, 'profile_sha256': digest, 'terms': terms,
                                    'table': table_name.decode('ascii') if SYMBOL.fullmatch(table_name) else None,
                                    'symbols': safe_symbols, 'named_fields': [value.decode('ascii') for value in named],
                                    'rows': 0, 'examples': []}
                if symbols[0] == b'com.apple.WebKit' and symbols[1] in (b'Layers', b'RemoteLayerTree'):
                    self.groups[key]['template_markers'] = [
                        value.decode('ascii') for value in dict.fromkeys(WEBKIT_MARKERS.findall(template))]
                    self.groups[key]['columns'] = [value.decode('ascii') for value in indexes
                                                   if SYMBOL.fullmatch(value)][:32]
                    fmt_index = indexes.get(b'format-string')
                    raw_format = row[fmt_index] if fmt_index is not None else None
                    self.groups[key]['format_shape'] = {
                        'kind': self.lib.ad_kind(raw_format) if raw_format else None,
                        'length': self.lib.ad_length(raw_format) if raw_format else 0,
                        'conversion_count': len(FORMAT_ARGS.findall(template)),
                    }
                if symbols[:3] == (b'com.apple.coreanimation', b'IOMFBServer', b'FrameUpdate') and b'FrameGPUExecute' in named:
                    if all(32 <= byte <= 126 for byte in template) and len(template) <= 1024:
                        self.groups[key]['frame_template'] = template.decode('ascii')
            group = self.groups[key]
            group['rows'] += 1
            if len(group['examples']) < MAX_EXAMPLES:
                native_row = self.metrics()['rows'] - self._row_base
                raw_tick = scalar(b'time', 8)
                message = indexes.get(b'message')
                structure = {}
                if 'template_markers' in group:
                    pointer = row[message] if message is not None else None
                    structure = {'message_shape': self._message_shape(pointer),
                                 'explicit_public_object_ids': self._named_ids(template, pointer)}
                if frame_stats:
                    raw_path = scalar(b'process-image-path', 768).rstrip(b'\0')
                    structure.update(process_image_path_column=b'process-image-path' in indexes,
                                     process_image_path=raw_path.decode('utf-8', errors='replace') or None,
                                     scope_column=b'scope' in indexes)
                group['examples'].append({'source_seq': self.seq, 'native_row': native_row,
                    **structure,
                    'source_payload_sha256': self.source_sha256,
                    'identifier_hex': scalar(b'identifier', 16).hex() or None,
                    'scope_hex': scalar(b'scope', 16).hex() or None,
                    'native_tick': str(int.from_bytes(raw_tick, 'little')) if len(raw_tick) == 8 else None})
            return 0
        except Exception as exc:
            self._callback_error = exc
            return 1

    def observe(self, payload, seq):
        if self.failure is not None:
            return
        self.seq = seq
        self.source_sha256 = hashlib.sha256(payload).hexdigest()
        try:
            self.feed(payload, seq)
        except NativeError as exc:
            self.failure = exc.code
        except Exception as exc:
            self.failure = type(exc).__name__

    def project(self):
        vm = self.metrics()
        return {'status': 'observed_prefix' if self.failure is None else 'partial',
                'failure': self.failure, 'input_bytes': vm['input_bytes'], 'rows': vm['rows'],
                'carry_bytes': vm['carry_bytes'], 'max_input_bytes': MAX_INPUT_BYTES, 'max_rows': MAX_ROWS,
                'counts_by_pid': dict(self.counts_by_pid), 'omitted_group_rows': self.omitted,
                'groups': list(self.groups.values())}
