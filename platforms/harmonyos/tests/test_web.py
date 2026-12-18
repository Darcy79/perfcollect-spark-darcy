from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.catalog import list_runs, report_path  # noqa: E402
from perfcollectharmony.controller import CaptureController  # noqa: E402
from perfcollectharmony.session import SessionResult  # noqa: E402
from perfcollectharmony.sampling import SamplingError  # noqa: E402
from perfcollectharmony import web as web_module  # noqa: E402
from perfcollectharmony.web import make_server  # noqa: E402


def make_run(output: Path, run_id: str = "20260924_120000") -> Path:
    folder = output / run_id
    folder.mkdir()
    rows = [
        {"event": "meta", "schema_version": 1, "capture_mode": "session",
         "package": "com.example.app", "rounds": None},
        {"event": "sample", "round": 0, "ts": 1000, "metrics": {
            "fps": {"value": 60, "unit": "fps", "source": "SP_daemon.fps",
                    "source_version": "unknown", "scope": "process", "reason_code": None},
        }},
        {"event": "end", "status": "complete", "sample_count": 1,
         "reason": "duration"},
    ]
    (folder / "capture.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    (folder / "capture.html").write_text("<h1>REPORT</h1>", encoding="utf-8")
    return folder


class ControllerTests(unittest.TestCase):
    def test_chunk_setting_survives_stop_and_reaches_worker(self):
        started = threading.Event()
        received = []
        def runner(package, duration, rounds, key, hdc, stop):
            received.append(rounds)
            started.set()
            stop.wait(2)
            return SessionResult(Path('output/20261008_120000/capture.jsonl'), None, 0, 'complete', 'user_stop')
        controller = CaptureController(Path('output'), runner=runner)
        controller.start('com.example.app', chunk_rounds=3)
        try:
            self.assertTrue(started.wait(1))
            self.assertEqual(3, controller.stop()['chunk_rounds'])
        finally:
            controller.stop()
            controller.wait(2)
        self.assertEqual([3], received)
        self.assertEqual(3, controller.status()['chunk_rounds'])


    def test_start_stop_and_one_active_session(self):
        started = threading.Event()

        def runner(package, duration, rounds, key, hdc, stop):
            started.set()
            stop.wait(2)
            return SessionResult(Path("output/20260924_120001/capture.jsonl"), None,
                                 2, "complete", "user_stop")

        controller = CaptureController(Path("output"), runner=runner)
        controller.start("com.example.app", duration_s=0)
        self.assertTrue(started.wait(1))
        with self.assertRaisesRegex(RuntimeError, "已有采集"):
            controller.start("com.example.app")
        self.assertEqual("stopping", controller.stop()["phase"])
        self.assertTrue(controller.wait(2))
        self.assertEqual({"phase": "complete", "package": "com.example.app",
                          "sample_count": 2, "run_id": "20260924_120001",
                          "reason": "user_stop", "chunk_rounds": 10, "report_result": {"status": "missing", "reason": None}}, controller.status())

    def test_invalid_request_does_not_start_worker(self):
        controller = CaptureController(Path("output"), runner=lambda *args: None)
        with self.assertRaises(SamplingError):
            controller.start("bad;package")
        with self.assertRaises(ValueError):
            controller.start("com.example.app", duration_s=float("nan"))
        self.assertEqual("idle", controller.status()["phase"])

    def test_live_projection_uses_harmony_metric_model(self):
        controller = CaptureController(Path("output"), runner=lambda *args: None)
        sample = {"event": "sample", "round": 0, "ts": 1000,
                  "metrics": {"fps": {"value": 59, "unit": "fps", "source": "SP_daemon.fps",
                                      "source_version": "unknown", "scope": "process",
                                      "reason_code": None}}}
        controller._set_progress(1, Path("output/20260924_120001/capture.jsonl"), sample)
        latest = controller.latest()
        self.assertEqual(1, len(latest["points"]))
        self.assertEqual(59, latest["points"][0]["metrics"]["fps"]["value"])
        self.assertEqual("SP_daemon.fps", latest["points"][0]["metrics"]["fps"]["source"])
        self.assertIsNone(latest["points"][0]["metrics"]["cpu_total_pct"]["value"])


class CatalogTests(unittest.TestCase):
    def test_history_and_safe_report_path(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            make_run(output)
            runs = list_runs(output)
            self.assertEqual(1, len(runs))
            self.assertEqual(("complete", 1, True),
                             (runs[0]["status"], runs[0]["sample_count"], runs[0]["has_report"]))
            self.assertEqual("capture.html", report_path(output, runs[0]["run_id"]).name)
            with self.assertRaises(ValueError):
                report_path(output, "..")
            with self.assertRaises(ValueError):
                report_path(output, "20260924_120000/../../outside")


class WebTests(unittest.TestCase):
    def test_csv_download_preserves_capture_directory_and_rejects_bad_path(self):
        workspace = tempfile.TemporaryDirectory()
        output = Path(workspace.name)
        folder = make_run(output)
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        server = make_server(CaptureController(output), output, port=0, history_only=True)
        server.timeout = 0.05
        stopping = threading.Event()
        workers = []

        def start_request(request, address):
            # An unfinished handler keeps its temporary files alive even if the bounded join fails.
            def serve_request(temporary_directory):
                server.process_request_thread(request, address)

            worker = threading.Thread(target=serve_request, args=(workspace,), daemon=True)
            workers.append(worker)
            worker.start()

        def listen():
            while not stopping.is_set():
                server.handle_request()

        server.process_request = start_request
        listener = threading.Thread(target=listen, daemon=True)
        listener.start()
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
        started = time.perf_counter()
        milestones = {}
        original_export = web_module.export_csv

        def timed_export(*args, **kwargs):
            milestones['export entered'] = time.perf_counter() - started
            try:
                return original_export(*args, **kwargs)
            finally:
                milestones['export exited'] = time.perf_counter() - started

        export_patch = patch.object(web_module, 'export_csv', timed_export)
        export_patch.start()
        phase = 'download headers'
        try:
            conn.request('GET', '/api/csv?run_id=' + folder.name)
            response = conn.getresponse()
            milestones[phase] = time.perf_counter() - started
            self.assertEqual(200, response.status)
            self.assertIn('attachment', response.getheader('Content-Disposition'))
            phase = 'download body'
            payload = response.read()
            milestones[phase] = time.perf_counter() - started
            self.assertEqual(len(payload), int(response.getheader('Content-Length')))
            self.assertIn('SP_daemon.fps', payload.decode('utf-8-sig'))
            phase = 'path traversal rejection'
            conn.request('GET', '/api/csv?run_id=../../outside')
            response = conn.getresponse()
            self.assertEqual(404, response.status)
            response.read()
            milestones[phase] = time.perf_counter() - started
            phase = 'capture directory contents'
            self.assertEqual(before, {p.name: p.read_bytes() for p in folder.iterdir()})
        finally:
            first_error = sys.exc_info()[1]
            failed_at = time.perf_counter() - started
            cleanup_error = None
            active = True
            try:
                stopping.set()
                conn.close()
                deadline = time.monotonic() + 10
                listener.join(max(0, deadline - time.monotonic()))
                server.server_close()
                for worker in workers:
                    worker.join(max(0, deadline - time.monotonic()))
                active = listener.is_alive() or any(worker.is_alive() for worker in workers)
                if not active:
                    workspace.cleanup()
            except Exception as exc:
                cleanup_error = exc
            finally:
                export_patch.stop()
            first_error_type = type(first_error).__name__ if first_error is not None else None
            diagnostic = (f'phase={phase}, elapsed={failed_at:.3f}s, milestones={milestones}, '
                          f'cleanup={time.perf_counter() - started - failed_at:.3f}s, '
                          f'first_error_type={first_error_type}, threads_alive={active}, '
                          f'cleanup_error={cleanup_error!r}')
            if first_error is not None:
                print(diagnostic, file=sys.stderr)
            elif active or cleanup_error is not None:
                self.fail(diagnostic)


    def test_runs_api_reuses_server_cache_and_refreshes_appends(self):
        from unittest.mock import patch
        from perfcollectharmony import catalog as catalog_module
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            folder = make_run(output)
            server = make_server(CaptureController(output), output, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                with patch.object(catalog_module, '_read_run', wraps=catalog_module._read_run) as read:
                    for _ in range(2):
                        conn.request('GET', '/api/runs')
                        response = conn.getresponse()
                        self.assertEqual(200, response.status)
                        self.assertEqual(1, json.loads(response.read())['runs'][0]['sample_count'])
                    self.assertEqual(1, read.call_count)
                    with (folder / 'capture.jsonl').open('a', encoding='utf-8') as handle:
                        handle.write('\n')
                    conn.request('GET', '/api/runs')
                    response = conn.getresponse()
                    self.assertEqual(200, response.status)
                    response.read()
                    self.assertEqual(2, read.call_count)
            finally:
                conn.close()
                server.shutdown()
                server.server_close()
                thread.join(2)


    def test_report_page_api_and_parameter_bounds(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            make_run(output)
            server = make_server(CaptureController(output), output, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                for query, expected in [('offset=0&limit=1', 200), ('offset=-1', 400),
                                        ('limit=1001', 400), ('offset=no', 400)]:
                    conn.request('GET', '/api/report?run_id=20260924_120000&' + query)
                    response = conn.getresponse()
                    self.assertEqual(expected, response.status)
                    model = json.loads(response.read())
                    if expected == 200:
                        self.assertEqual(1, model['page']['total'])
                        self.assertEqual(1, len(model['points']))
            finally:
                conn.close()
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_large_report_stream_preserves_bytes_and_persistent_connection(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            folder = make_run(output)
            payload = ('<p>报告</p>' * 30000).encode('utf-8')
            (folder / 'capture.html').write_bytes(payload)
            server = make_server(CaptureController(output), output, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                conn.request('GET', '/reports/' + folder.name)
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                self.assertEqual(len(payload), int(response.getheader('Content-Length')))
                self.assertEqual(payload, response.read())
                conn.request('GET', '/api/status')
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                self.assertEqual('idle', json.loads(response.read())['phase'])
            finally:
                conn.close()
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_missing_or_invalid_content_length_is_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            controller = CaptureController(output, runner=lambda *args: self.fail("capture started"))
            server = make_server(controller, output, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for content_length in (None, "invalid"):
                    with self.subTest(content_length=content_length):
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        conn.putrequest("POST", "/api/start")
                        conn.putheader("Content-Type", "application/json")
                        if content_length is not None:
                            conn.putheader("Content-Length", content_length)
                        conn.endheaders()
                        response = conn.getresponse()
                        self.assertEqual(400, response.status)
                        self.assertIn("error", json.loads(response.read()))
                        conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_early_post_rejections_drain_body_on_separate_connections(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            controller = CaptureController(output, runner=lambda *args: self.fail("capture started"))
            for history_only, headers, body, expected in (
                (True, {}, b'{"package":"com.example.app"}', 403),
                (False, {"Host": "untrusted.example"}, b'{"package":"com.example.app"}', 403),
                (False, {"Origin": "https://untrusted.example"}, b'{"package":"com.example.app"}', 403),
                (False, {"Content-Type": "text/plain"}, b'{"package":"com.example.app"}', 415),
                (False, {}, b"x" * 4097, 400),
                (False, {}, b"{broken json", 400),
            ):
                with self.subTest(history_only=history_only, headers=headers, size=len(body)):
                    server = make_server(controller, output, port=0, history_only=history_only)
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        request_headers = {"Content-Type": "application/json", **headers}
                        conn.request("POST", "/api/start", body, request_headers)
                        response = conn.getresponse()
                        self.assertEqual(11, response.version)
                        self.assertEqual(expected, response.status)
                        self.assertIn("error", json.loads(response.read()))
                        conn.close()
                    finally:
                        server.shutdown()
                        server.server_close()
                        thread.join(2)
            self.assertEqual("idle", controller.status()["phase"])

    def test_history_only_page_rejects_capture_without_device(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            make_run(output)
            controller = CaptureController(output, runner=lambda *args: self.fail("capture started"))
            server = make_server(controller, output, port=0, history_only=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                conn.request("GET", "/")
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                self.assertIn(b'data-history-only="1"', response.read())
                conn.request("GET", "/api/runs")
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                self.assertEqual(1, len(json.loads(response.read())["runs"]))
                for route in ("/api/start", "/api/stop"):
                    conn.request("POST", route, "{}", {"Content-Type": "application/json"})
                    response = conn.getresponse()
                    self.assertEqual(403, response.status)
                    response.read()
                self.assertEqual("idle", controller.status()["phase"])
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_loopback_api_and_report(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            make_run(output)
            started = threading.Event()

            def runner(package, duration, rounds, key, hdc, stop):
                started.set()
                stop.wait(2)
                return SessionResult(output / "20260924_120000" / "capture.jsonl", None,
                                     1, "complete", "user_stop")

            controller = CaptureController(output, runner=runner)
            server = make_server(controller, output, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                conn.request("GET", "/api/runs")
                response = conn.getresponse()
                payload = json.loads(response.read())
                self.assertEqual(200, response.status)
                self.assertEqual("20260924_120000", payload["runs"][0]["run_id"])

                conn.request("GET", "/api/metrics")
                response = conn.getresponse()
                metrics = json.loads(response.read())["metrics"]
                self.assertEqual(200, response.status)
                self.assertIn({"key": "fps", "label": "FPS", "unit": "fps"}, metrics)

                conn.request("GET", "/api/report?run_id=20260924_120000")
                response = conn.getresponse()
                model = json.loads(response.read())
                self.assertEqual(200, response.status)
                self.assertEqual(60, model["points"][0]["metrics"]["fps"]["value"])
                self.assertIsNone(model["points"][0]["metrics"]["cpu_total_pct"]["value"])

                conn.request("GET", "/api/latest")
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                self.assertEqual([], json.loads(response.read())["points"])

                conn.request("GET", "/reports/20260924_120000")
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                self.assertIn(b"REPORT", response.read())

                conn.request("GET", "/reports/%2E%2E")
                response = conn.getresponse()
                self.assertEqual(404, response.status)
                response.read()

                conn.request("POST", "/api/start", "{}", {"Content-Type": "text/plain"})
                response = conn.getresponse()
                self.assertEqual(415, response.status)
                response.read()

                conn.request("POST", "/api/start", "{}", {
                    "Content-Type": "application/json", "Origin": "https://untrusted.example"})
                response = conn.getresponse()
                self.assertEqual(403, response.status)
                response.read()

                conn.request("POST", "/api/start", '{"package":"bad;package"}',
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(400, response.status)
                response.read()

                conn.request("POST", "/api/start",
                             '{"package":"com.example.app","chunk_rounds":1.5}',
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(400, response.status)
                response.read()

                conn.request("POST", "/api/start", '{"package":"com.example.app","duration":0}',
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(202, response.status)
                response.read()
                self.assertTrue(started.wait(1))

                conn.request("POST", "/api/start", '{"package":"com.example.app"}',
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(409, response.status)
                response.read()

                conn.request("POST", "/api/stop", "{}", {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(200, response.status)
                response.read()
                self.assertTrue(controller.wait(2))
                conn.request("GET", "/api/status")
                response = conn.getresponse()
                status = json.loads(response.read())
                self.assertEqual("complete", status["phase"])
                self.assertEqual(1, status["sample_count"])
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)


if __name__ == "__main__":
    unittest.main()


class ActiveCatalogWebTests(unittest.TestCase):
    def fetch_runs(self, controller, root):
        server = make_server(controller, root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        try:
            conn.request('GET', '/api/runs');response=conn.getresponse()
            self.assertEqual(200, response.status)
            return json.loads(response.read())['runs']
        finally:
            conn.close();server.shutdown();server.server_close();thread.join()

    def test_own_active_run_uses_durable_progress_and_completed_run_uses_disk(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);folder=make_run(root);controller=CaptureController(root)
            controller._status.update(phase='running',package='com.example.app',
                                      run_id=folder.name,sample_count=7)
            self.assertEqual(7,self.fetch_runs(controller,root)[0]['sample_count'])
            controller._status['phase']='complete'
            self.assertEqual(1,self.fetch_runs(controller,root)[0]['sample_count'])

    def test_other_output_controller_does_not_override_same_named_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);folder=make_run(root);controller=CaptureController(root/'other')
            controller._status.update(phase='running',package='com.example.app',
                                      run_id=folder.name,sample_count=7)
            self.assertEqual(1,self.fetch_runs(controller,root)[0]['sample_count'])
