"""Local desktop process ownership; no device access or GUI imports."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]


def runtime_dir(root=ROOT):
    base = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'PerfCollect' / 'desktop'
    key = hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()[:16]
    result = base / key
    result.mkdir(parents=True, exist_ok=True)
    return result


def publish_ready(path, port, **extra):
    path = Path(path)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(dict(port=port, pid=os.getpid(), **extra)), encoding='utf-8')
    temporary.replace(path)


def watch_parent(shutdown, stream=None):
    stream = sys.stdin if stream is None else stream
    def watch():
        # EOF also covers a crashed desktop host. Never kill a process by name.
        if stream is not None:
            stream.read()
        shutdown()
    threading.Thread(target=watch, name='desktop-owner', daemon=True).start()


def request(port, path, *, data=None, token=None, timeout=5):
    import urllib.request

    headers = {'Authorization': 'Bearer ' + token} if token else {}
    req = urllib.request.Request(f'http://127.0.0.1:{int(port)}{path}', data=data, headers=headers)
    # Local traffic must not follow the machine's HTTP proxy configuration.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as reply:
        return json.load(reply)


class InstanceLock:
    def __init__(self, path):
        self.file = open(path, 'a+b')
        try:
            if os.fstat(self.file.fileno()).st_size == 0:
                self.file.write(b'0')
                self.file.flush()
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError('instance already running')

    def close(self):
        self.file.close()


def _capture_interpreter(root, env):
    # iOS discovery checks the SDK inside the capture service as well as its worker.
    source = Path(env.get('PERFCOLLECT_IOS_SOURCE') or root / 'platforms/ios')
    python = env.get('PERFCOLLECT_IOS_PYTHON')
    if not python:
        runtime = Path(env.get('LOCALAPPDATA') or Path.home()) / 'PerfCollect/runtimes/ios-py312'
        marker = runtime / 'ready.sha256'
        if not env.get('PERFCOLLECT_IOS_SOURCE') and marker.is_file():
            lock = source / 'deployment/requirements-windows-ios-py312.lock'
            lf = lock.read_bytes().replace(b'\r\n', b'\n')
            digests = {hashlib.sha256(data).hexdigest() for data in (lf, lf.replace(b'\n', b'\r\n'))}
            if marker.read_text().strip().lower() not in digests:
                raise RuntimeError('iOS 环境与依赖版本不一致，请重新准备 iOS 环境。')
            python = str(runtime / 'Scripts/python.exe')
        elif (source / '.venv-ios/Scripts/python.exe').is_file():
            python = str(source / '.venv-ios/Scripts/python.exe')
        elif env.get('PERFCOLLECT_IOS_SOURCE'):
            raise RuntimeError('指定的 iOS 源码没有已准备的 Python 环境。')
    if python:
        if not Path(python).is_file():
            raise RuntimeError('指定的 iOS Python 不存在。')
        env.update(PERFCOLLECT_IOS_PYTHON=python, PERFCOLLECT_IOS_SOURCE=str(source))
    return python or sys.executable


def capture_environment(root=ROOT, environ=None):
    env = dict(os.environ if environ is None else environ)
    env.pop('PERFCOLLECT_DESKTOP_IOS_ERROR', None)
    try:
        python = _capture_interpreter(root, env)
    except (RuntimeError, OSError, UnicodeError) as exc:
        # Other platforms can run in the desktop's prepared environment. Deliver
        # the original diagnostic when discovery constructs the optional iOS backend.
        env['PERFCOLLECT_DESKTOP_IOS_ERROR'] = str(exc)
        python = sys.executable
    env.update(PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    env.pop('__PYVENV_LAUNCHER__', None)
    return python, env


class ServiceProcess:
    def __init__(self, command, ready_file, log_file, *, env=None, owned=True):
        self.ready_file = Path(ready_file)
        self.ready_file.unlink(missing_ok=True)
        self.log = open(log_file, 'ab')
        try:
            self.process = subprocess.Popen(command, cwd=ROOT / 'collector', env=env,
                stdin=subprocess.PIPE if owned else subprocess.DEVNULL,
                stdout=self.log, stderr=self.log,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), close_fds=True)
        except BaseException:
            self.log.close()
            raise
        self.port = None

    def wait_ready(self, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError('本地服务启动失败，请查看启动日志。')
            if self.ready_file.is_file():
                info = json.loads(self.ready_file.read_text(encoding='utf-8'))
                self.port = info['port']
                return info
            time.sleep(.1)
        raise TimeoutError('本地服务启动超时，请查看启动日志。')

    def stop(self):
        # Closing our pipe is the authoritative shutdown signal. This survives
        # initialization and doesn't depend on an HTTP callback being ready.
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()

    def close_log(self):
        self.log.close()
