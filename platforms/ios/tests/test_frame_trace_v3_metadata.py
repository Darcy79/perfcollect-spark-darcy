"""Offline tests for the bounded observed-layout V3 metadata reader."""
import hashlib
import json
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "docs-local/kimi-frame-v3-metadata-20261029"
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(FIXTURES)]
from build_fixture import ENVELOPE, HEADER, build_blob, cpu_metadata, raw_ref
from perfcollectios.frame_trace_v3_metadata import (
    V3MetadataError, V3MetadataLimits, _plist_descriptors, _preflight_graph, parse_v3_metadata)
from tools.analyze_frame_v3_metadata import analyze_reference

REAL = (
    (Path(__file__).resolve().parents[3].joinpath("docs-local/ios-frame-M2-retest-real-20261029/evidence"),
     1701692, 10459, "d8d7f1cef5b7f3a8e6e477749268b62c9de9be17054c38f2e65b82c33f4738e3", 6),
    (Path(__file__).resolve().parents[3].joinpath("docs-local/ios-frame-M2-real-20261029/evidence"),
     1713818, 10459, "6ad60a303e1f926492f178ff6938a49ed6268a3ece9c78e4595913e07444b14a", 5),
)


def parse(blob, **kwargs):
    return parse_v3_metadata(blob, raw_ref=kwargs.pop("ref", raw_ref(blob)), **kwargs)


def physical_refs(value):
    if isinstance(value, dict):
        if {"offset", "length", "sha256", "local_offset"} <= set(value):
            yield value
        for child in value.values():
            yield from physical_refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from physical_refs(child)


def cpu_span(blob):
    body = ENVELOPE.unpack_from(blob, 56)[2]
    return 72, 72 + body


def config_offset(blob):
    return HEADER.unpack_from(blob, 0)[2] + 16


def replace_cpu_plist(blob, value):
    start, end = cpu_span(blob)
    replacement = plistlib.dumps(value, fmt=plistlib.FMT_BINARY, sort_keys=False)
    if len(replacement) != end - start:
        raise ValueError("Test mutation must preserve the CPU plist length")
    return blob[:start] + replacement + blob[end:]


def evidence(directory, blob, *, offset=4096):
    directory.mkdir()
    prefix = bytes((index % 251 for index in range(offset)))
    trace = prefix + blob
    chunk = {"seq": 0, "offset": 0, "length": len(trace), "sha256": hashlib.sha256(trace).hexdigest()}
    (directory / "trace.bin").write_bytes(trace)
    (directory / "chunks.jsonl").write_text(json.dumps(chunk) + "\n", encoding="utf-8")
    rows = []
    for name in ("trace.bin", "chunks.jsonl"):
        data = (directory / name).read_bytes()
        rows.append({"file": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    (directory / "manifest.json").write_text(json.dumps({
        "schema": "perfcollectios-frame-trace-probe-v1", "files": rows}), encoding="utf-8")
    return raw_ref(blob, offset=offset, chunk_sha256=chunk["sha256"])


class MetadataContractTests(unittest.TestCase):
    def assertCode(self, code, blob, **kwargs):
        with self.assertRaises(V3MetadataError) as caught:
            parse(blob, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.as_dict()["status"], code)
        self.assertNotIn("metadata_parsed", caught.exception.as_dict()["status"])

    def test_dynamic_layout_fields_and_every_physical_ref(self):
        blob = build_blob(numer=7, denom=11, physical_cpus=3,
                          cpu_extra={"variable_length": "x" * 173},
                          config_extra={"other_length": b"y" * 89})
        ref = raw_ref(blob, offset=8192)
        result = parse(blob, ref=ref)
        self.assertEqual(result["status"], "metadata_parsed")
        self.assertEqual((result["timebase"]["numer"], result["timebase"]["denom"]), (7, 11))
        counts = result["cpu_metadata"]["declared_counts"]
        self.assertEqual(counts["physical_cpus"]["value"], 3)
        self.assertEqual(result["cpu_metadata"]["cpu_lists"]["kind_by_cpu"]["count"], 3)
        self.assertNotEqual(len(blob), 10459)
        self.assertFalse(result["generic_v3_event_support"])
        self.assertEqual(result["events_decoded"], 0)
        self.assertFalse(result["event_payloads_present"])
        self.assertTrue(result["complete_for_observed_layout"])
        self.assertEqual(result["trace_configuration"]["fields"]["owner_pid"]["semantic_scope"],
                         "trace_owner_only_not_event_pid")
        refs = list(physical_refs(result))
        self.assertGreater(len(refs), 20)
        for item in refs:
            local, length = item["local_offset"], item["length"]
            raw = blob[local:local + length]
            self.assertEqual(len(raw), length)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), item["sha256"])
            self.assertEqual(item["offset"], ref["offset"] + local)

    def test_boot_uuid_is_hashed_and_absent_from_json(self):
        blob = build_blob()
        ref = {**raw_ref(blob), "unexpected_extra": "00000000-0000-0000-0000-000000000001"}
        encoded = json.dumps(parse(blob, ref=ref)).encode("utf-8")
        identity = parse(blob)["boot_identity"]
        self.assertNotIn(b"00000000-0000-0000-0000-000000000001", encoded)
        self.assertIsNone(identity["value"])
        self.assertEqual(identity["value_sha256"], hashlib.sha256(
            b"00000000-0000-0000-0000-000000000001").hexdigest())
        missing = build_blob(cpu_extra={"boot_uuid": None})
        self.assertEqual(parse(missing)["boot_identity"]["status"], "unknown")

    def test_raw_ref_validation_and_physical_overflow(self):
        blob = build_blob()
        for change in ({"length": len(blob) + 1}, {"sha256": "0" * 64},
                       {"offset": -1}, {"chunk_seq": True}, {"length": 2 ** 63}):
            ref = raw_ref(blob)
            ref.update(change)
            self.assertCode("malformed", blob, ref=ref)
        self.assertCode("malformed", blob, ref=raw_ref(blob, offset=2 ** 63 - 1))
        self.assertCode("malformed", bytearray(blob))

    def test_limits_are_positive_and_hard_capped(self):
        for kwargs in ({"input_bytes": 0}, {"tag_depth": True}, {"plist_objects": 4097},
                       {"output_bytes": 1024 ** 2 + 1}):
            with self.assertRaises(ValueError):
                V3MetadataLimits(**kwargs)


