import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "collector"))
from prepared_downloads import DownloadBusy, PreparedDownloads


class PreparedDownloadsTests(unittest.TestCase):
    first = Path("first/perfcollect_a.jsonl")
    second = Path("second/perfcollect_b.jsonl")
    third = Path("third/perfcollect_c.jsonl")

    def store(self, limit):
        downloads = PreparedDownloads(limit=limit)
        self.addCleanup(downloads.close)
        return downloads

    def test_same_report_concurrent_requests_and_combined_capacity(self):
        downloads = self.store(2)
        started, release = threading.Event(), threading.Event()

        def building(primary, stream):
            started.set()
            self.assertTrue(release.wait(5))
            stream.write(b"first")

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(downloads.prepare, self.first, building)
            try:
                self.assertTrue(started.wait(5))
                rejected = Mock()
                with self.assertRaises(DownloadBusy):
                    downloads.prepare(self.first, rejected)
                token = downloads.prepare(self.second, lambda p, stream: stream.write(b"second"))
                with self.assertRaises(DownloadBusy):
                    downloads.prepare(self.third, rejected)
                rejected.assert_not_called()
                stream, name = downloads.take(token)
                with stream:
                    self.assertEqual(name, "second.zip")
                    stream.seek(0)
                    self.assertEqual(stream.read(), b"second")
                self.assertIsNone(downloads.take(token))
                downloads.prepare(self.third, Mock())
            finally:
                release.set()
            first_stream, _ = downloads.take(pending.result(timeout=5))
            first_stream.close()

    def test_expiry_releases_capacity_and_stale_expiry_preserves_transferred_stream(self):
        downloads = self.store(1)
        files = []

        def build(primary, stream):
            files.append(stream)

        # Invoke timer callbacks explicitly, including one already queued when take() wins.
        with patch("prepared_downloads.threading.Timer") as timer_type:
            token = downloads.prepare(self.first, build)
            expiry = timer_type.call_args.args[1]
            args = timer_type.call_args.kwargs["args"]
            self.assertEqual(timer_type.call_args.args[0], downloads.ttl)
            self.assertEqual(args, (token,))
            timer_type.return_value.start.assert_called_once()
            self.assertFalse(files[0].closed)
            expiry(*args)
            self.assertTrue(files[0].closed)
            self.assertIsNone(downloads.take(token))

            fresh_token = downloads.prepare(self.first, build)
            transferred, _ = downloads.take(fresh_token)
            with transferred:
                expiry(fresh_token)
                downloads.close()
                self.assertFalse(transferred.closed)
                self.assertIsNone(downloads.take(fresh_token))

    def test_close_releases_ready_files_and_rejects_unfinished_build(self):
        downloads = self.store(2)
        streams = {}
        started, release = threading.Event(), threading.Event()

        def build(primary, stream):
            streams[primary] = stream
            if primary == self.second:
                started.set()
                self.assertTrue(release.wait(5))

        ready = downloads.prepare(self.first, build)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(downloads.prepare, self.second, build)
            try:
                self.assertTrue(started.wait(5))
                downloads.close()
                self.assertTrue(streams[self.first].closed)
                self.assertIsNone(downloads.take(ready))
                with self.assertRaises(DownloadBusy):
                    downloads.prepare(self.third, build)
                self.assertNotIn(self.third, streams)
            finally:
                release.set()
            with self.assertRaises(DownloadBusy):
                pending.result(timeout=5)
        self.assertTrue(streams[self.second].closed)

    def test_preparation_failure_closes_file_and_allows_immediate_retry(self):
        for failure in ("build", "timer"):
            with self.subTest(failure=failure):
                downloads = self.store(1)
                files = []

                def build(primary, stream):
                    files.append(stream)
                    if failure == "build":
                        raise RuntimeError("build failed")

                with patch("prepared_downloads.threading.Timer") as timer_type:
                    timer_type.return_value.start.side_effect = RuntimeError("timer failed")
                    with self.assertRaisesRegex(RuntimeError, failure + " failed"):
                        downloads.prepare(self.first, build)
                self.assertTrue(files[0].closed)
                token = downloads.prepare(self.first, Mock())
                stream, _ = downloads.take(token)
                stream.close()


if __name__ == "__main__":
    unittest.main()
