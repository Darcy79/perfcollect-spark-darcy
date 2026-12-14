"""Independent browser history service, without preparation or device workers."""
import argparse
import json
import threading
import time
from urllib.parse import parse_qs, urlparse

from desktop_runtime import publish_ready
from perfcollect.workbench.web import WebServer, same_origin_ok


class HistoryLeases:
    def __init__(self, *, grace=30, ttl=180, clock=time.monotonic):
        self.clock, self.grace, self.ttl = clock, grace, ttl
        self.clients = {}
        self.last_active = clock()
        self.lock = threading.Lock()

    def update(self, client, closing=False):
        if not client or len(client) > 128:
            raise ValueError('Invalid history client')
        with self.lock:
            if closing:
                self.clients.pop(client, None)
            else:
                self.clients[client] = self.clock()
            self.last_active = self.clock()

    def expired(self):
        with self.lock:
            now = self.clock()
            self.clients = {k: v for k, v in self.clients.items() if now - v < self.ttl}
            return not self.clients and now - self.last_active >= self.grace


class HistoryServer(WebServer):
    def __init__(self, output_dir, *, leases=None):
        super().__init__(port=0, output_dir=output_dir)
        self.leases = leases or HistoryLeases()

    def _make_handler(self):
        base = super()._make_handler()
        leases = self.leases
        class Handler(base):
            def do_GET(self):
                path = urlparse(self.path).path
                if path == '/api/history-session':
                    self._send(200, '{"managed":true}')
                elif path == '/':
                    self.send_response(302)
                    self.send_header('Location', '/report.html')
                    self.end_headers()
                elif path.startswith('/assets/') or path in (
                    '/report.html', '/favicon.ico', '/api/runs', '/api/report', '/api/report-evidence',
                    '/api/sample-detail', '/api/events', '/api/annotations', '/api/raw', '/api/zip',
                    '/api/platform-html', '/api/platform-csv'):
                    super().do_GET()
                else:
                    self._send(404, '{"error":"history only"}')

            def do_POST(self):
                if not same_origin_ok(self.headers.get('Host'), self.headers.get('Origin')):
                    self._send(403, '{"error":"origin rejected"}')
                    return
                parsed = urlparse(self.path)
                if parsed.path == '/api/history-lease':
                    qs = parse_qs(parsed.query)
                    try:
                        leases.update(qs.get('client', [''])[0], qs.get('close') == ['1'])
                        self._send(200, '{"ok":true}')
                    except ValueError:
                        self._send(400, '{"ok":false}')
                elif parsed.path in ('/api/rename', '/api/delete-report', '/api/report-favorite', '/api/prepare-zip',
                                     '/api/annotations', '/api/open-folder'):
                    super().do_POST()
                else:
                    self._send(404, '{"error":"history only"}')
        return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    parser.add_argument('--ready-file', required=True)
    args = parser.parse_args()
    server = HistoryServer(args.output)
    try:
        publish_ready(args.ready_file, server.start())
        while not server.leases.expired():
            time.sleep(1)
    finally:
        server.stop()


if __name__ == '__main__':
    main()