class EnvelopeRejectionTests(unittest.TestCase):
    def assertCode(self, code, blob, **kwargs):
        with self.assertRaises(V3MetadataError) as caught:
            parse(blob, **kwargs)
        self.assertIn(caught.exception.code, (code,) if isinstance(code, str) else code)

    def test_root_child_and_config_length_or_parent_overflow(self):
        for offset, delta in ((8, -1), (64, 16), (config_offset(build_blob()) + 8, 1)):
            blob = bytearray(build_blob())
            struct.pack_into("<Q", blob, offset, struct.unpack_from("<Q", blob, offset)[0] + delta)
            self.assertCode(("malformed", "unsupported"), bytes(blob))
        blob = bytearray(build_blob())
        struct.pack_into("<Q", blob, 8, 24)
        self.assertCode("malformed", bytes(blob))

    def test_every_unknown_tag_or_subtag_is_unsupported(self):
        original = build_blob()
        for offset in (0, 56, config_offset(original)):
            blob = bytearray(original)
            struct.pack_into("<I", blob, offset, 0x12345678)
            self.assertCode("unsupported", bytes(blob))
        blob = bytearray(original)
        struct.pack_into("<I", blob, 60, 2)
        self.assertCode("unsupported", bytes(blob))

    def test_nonzero_padding_trailing_data_and_truncation(self):
        original = bytearray(build_blob())
        cpu_end = 56 + 16 + ENVELOPE.unpack_from(original, 56)[2]
        tail = cpu_end + (-cpu_end % 8)
        self.assertGreater(tail, cpu_end)
        original[cpu_end] = 1
        self.assertCode("malformed", bytes(original))
        blob = build_blob()
        self.assertCode("malformed", blob + b"\0")
        for length in (0, 1, 55, len(blob) - 1):
            self.assertCode("malformed", blob[:length])

    def test_only_observed_sixteen_byte_tail_is_complete(self):
        accepted = parse(build_blob(tail_data=bytes(range(16))))
        self.assertEqual(accepted["status"], "metadata_parsed")
        self.assertTrue(accepted["complete_for_observed_layout"])
        self.assertFalse(accepted["event_payloads_present"])
        self.assertEqual(accepted["tags"][2]["body_length"], 16)
        for length in (0, 15, 17, 80):
            with self.subTest(length=length):
                blob = build_blob(tail_data=bytes(range(length)))
                with self.assertRaises(V3MetadataError) as caught:
                    parse(blob)
                error = caught.exception.as_dict()
                self.assertEqual(error["status"], "unsupported")
                self.assertEqual(error["evidence"]["body_length"], length)
                self.assertNotIn("complete_for_observed_layout", error)
                self.assertNotIn("event_payloads_present", error)

    def test_zero_timebase_and_conflicting_cpu_declarations(self):
        for index in (4, 5):
            blob = bytearray(build_blob())
            struct.pack_into("<I", blob, index * 4, 0)
            self.assertCode("malformed", bytes(blob))
        for extra in ({"physical_cpus": 0}, {"active_cpus": 7}, {"max_cpus": 5},
                      {"kind_by_cpu": [0]}, {"die_by_cpu": [0] * 5 + [True]},
                      {"cluster_by_cpu": "not-a-list"}):
            self.assertCode("malformed", build_blob(cpu_extra=extra))

    def test_config_integer_overflow_and_wrong_types(self):
        for extra in ({"owner_pid": 2 ** 63}, {"owner_pid": -1},
                      {"kdebug_procfilt_mode": 2 ** 63},
                      {"kdebug_wrapping": 1}, {"kdebug_typefilter": "not-bytes"}):
            self.assertCode(("malformed", "unsupported"), build_blob(config_extra=extra))


