"""Disposable local history projections. Keep display overrides out of evidence digests."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import zlib

MIN_REPORT = 1024 * 1024
MAX_RESPONSE = 48 * 1024 * 1024
MAX_CACHE = 64 * 1024 * 1024


def projection_digest():
    return hashlib.sha256(b'platform-charts-v8-chart-target-identity\0')


def report_key(path):
    with open(path, 'rb') as stream:
        # A cache hit must reflect the current report projection as well as the original capture.
        digest = projection_digest()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
        return digest.digest()


def harmony_chart_key(report_digest, device):
    # An old capture can acquire a session-specific nominal RAM value locally.
    # Version the empty case too, so a pre-split entry cannot outlive a correction.
    ram = [device.get("ram_nominal_gb"), device.get("ram_nominal_source")]
    return hashlib.sha256(b"harmony-ram-v1\0" + report_digest + json.dumps(ram).encode()).digest()


def _connect():
    directory = Path(tempfile.gettempdir()) / 'PerfCollect-history'
    directory.mkdir(exist_ok=True)
    db = sqlite3.connect(directory / 'charts-v1.sqlite', timeout=0.15)
    db.execute('CREATE TABLE IF NOT EXISTS charts (id BLOB PRIMARY KEY, used INTEGER, body BLOB)')
    return db


def lookup(key):
    try:
        db = _connect()
        try:
            row = db.execute('SELECT body FROM charts WHERE id=?', (key,)).fetchone()
            if row is None:
                return None
            decoder = zlib.decompressobj()
            body = decoder.decompress(row[0], MAX_RESPONSE + 1)
            if len(body) > MAX_RESPONSE or not decoder.eof or decoder.unused_data:
                return None
            with db:
                db.execute('UPDATE charts SET used=? WHERE id=?', (time.time_ns(), key))
            return body
        finally:
            db.close()
    except (OSError, sqlite3.Error, zlib.error):
        return None


def publish(key, rows):
    body = json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return publish_body(key, body, rows[-1].get('event') == 'session_end')


def publish_body(key, body, complete):
    if len(body) <= MAX_RESPONSE and complete:
        blob = zlib.compress(body, 1)
        try:
            db = _connect()
            try:
                with db:
                    db.execute('INSERT OR REPLACE INTO charts VALUES (?,?,?)', (key, time.time_ns(), blob))
                    size = 0
                    for entry, length in db.execute('SELECT id,length(body) FROM charts ORDER BY used DESC').fetchall():
                        size += length
                        if size > MAX_CACHE:
                            db.execute('DELETE FROM charts WHERE id=?', (entry,))
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            pass
    return body
