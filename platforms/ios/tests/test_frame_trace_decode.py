import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))  # Also support explicit isolated script runners importing tools.*.

from perfcollectios.frame_trace_decode import (
    DecodeLimits, KdebugV2Decoder, OnlineCandidateSummary, TRACE_LOST_EVENTS,
    TraceDecodeError, ticks_to_nanoseconds,
)


def record(debugid, ticks, tid=7, args=(0, 0, 0, 0), cpuid=0):
    return struct.pack("<QQQQQQIIQ", ticks, *args, tid, debugid, cpuid, 0)


def make_trace(records, threads=((7, 42, "ExampleApp"),), flags=1):
    prefix = b"\x00\x02\xaa\x55" + struct.pack("<IQIIQ", len(threads), 0, 0, flags, 0) + bytes(0x100)
    for tid, pid, name in threads:
        prefix += struct.pack("<QI20s", tid, pid, name.encode("utf-8"))
    prefix += bytes(-len(prefix) % 4096)
    return prefix + b"".join(records)


def codes(entries):
    return {"schema": "frame-trace-codes-v1", "entries": [
        {"debugid_hex": f"0x{debugid:08x}", "name": name} for debugid, name in entries]}


def config(numer=125, denom=3):
    return {"schema": "frame-trace-time-config-v1", "numer": numer, "denom": denom}


