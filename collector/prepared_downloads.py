"""Short-lived, single-use local ZIP downloads shared by both web services."""
import tempfile
import threading
import uuid


class DownloadBusy(Exception):
    pass


class PreparedDownloads:
    def __init__(self, limit=4, ttl=120):
        self.limit = limit
        self.ttl = ttl
        self._lock = threading.Lock()
        self._building = set()
        self._ready = {}
        self._closed = False

    def prepare(self, primary, build):
        with self._lock:
            if primary in self._building:
                raise DownloadBusy("这份报告正在准备下载")
            if self._closed or len(self._building) + len(self._ready) >= self.limit:
                raise DownloadBusy("已有报告正在准备或等待下载，请稍后重试")
            self._building.add(primary)
        stream = None
        published = False
        try:
            stream = tempfile.TemporaryFile(mode="w+b")
            build(primary, stream)
            token = uuid.uuid4().hex
            timer = threading.Timer(self.ttl, self._expire, args=(token,))
            timer.daemon = True
            with self._lock:
                if self._closed:
                    raise DownloadBusy("历史服务已关闭")
                timer.start()
                self._ready[token] = (stream, primary.parent.name + ".zip", timer)
                self._building.remove(primary)
                published = True  # The ready entry now owns the open file.
            return token
        finally:
            if not published:
                if stream is not None:
                    stream.close()
                with self._lock:
                    self._building.discard(primary)

    def take(self, token):
        with self._lock:
            entry = self._ready.pop(token, None)
        if entry is None:
            return None
        stream, filename, timer = entry
        timer.cancel()
        return stream, filename

    def _expire(self, token):
        entry = self.take(token)
        if entry:
            entry[0].close()

    def close(self):
        with self._lock:
            self._closed = True
            ready, self._ready = self._ready, {}
        for stream, _, timer in ready.values():
            timer.cancel()
            stream.close()
