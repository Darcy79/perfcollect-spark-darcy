"""History catalog invariants without an HTTP server or a connected device."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "collector"))

import history_catalog
from platform_capture import FORMAT


class TestHistoryCatalog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.live = {}
        self.invalidated = []
        self.catalog = history_catalog.HistoryCatalog(
            self.root, status_snapshot=self.live.copy,
            invalidate_report=lambda path: self.invalidated.append(Path(path)))

    def test_live_count_never_replaces_terminal_count(self):
        name = "ios/capture.jsonl"
        report = self.root / name
        report.parent.mkdir()
        events = [
            {"event": "meta", "session_id": "A", "format": FORMAT, "platform": "ios"},
            {"event": "session_end", "session_id": "A", "payload": {"sample_count": 41}},
        ]
        report.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf8")
        self.live.update(running=True, report_name=name, capture_format=FORMAT,
                         platform="ios", platform_samples=39)
        with patch("history_catalog._sample_summary", wraps=history_catalog._sample_summary) as count:
            self.assertEqual(self.catalog.list_runs()[0]["points"], 39)
            self.assertEqual(count.call_count, 0)
            self.live.update(running=False, phase="saving")
            saved, = self.catalog.list_runs()
            self.assertEqual((saved["points"], saved["is_recording"]), (41, True))
            self.assertEqual(self.catalog.delete_run(name)[0], 409)
            self.live.update(phase="stopped")
            stopped, = self.catalog.list_runs()
            self.assertEqual((stopped["points"], stopped["is_recording"]), (41, False))
            self.assertEqual(count.call_count, 1)
        self.assertEqual(self.invalidated, [])

    def test_parallel_listings_share_counts_and_favorite_does_not_reread_report(self):
        report = self.root / "legacy.jsonl"
        report.write_text('{"t_ms":0}\n', encoding="utf8")
        with patch("history_catalog._sample_summary", wraps=history_catalog._sample_summary) as count:
            with ThreadPoolExecutor(max_workers=4) as pool:
                listings = list(pool.map(lambda _: self.catalog.list_runs(), range(8)))
            self.assertEqual([rows[0]["points"] for rows in listings], [1] * 8)
            self.assertEqual(self.catalog.set_favorite(report.name, True)[0], 200)
            self.assertTrue(self.catalog.list_runs()[0]["favorite"])
            self.assertEqual(count.call_count, 1)
            with report.open("a", encoding="utf8") as stream:
                stream.write('{"t_ms":500}\n')
            self.assertEqual(self.catalog.list_runs()[0]["points"], 2)
            self.assertEqual(count.call_count, 2)
        self.assertEqual(self.invalidated, [])