class IncrementalDecoderTests(unittest.TestCase):
    def setUp(self):
        self.codes = codes([(0x03100001, "CA_render_start"), (0x03100002, "CA_render_end"),
                            (0x08000000, "unrelated"), (TRACE_LOST_EVENTS, "TRACE_LOST_EVENTS")])
        self.records = [record(0x03100001, 2**63 + 17, args=(2**64 - 1, 0, 3, 4)),
                        record(0x03100002, 2**63 + 27), record(0xDEADBEEF, 2**63 + 30)]

    def decode(self, raw, splits):
        decoder = KdebugV2Decoder(trace_codes=self.codes, time_config=config())
        events = []
        position = 0
        for size in splits:
            events.extend(decoder.feed(raw[position:position + size]))
            position += size
        events.extend(decoder.feed(raw[position:]))
        return events, decoder.finish()

    def test_one_shot_arbitrary_and_byte_splits_are_identical(self):
        raw = make_trace(self.records)
        whole, terminal = self.decode(raw, [len(raw)])
        bytewise, byte_terminal = self.decode(raw, [1] * len(raw))
        odd, _ = self.decode(raw, [1, 2, 287, 31, 4093, 63, 65])
        self.assertEqual(whole, bytewise)
        self.assertEqual(whole, odd)
        self.assertEqual(terminal, byte_terminal)
        self.assertEqual([event["record_seq"] for event in whole], [0, 1, 2])
        self.assertEqual([event["raw"]["offset"] for event in whole], [4096, 4160, 4224])
        self.assertTrue(all(event["raw"]["length"] == 64 for event in whole))

    def test_feed_emits_complete_record_before_finish(self):
        raw = make_trace(self.records[:1])
        decoder = KdebugV2Decoder(trace_codes=self.codes, time_config=config())
        self.assertEqual(decoder.feed(raw[:-1]), [])
        events = decoder.feed(raw[-1:])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["function"], "start")
        self.assertEqual(events[0]["args"][0], 2**64 - 1)
        self.assertEqual(decoder.finish()["decoded_events"], 1)

    def test_uint64_exact_rational_and_zero_or_missing_timebase(self):
        events, _ = self.decode(make_trace(self.records[:1]), [5000])
        ticks = events[0]["native_ticks"]
        expected_numerator = ticks * 125
        self.assertEqual(events[0]["native_time"]["rational_nanoseconds"],
                         {"numerator": expected_numerator, "denominator": 3})
        self.assertIsNone(events[0]["native_time"]["nanoseconds"])
        self.assertEqual(ticks_to_nanoseconds(0, (125, 3))["nanoseconds"], 0)
        self.assertEqual(ticks_to_nanoseconds(3, (125, 3))["nanoseconds"], 125)
        self.assertEqual(ticks_to_nanoseconds(9, None)["status"], "unavailable")
        self.assertIsInstance(events[0]["native_ticks"], int)

    def test_start_end_unknown_and_loss_are_not_collapsed(self):
        lost = record(TRACE_LOST_EVENTS, 40)
        events, _ = self.decode(make_trace(self.records + [lost]), [5000])
        self.assertEqual([event["function"] for event in events[:2]], ["start", "end"])
        self.assertNotEqual(events[0]["debugid"], events[1]["debugid"])
        self.assertIsNone(events[2]["candidate_name"])
        self.assertFalse(events[2]["candidate"]["matched"])
        self.assertTrue(events[3]["loss_notification"])
        summary = OnlineCandidateSummary()
        for event in events:
            summary.observe(event)
        result = summary.finish()
        self.assertEqual(result["total_events"], 4)
        self.assertEqual(result["lost_notifications"], 1)
        unknown = next(row for row in result["candidates"] if row["eventid"] == 0xDEADBEEC)
        self.assertEqual(unknown["count"], 1)
        self.assertEqual(unknown["samples"][0]["raw"]["offset"], 4224)

    def test_unknown_ids_survive_no_keyword_match(self):
        raw = make_trace([record(0x01020304, 10)])
        decoder = KdebugV2Decoder(trace_codes=codes([]), time_config=config())
        events = decoder.feed(raw)
        summary = OnlineCandidateSummary()
        for event in events:
            summary.observe(event)
        result = summary.finish()
        self.assertEqual(result["keyword_matched_ids"], 0)
        self.assertEqual(result["keyword_unmatched_or_unknown_ids"], 1)
        self.assertFalse(result["no_keyword_match_means_no_frame_events"])

    def test_threadmap_missing_and_conflicting_duplicate(self):
        missing = KdebugV2Decoder().feed(make_trace(self.records[:1], threads=()))[0]
        self.assertIsNone(missing["pid"])
        conflict = KdebugV2Decoder().feed(make_trace(self.records[:1], threads=(
            (7, 42, "ExampleApp"), (7, 99, "Other"))))[0]
        self.assertIsNone(conflict["pid"])
        self.assertEqual(conflict["process"]["reason"], "conflicting_duplicate_threadmap_entry")

    def test_unknown_v3_non_little_endian_and_truncation_fail(self):
        for raw, code in ((b"\x00\x03\xaa\x55", "unsupported"),
                          (b"\x55\xaa\x02\x00", "unsupported"),
                          (make_trace(self.records[:1])[:-1], "truncated"),
                          (b"\x00\x02\xaa", "truncated")):
            with self.subTest(code=code, size=len(raw)):
                decoder = KdebugV2Decoder()
                with self.assertRaises(TraceDecodeError) as caught:
                    decoder.feed(raw)
                    decoder.finish()
                self.assertEqual(caught.exception.code, code)

    def test_feed_total_event_and_threadmap_budgets(self):
        with self.assertRaises(TraceDecodeError) as caught:
            KdebugV2Decoder(limits=DecodeLimits(feed_bytes=2)).feed(b"abc")
        self.assertEqual(caught.exception.code, "budget_exceeded")
        with self.assertRaises(TraceDecodeError):
            KdebugV2Decoder(limits=DecodeLimits(total_bytes=100)).feed(bytes(101))
        with self.assertRaises(TraceDecodeError):
            KdebugV2Decoder(limits=DecodeLimits(events=1)).feed(make_trace(self.records[:2]))
        header = b"\x00\x02\xaa\x55" + struct.pack("<IQIIQ", 65537, 0, 0, 1, 0)
        with self.assertRaises(TraceDecodeError) as caught:
            KdebugV2Decoder().feed(header)
        self.assertEqual(caught.exception.code, "budget_exceeded")

    def test_large_stream_online_aggregation_and_candidate_cap(self):
        records = [record(0x01000000 + index * 4, index) for index in range(4096)]
        raw = make_trace(records)
        limits = DecodeLimits(candidate_ids=2, samples_per_candidate=1)
        decoder = KdebugV2Decoder(limits=limits)
        summary = OnlineCandidateSummary(limits)
        for offset in range(0, len(raw), 997):
            for event in decoder.feed(raw[offset:offset + 997]):
                summary.observe(event)
        self.assertEqual(decoder.finish()["decoded_events"], 4096)
        result = summary.finish()
        self.assertEqual(result["total_events"], 4096)
        self.assertEqual(result["candidate_ids"], 2)
        self.assertEqual(result["overflowed_candidate_events"], 4094)
        self.assertTrue(all(len(row["samples"]) == 1 for row in result["candidates"]))

    def test_non_lp64_and_finish_then_feed_fail(self):
        with self.assertRaises(TraceDecodeError) as caught:
            KdebugV2Decoder().feed(make_trace([], flags=0))
        self.assertEqual(caught.exception.code, "unsupported")
        decoder = KdebugV2Decoder()
        decoder.feed(make_trace([]))
        decoder.finish()
        with self.assertRaises(TraceDecodeError):
            decoder.feed(b"")


