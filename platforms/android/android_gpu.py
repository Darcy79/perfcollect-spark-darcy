"""Device-scope GPU observations over an owned, read-only Android shell."""
import queue
import re
import subprocess
import threading
import time


_KGSL = "/sys/class/kgsl/kgsl-3d0"
_PIXEL_GPU = "/sys/class/misc/mali0/device"
_LOAD_KEYS = ("kgsl_pct", "kgsl_busy", "pixel_pct")
_GPU_LOOP = f"""
read_gpu() {{
    value=
    if IFS= read -r value 2>/dev/null < "$2" && [ "${{#value}}" -le 96 ]; then
        printf '%s=%s\\n' "$1" "$value"
    fi
}}
pixel=
if [ "$(getprop ro.product.vendor.brand)" = google ]; then
    pixel=1
fi
while IFS=' ' read -r -t 70 seq load; do
    case "$load" in
        kgsl_pct) read_gpu kgsl_pct {_KGSL}/gpu_busy_percentage ;;
        kgsl_busy) read_gpu kgsl_busy {_KGSL}/gpubusy ;;
        pixel_pct) if [ "$pixel" = 1 ]; then read_gpu pixel_pct {_PIXEL_GPU}/utilization; fi ;;
    esac
    printf 'end:%s\\n' "$seq"
done
""".strip()


class GpuShell:
    """One worker owns the request channel and at most one outstanding reply."""

    def __init__(self, adb, *, timeout=.7, grace=.7):
        self.reply_budget = timeout + grace
        self.sequence = 0
        self.lines = queue.Queue(maxsize=16)
        self.broken = threading.Event()
        self.process = subprocess.Popen(
            [*adb._base, "shell", "-T", _GPU_LOOP],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.reader = threading.Thread(target=self._read, name="android-gpu-shell", daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while line := self.process.stdout.readline(129):
                if len(line) > 128 or not line.endswith(b"\n"):
                    break
                self.lines.put_nowait(line.rstrip(b"\r\n"))
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            self.broken.set()

    def query(self, load_key, *, is_stopping=lambda: False):
        if is_stopping():
            raise InterruptedError("GPU capture stopped")
        if self.broken.is_set():
            raise OSError("GPU shell disconnected")
        self.sequence += 1
        self.process.stdin.write(f"{self.sequence} {load_key}\n".encode("ascii"))
        self.process.stdin.flush()
        terminal = f"end:{self.sequence}".encode("ascii")
        # The grace period extends this request's deadline without sending another request.
        deadline = time.monotonic() + self.reply_budget
        fields = {}
        while (remaining := deadline - time.monotonic()) > 0:
            if is_stopping():
                raise InterruptedError("GPU capture stopped")
            try:
                line = self.lines.get(timeout=min(remaining, .05))
            except queue.Empty:
                if self.broken.is_set():
                    raise OSError("GPU shell disconnected")
                continue
            if is_stopping():
                raise InterruptedError("GPU capture stopped")
            if self.broken.is_set():
                raise OSError("GPU shell disconnected or response exceeded limits")
            if time.monotonic() >= deadline:
                break
            if line == terminal:
                return fields
            key, sep, value = line.decode("ascii").partition("=")
            if not sep or key != load_key or key in fields:
                raise ValueError("invalid GPU shell response")
            fields[key] = value.strip()
        raise TimeoutError("GPU shell response timeout")

    def close(self):
        try:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=.1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=.1)
        finally:
            self.reader.join(timeout=.1)
            if not self.reader.is_alive():
                self.process.stdout.close()


def _percentage(text):
    match = re.fullmatch(r"([0-9]{1,3})[ \t]*%?", text)
    return int(match[1]) if match and int(match[1]) <= 100 else None


def _busy_ratio(text):
    match = re.fullmatch(r"([0-9]{1,20})[ \t]+([0-9]{1,20})", text)
    if match:
        busy, total = map(int, match.groups())
        if 0 < total and busy <= total:
            return round(100 * busy / total, 2)
    return None


class _NodeChoice:
    """Probe one candidate per round and retain the first verified node."""

    def __init__(self, keys):
        self.keys = keys
        self.index = 0
        self.confirmed = False
        self.misses = 0
        self.retry_at = float("-inf")

    def key(self, now):
        return self.keys[self.index] if now >= self.retry_at else None

    def observe(self, now, value):
        if value is not None:
            self.confirmed = True
            self.misses = 0
            return
        self.misses += 1
        if self.confirmed and self.misses < 3:
            return
        self.confirmed = False
        self.misses = 0
        self.index = (self.index + 1) % len(self.keys)
        if self.index == 0:
            self.retry_at = now + 5.0


class GpuCollector:
    def __init__(self, adb, *, transport_factory=GpuShell, clock=time.monotonic):
        self.adb = adb
        self._factory = transport_factory
        self._clock = clock
        self._channel = None
        self._retry_at = float("-inf")
        self._load = _NodeChoice(_LOAD_KEYS)
        self._is_stopping = lambda: False

    def set_stop_check(self, is_stopping):
        self._is_stopping = is_stopping

    def sample(self, ts):
        now = self._clock()
        result = {"load_pct": None, "scope": "device"}
        if self._is_stopping():
            return {**result, "error": "gpu_stopped"}
        if now < self._retry_at:
            return {**result, "error": "gpu_reconnecting"}
        load_key = self._load.key(now)
        if load_key is None:
            return {**result, "error": "gpu_unavailable"}
        try:
            if self._channel is None:
                self._channel = self._factory(self.adb)
            fields = self._channel.query(load_key, is_stopping=self._is_stopping)
        except InterruptedError:
            self.close()
            return {**result, "error": "gpu_stopped"}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.close()
            self._retry_at = self._clock() + 3.0
            reason = "gpu_timeout" if isinstance(error, TimeoutError) else "gpu_read_fail"
            return {**result, "error": reason}

        parse = _busy_ratio if load_key == "kgsl_busy" else _percentage
        result["load_pct"] = load = parse(fields.get(load_key, ""))
        self._load.observe(now, load)
        if load is None:
            result["error"] = "gpu_unavailable"
        else:
            result["load_source"] = load_key
        return result

    def close(self):
        channel, self._channel = self._channel, None
        if channel is not None:
            try:
                channel.close()
            except (OSError, ValueError, subprocess.SubprocessError):
                # GPU cleanup failures must not stop the other workers.
                pass