class BoundedPlistTests(unittest.TestCase):
    def assertCode(self, code, blob, **kwargs):
        with self.assertRaises(V3MetadataError) as caught:
            parse(blob, **kwargs)
        self.assertIn(caught.exception.code, (code,) if isinstance(code, str) else code)

    def mutate_cpu_descriptor(self, blob, callback):
        start, end = cpu_span(blob)
        data = bytearray(blob[start:end])
        descriptors, top = _plist_descriptors(bytes(data), V3MetadataLimits())
        callback(data, descriptors, top, data[-25])
        return blob[:start] + bytes(data) + blob[end:]

    def test_duplicate_dictionary_key_and_out_of_range_reference(self):
        blob = build_blob()
        def duplicate(data, descriptors, top, ref_size):
            descriptor = descriptors[top]
            refs = descriptor["refs"]
            count = len(refs) // 2
            struct.pack_into(">I", data, descriptor["data"] + ref_size, refs[0])
            self.assertGreaterEqual(count, 2)
        self.assertCode("malformed", self.mutate_cpu_descriptor(blob, duplicate))
        def invalid(data, descriptors, top, ref_size):
            struct.pack_into(">I", data, descriptors[top]["data"], len(descriptors))
        self.assertCode("malformed", self.mutate_cpu_descriptor(blob, invalid))

    def test_cycle_is_rejected_before_plistlib_loads(self):
        nested = cpu_metadata(extra={"cycle": [["leaf"]]})
        blob = build_blob(cpu_data=plistlib.dumps(nested, fmt=plistlib.FMT_BINARY, sort_keys=False))
        def cycle(data, descriptors, top, ref_size):
            arrays = [index for index, row in enumerate(descriptors) if row["kind"] == 10]
            target = next(index for index in arrays if descriptors[index]["refs"])
            struct.pack_into(">I", data, descriptors[target]["data"], target)
        mutated = self.mutate_cpu_descriptor(blob, cycle)
        with patch("perfcollectios.frame_trace_v3_metadata.plistlib.loads",
                   side_effect=AssertionError("loads must not be reached")):
            self.assertCode("malformed", mutated)

    def test_depth_is_rejected_before_plistlib_loads(self):
        value = "leaf"
        for _ in range(7):
            value = [value]
        data = plistlib.dumps(cpu_metadata(extra={"deep": value}), fmt=plistlib.FMT_BINARY)
        blob = build_blob(cpu_data=data)
        with patch("perfcollectios.frame_trace_v3_metadata.plistlib.loads",
                   side_effect=AssertionError("loads must not be reached")):
            self.assertCode("budget_exceeded", blob, limits=V3MetadataLimits(plist_depth=4))

    def test_shared_node_still_uses_its_deepest_path(self):
        descriptors = [{"kind": 13, "refs": [1, 2]},
                       {"kind": 10, "refs": [3]}, {"kind": 10, "refs": [4]},
                       {"kind": 5, "refs": []}, {"kind": 10, "refs": [3]}]
        with self.assertRaises(V3MetadataError) as caught:
            _preflight_graph(descriptors, 0, V3MetadataLimits(plist_depth=2))
        self.assertEqual(caught.exception.code, "budget_exceeded")

    def test_duplicate_offset_and_unknown_object_type(self):
        blob = build_blob()
        def duplicate_offset(data, descriptors, top, ref_size):
            trailer = data[-32:]
            offset_size = trailer[6]
            table = len(data) - 32 - len(descriptors) * offset_size
            first = data[table:table + offset_size]
            data[table + offset_size:table + 2 * offset_size] = first
        self.assertCode("malformed", self.mutate_cpu_descriptor(blob, duplicate_offset))
        start, _ = cpu_span(blob)
        damaged = bytearray(blob)
        damaged[start] = 0x70
        self.assertCode(("malformed", "unsupported"), bytes(damaged))

    def test_overwide_integer_and_integer_overflow(self):
        self.assertCode("unsupported", build_blob(config_extra={"owner_pid": 2 ** 63}))

    def test_all_input_plist_graph_and_output_budgets(self):
        blob = build_blob(cpu_extra={"long_string": "x" * 300})
        cases = (
            V3MetadataLimits(input_bytes=len(blob) - 1),
            V3MetadataLimits(tag_records=1),
            V3MetadataLimits(tag_depth=1),
            V3MetadataLimits(plist_bytes=32),
            V3MetadataLimits(plist_objects=4),
            V3MetadataLimits(container_items=2),
            V3MetadataLimits(reference_total=4),
            V3MetadataLimits(string_bytes=8),
            V3MetadataLimits(key_bytes=2),
            V3MetadataLimits(output_bytes=16),
        )
        for limits in cases:
            with self.subTest(limits=limits):
                self.assertCode("budget_exceeded", blob, limits=limits)