class AnalyzerContractTests(unittest.TestCase):
    def make_fixture(self, root, *, complete=True):
        from tools.analyze_frame_trace import REQUIRED
        directory = root / "input"
        directory.mkdir()
        raw = make_trace([record(0x03100000, 1000), record(0x03100000, 2000)])
        chunks = []
        offset = 0
        for seq, end in enumerate((1, 287, 4097, len(raw))):
            block = raw[offset:end]
            chunks.append({"seq": seq, "offset": offset, "length": len(block),
                           "sha256": hashlib.sha256(block).hexdigest(),
                           "host_received_monotonic_ns": 100 + seq})
            offset = end
        (directory / "trace.bin").write_bytes(raw)
        (directory / "chunks.jsonl").write_text("".join(json.dumps(row) + "\n" for row in chunks),
                                                 encoding="utf-8")
        declared_codes=codes([(0x03100000, "CA_Frame")])
        declared_codes['source_domain_description']={'schema':'frame-cpu-domains-v1','format':'kdebug_v2_kd_buf',
            'rule':'synthetic_fixture_cpu_ids_v1','cpu_ids':[0]}
        (directory / "trace-codes.json").write_text(json.dumps(declared_codes),
                                                    encoding="utf-8")
        (directory / "time-config.json").write_text(json.dumps(config()), encoding="utf-8")
        process_map = {"schema": "frame-trace-process-map-v1", "snapshots": [
            {"host_monotonic_ns": 0, "processes": [{"pid": 42, "name": "ExampleApp",
             "app_id": "com.example.app", "process_instance": "instance-a", "threads": [{"tid": 7}]}]}]}
        (directory / "process-map.json").write_text(json.dumps(process_map), encoding="utf-8")
        manifest = {"schema": "perfcollectios-frame-trace-probe-v1", "execution": "synthetic",
                    "source_version": "fixture", "target": {"app_id": "com.example.app", "pid": 42,
                    "process_instance": "instance-a"}, "complete": complete, "truncated": not complete,
                    "event_loss": {"status": "known"}, "files": []}
        for name in REQUIRED:
            data = (directory / name).read_bytes()
            manifest["files"].append({"file": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return directory

    def test_read_only_end_to_end_and_exclusive_output(self):
        from tools.analyze_frame_trace import analyze_trace
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = self.make_fixture(root)
            before = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in directory.iterdir()}
            report = analyze_trace(directory, root / "output")
            after = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in directory.iterdir()}
            self.assertEqual(before, after)
            self.assertEqual(report["decoder"]["decoded_events"], 2)
            self.assertFalse(report["device_commands"])
            self.assertFalse(report["attribution"]["app_metrics_eligible"])
            self.assertEqual(report["attribution"]["attribution_counts"]["direct_process"], 2)
            self.assertTrue((root / "output" / "analysis.json").is_file())
            with self.assertRaises(FileExistsError):
                analyze_trace(directory, root / "output")

    def test_manifest_and_chunk_integrity_fail_closed(self):
        from tools.analyze_frame_trace import analyze_trace
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = self.make_fixture(root)
            (directory / "trace.bin").write_bytes((directory / "trace.bin").read_bytes()[:-1] + b"X")
            with self.assertRaises(TraceDecodeError) as caught:
                analyze_trace(directory, root / "output")
            self.assertEqual(caught.exception.code, "integrity_error")
            self.assertFalse((root / "output").exists())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = self.make_fixture(root)
            rows = [json.loads(line) for line in (directory / "chunks.jsonl").read_text().splitlines()]
            rows[1]["offset"] += 1
            (directory / "chunks.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
            manifest = json.loads((directory / "manifest.json").read_text())
            data = (directory / "chunks.jsonl").read_bytes()
            row = next(row for row in manifest["files"] if row["file"] == "chunks.jsonl")
            row.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            (directory / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaises(TraceDecodeError):
                analyze_trace(directory, root / "output")

    def test_incomplete_input_is_not_reported_as_complete_capture(self):
        from tools.analyze_frame_trace import analyze_trace
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = analyze_trace(self.make_fixture(root, complete=False), root / "output")
            self.assertEqual(report["analysis_status"], "parsed_incomplete_input")
            self.assertIn("input_trace_incomplete", report["attribution"]["blocking_reasons"])
            self.assertEqual(report["attribution"]["app_fps"]["status"], "not_proven")


if __name__ == "__main__":
    unittest.main()
