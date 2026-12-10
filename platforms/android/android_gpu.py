"""Device-scope GPU observations over an owned, read-only Android shell."""
import queue
import re
import subprocess
import threading
import time


_KGSL = "/sys/class/kgsl/kgsl-3d0"
_PIXEL_GPU = "/sys/class/misc/mali0/device"
_LOAD_KEYS = ("kgsl_pct", "kgsl_busy", "pixel_pct")
_FREQ_KEYS = ("kgsl_hz", "kgsl_devfreq_hz", "pixel_khz")
# Pixel platform attributes use kHz; KGSL and its devfreq child use Hz.
_GPU_LOOP = f"""
read_gpu() {{
    value=
    if IFS= read -r value 2>/dev/null < "$2" && [ "${{#value}}" -le 96 ]; then
        printf '%s=%s\\n' "$1" "$value"
    fi
}}
pixel=
if [ "$(getprop ro.product.vendor.brand)" = google ] && [ -e {_PIXEL_GPU}/clock_info ]; then
    pixel=1
fi
while IFS=' ' read -r -t 70 seq load freq; do
    case "$load" in
        kgsl_pct) read_gpu kgsl_pct {_KGSL}/gpu_busy_percentage ;;
        kgsl_busy) read_gpu kgsl_busy {_KGSL}/gpubusy ;;
        pixel_pct) if [ "$pixel" = 1 ]; then read_gpu pixel_pct {_PIXEL_GPU}/utilization; fi ;;
    esac
    case "$freq" in
        kgsl_hz) read_gpu kgsl_hz {_KGSL}/gpuclk ;;
        kgsl_devfreq_hz) read_gpu kgsl_devfreq_hz {_KGSL}/devfreq/cur_freq ;;
        pixel_khz) if [ "$pixel" = 1 ]; then read_gpu pixel_khz {_PIXEL_GPU}/cur_freq; fi ;;
    esac
    printf 'end:%s\\n' "$seq"
done
""".strip()


class GpuShell:
    """One worker owns the request channel and at most one outstanding reply."""

    def __init__(self, adb, timeout=.7):
        self.timeout = timeout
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

    def query(self, load_key, freq_key):
        if self.broken.is_set():
            raise OSError("GPU shell disconnected")
        self.sequence += 1
        allowed = {load_key, freq_key} - {None}
        self.process.stdin.write(f"{self.sequence} {load_key or '-'} {freq_key or '-'}\n".encode("ascii"))
        self.process.stdin.flush()
        terminal = f"end:{self.sequence}".encode("ascii")
        deadline = time.monotonic() + self.timeout
        fields = {}
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                line = self.lines.get(timeout=min(remaining, .05))
            except queue.Empty:
                if self.broken.is_set():
                    raise OSError("GPU shell disconnected")
                continue
            if self.broken.is_set():
                raise OSError("GPU shell disconnected or response exceeded limits")
            if line == terminal:
                return fields
            key, sep, value = line.decode("ascii").partition("=")
            if not sep or key not in allowed or key in fields:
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


def _frequency(text, divisor):
    if not re.fullmatch(r"[0-9]{1,12}", text):
        return None
    mhz = int(text) / divisor
    return mhz if mhz == 0 or 1 <= mhz <= 10000 else None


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
        self._freq = _NodeChoice(_FREQ_KEYS)

    def sample(self, ts):
        now = self._clock()
        result = {"load_pct": None, "freq_mhz": None, "scope": "device"}
        if now < self._retry_at:
            return {**result, "error": "gpu_reconnecting"}
        load_key, freq_key = self._load.key(now), self._freq.key(now)
        if not (load_key or freq_key):
            return {**result, "error": "gpu_unavailable"}
        try:
            if self._channel is None:
                self._channel = self._factory(self.adb)
            fields = self._channel.query(load_key, freq_key)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.close()
            self._retry_at = self._clock() + 3.0
            reason = "gpu_timeout" if isinstance(error, TimeoutError) else "gpu_read_fail"
            return {**result, "error": reason}

        if load_key:
            parse = _busy_ratio if load_key == "kgsl_busy" else _percentage
            result["load_pct"] = load = parse(fields.get(load_key, ""))
            self._load.observe(now, load)
            if load is not None:
                result["load_source"] = load_key
        if freq_key:
            result["freq_mhz"] = freq = _frequency(fields.get(freq_key, ""),
                                                  1e3 if freq_key == "pixel_khz" else 1e6)
            self._freq.observe(now, freq)
            if freq is not None:
                result["freq_source"] = freq_key
        if result["load_pct"] is None and result["freq_mhz"] is None:
            result["error"] = "gpu_unavailable"
        return result

    def close(self):
        channel, self._channel = self._channel, None
        if channel is not None:
            try:
                channel.close()
            except (OSError, ValueError, subprocess.SubprocessError):
                # GPU cleanup failures must not stop the other workers.
                pass