class AnalyzerToolTests(unittest.TestCase):
    def test_readonly_end_to_end_exclusive_output_and_reference_failures(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "docs-local") as temp:
            root = Path(temp)
            blob = build_blob()
            source = root / "source"
            ref = evidence(source, blob)
            before = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in source.iterdir()}
            with patch("socket.create_connection", side_effect=AssertionError("network forbidden")):
                report = analyze_reference(source, root / "out", offset=ref["offset"],
                    length=ref["length"], sha256=ref["sha256"], chunk_seq=0)
            self.assertEqual(report["metadata"]["status"], "metadata_parsed")
            self.assertTrue(report["source_files_unchanged"])
            self.assertFalse(report["device_commands"])
            self.assertEqual(before, {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                      for path in source.iterdir()})
            with self.assertRaises(FileExistsError):
                analyze_reference(source, root / "out", offset=ref["offset"],
                    length=ref["length"], sha256=ref["sha256"], chunk_seq=0)
            with self.assertRaises(ValueError):
                analyze_reference(source, source / "inside", offset=ref["offset"],
                    length=ref["length"], sha256=ref["sha256"], chunk_seq=0)
            for name, kwargs in (("bad-sha", {"sha256": "0" * 64}),
                                 ("bad-range", {"offset": 1}), ("bad-chunk", {"chunk_seq": 2})):
                arguments = {"offset": ref["offset"], "length": ref["length"],
                             "sha256": ref["sha256"], "chunk_seq": 0}
                arguments.update(kwargs)
                with self.assertRaises(V3MetadataError):
                    analyze_reference(source, root / name, **arguments)
                self.assertFalse((root / name).exists())

    def test_manifest_and_chunk_integrity_fail_closed(self):
        for target in ("manifest", "chunk-index", "trace"):
            with self.subTest(target=target), tempfile.TemporaryDirectory(dir=ROOT / "docs-local") as temp:
                root = Path(temp)
                blob = build_blob()
                source = root / "source"
                ref = evidence(source, blob)
                if target == "manifest":
                    (source / "manifest.json").write_text("{}", encoding="utf-8")
                elif target == "chunk-index":
                    (source / "chunks.jsonl").write_text('{"seq":1}\n', encoding="utf-8")
                else:
                    (source / "trace.bin").write_bytes(b"damaged")
                with self.assertRaises(V3MetadataError):
                    analyze_reference(source, root / "out", offset=ref["offset"],
                        length=ref["length"], sha256=ref["sha256"], chunk_seq=0)
                self.assertFalse((root / "out").exists())

    def test_import_does_not_load_device_sdk(self):
        command = ('import sys;sys.path[:0]=[".","src"];import tools.analyze_frame_v3_metadata;'
                   'assert not any(x.startswith("pymobiledevice3") for x in sys.modules)')
        result = subprocess.run([sys.executable, "-B", "-c", command], cwd=ROOT,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))


@unittest.skipUnless(all(path.is_dir() for path, *_ in REAL), "saved real M2 evidence not present")
class SavedRealEvidenceTests(unittest.TestCase):
    def test_two_saved_real_segments_parse_readonly(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "docs-local") as temp:
            for index, (source, offset, length, sha, seq) in enumerate(REAL):
                with self.subTest(source=source):
                    before = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in source.iterdir() if path.is_file()}
                    report = analyze_reference(source, Path(temp) / str(index), offset=offset,
                                               length=length, sha256=sha, chunk_seq=seq)
                    metadata = report["metadata"]
                    self.assertEqual(metadata["status"], "metadata_parsed")
                    self.assertEqual(metadata["events_decoded"], 0)
                    self.assertFalse(metadata["event_payloads_present"])
                    self.assertTrue(report["source_files_unchanged"])
                    self.assertEqual(before, {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                              for path in source.iterdir() if path.is_file()})


if __name__ == "__main__":
    unittest.main()
