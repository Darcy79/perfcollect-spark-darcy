"""Loopback-only capture controls and read-only historical report browser."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .catalog import RunCatalog, report_path, run_file_path
from .controller import CaptureController
from .dashboard import INDEX_HTML
from .report import PANELS, ReportError, load_view_model, export_csv
from .sampling import SamplingError
from .page_index import PageIndexCache
from .app_discovery import discover_apps, discover_devices
from .hdc import HdcClient, HdcError, find_hdc


def make_server(
    controller: CaptureController, output: Path, *, port: int = 8081,
    history_only: bool = False, client_factory=None,
) -> ThreadingHTTPServer:
    """Bind to loopback; the caller owns serve_forever/shutdown lifecycle."""

    catalog = RunCatalog(output)
    pages = PageIndexCache()
    device_client = client_factory or (lambda: HdcClient(find_hdc()))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, code: int, payload: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, code: int, value: dict) -> None:
            self._send(code, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _send_file(self, candidate: Path, content_type: str, download_name: str | None = None) -> None:
            with candidate.open('rb') as handle:
                size = candidate.stat().st_size
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(size))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Cache-Control', 'no-store')
                if download_name:
                    self.send_header('Content-Disposition', f'attachment; filename="{download_name}"')
                self.end_headers()
                remaining = size
                while remaining:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _trusted_host(self) -> bool:
            host = self.headers.get("Host", "")
            return host in {f"127.0.0.1:{self.server.server_port}",
                            f"localhost:{self.server.server_port}"}

        def do_GET(self) -> None:
            if not self._trusted_host():
                self._json(403, {"error": "仅允许本机访问"})
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/":
                page = INDEX_HTML.replace(
                    "<body>", f'<body data-history-only="{int(history_only)}">', 1)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif path in ("/api/devices", "/api/apps"):
                if history_only:
                    self._json(403, {"error": "历史看板不访问设备"})
                    return
                try:
                    client = device_client()
                    if path == "/api/devices":
                        data = discover_devices(client)
                    else:
                        key = parse_qs(parsed.query).get("connect_key", [None])[0]
                        data = discover_apps(client, key)
                    self._json(200, data)
                except (HdcError, OSError, ValueError) as exc:
                    self._json(503, {"error": f"设备信息不可读取：{exc}"})
            elif path == "/api/status":
                self._json(200, controller.status())
            elif path == "/api/latest":
                self._json(200, controller.latest())
            elif path == "/api/metrics":
                self._json(200, {"metrics": [
                    {"key": key, "label": label, "unit": unit}
                    for key, label, unit in PANELS
                ]})
            elif path == "/api/runs":
                self._json(200, {"runs": catalog.list(active=controller.status()
                    if controller.output.resolve() == output.resolve() else None)})
            elif path == "/api/report":
                run_id = parse_qs(parsed.query).get("run_id", [""])[0]
                try:
                    candidate = run_file_path(output, run_id, "capture.jsonl")
                    if not candidate.is_file():
                        raise FileNotFoundError
                    query = parse_qs(parsed.query)
                    if 'offset' in query or 'limit' in query:
                        try:
                            offset = int(query.get('offset', ['0'])[0])
                            limit = int(query.get('limit', ['500'])[0])
                            if offset < 0 or not 1 <= limit <= 1000:
                                raise ValueError
                        except ValueError:
                            self._json(400, {'error': 'offset 必须非负，limit 必须为 1–1000'})
                            return
                        self._json(200, pages.load(candidate, offset=offset, limit=limit))
                    else:
                        self._json(200, load_view_model(candidate))
                except (ValueError, FileNotFoundError, OSError, ReportError) as exc:
                    self._json(404, {"error": f"采集数据不可读取：{exc}"})
            elif path == '/api/csv':
                run_id = parse_qs(parsed.query).get('run_id', [''])[0]
                try:
                    capture = run_file_path(output, run_id, 'capture.jsonl')
                    with tempfile.TemporaryDirectory(prefix='harmony-csv-') as temp:
                        csv_path = export_csv(capture, Path(temp) / 'capture.csv')
                        self._send_file(csv_path, 'text/csv; charset=utf-8', run_id + '.csv')
                except (OSError, ValueError) as exc:
                    self._json(404, {'error': f'CSV 不可导出：{exc}'})
            elif path.startswith("/reports/"):
                run_id = unquote(path.removeprefix("/reports/"))
                try:
                    candidate = report_path(output, run_id)
                    if not candidate.is_file():
                        raise FileNotFoundError
                    self._send_file(candidate, 'text/html; charset=utf-8')
                except (ValueError, FileNotFoundError, OSError):
                    self._json(404, {"error": "报告不存在"})
            else:
                self._json(404, {"error": "路径不存在"})

        def do_POST(self) -> None:
            try:
                length = max(0, int(self.headers.get("Content-Length", "0")))
            except ValueError:
                length = 0
            oversized = length > 4096
            remaining = length
            body = bytearray()
            while remaining:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                if not oversized:
                    body.extend(chunk)
                remaining -= len(chunk)
            if history_only:
                self._json(403, {"error": "历史看板不允许启动或停止采集"})
                return
            if not self._trusted_host():
                self._json(403, {"error": "仅允许本机访问"})
                return
            origin = self.headers.get("Origin")
            allowed = {f"http://127.0.0.1:{self.server.server_port}",
                       f"http://localhost:{self.server.server_port}"}
            if origin is not None and origin not in allowed:
                self._json(403, {"error": "跨站请求被拒绝"})
                return
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                self._json(415, {"error": "需要 application/json"})
                return
            try:
                if oversized:
                    raise ValueError("请求体过大")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError("请求体必须是 JSON 对象")
            except (ValueError, json.JSONDecodeError):
                self._json(400, {"error": "无效的请求体"})
                return
            path = urlsplit(self.path).path
            if path == "/api/start":
                try:
                    package = data.get("package")
                    if not isinstance(package, str):
                        raise ValueError("package 必须是字符串")
                    connect_key = data.get("connect_key")
                    if connect_key is not None and not isinstance(connect_key, str):
                        raise ValueError("connect_key 必须是字符串")
                    duration = data.get("duration", 30)
                    chunk_rounds = data.get("chunk_rounds", 10)
                    if type(duration) not in (int, float):
                        raise ValueError("duration 必须是数字")
                    if type(chunk_rounds) is not int:
                        raise ValueError("chunk_rounds 必须是整数")
                    self._json(202, controller.start(
                        package, duration_s=duration,
                        chunk_rounds=chunk_rounds,
                        connect_key=connect_key,
                    ))
                except (ValueError, TypeError, SamplingError) as exc:
                    self._json(400, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
            elif path == "/api/stop":
                self._json(200, controller.stop())
            else:
                self._json(404, {"error": "路径不存在"})

        def log_message(self, format: str, *args) -> None:
            return

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
