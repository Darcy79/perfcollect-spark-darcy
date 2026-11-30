"""Install managed release files in place. User reports and local settings stay in place."""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

RECEIPT = 'perfcollect-release.json'
LIMIT = 512 * 1024 * 1024


def read_json(path):
    return json.loads(path.read_bytes())


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def open_asset(source, name):
    if source.startswith('https://'):
        response = urllib.request.urlopen(source.rstrip('/') + '/' + name, timeout=12)
        if not response.geturl().startswith('https://'):
            response.close()
            raise ValueError('更新地址需要 HTTPS')
        return response
    base = Path(source)
    if not base.is_absolute():
        raise ValueError('更新源需要使用共享目录的完整路径或 HTTPS 地址')
    return (base / name).open('rb')


def check(root):
    if (root / '.git').exists() or not (root / RECEIPT).is_file():
        return None
    current = read_json(root / RECEIPT)
    source = os.environ.get('PERFCOLLECT_UPDATE_SOURCE') or current.get('source')
    if not source:
        return None
    with open_asset(source, 'latest.json') as response:
        latest = json.loads(response.read(16385))
    if type(latest['build']) is not int or latest['build'] <= current['build']:
        return None
    if not re.fullmatch(r'perfcollect-[A-Za-z0-9._-]+\.zip', latest['package']) or not re.fullmatch(r'[0-9a-f]{64}', latest['sha256']):
        raise ValueError('更新清单无效')
    return source, latest


def safe_file(base, name):
    lower = name.casefold()
    if (lower.startswith(('collector/output/', '.git/')) or
            lower in ('collector/.app_labels.json', 'collector/config.local.json')):
        raise ValueError('更新清单包含本机数据')
    path = PureWindowsPath(name)
    if (not path.parts or path.drive or path.root or '\\' in name or
            any(p in ('', '.', '..') or p.endswith(('.', ' ')) or ':' in p or PureWindowsPath(p).is_reserved()
                for p in name.split('/'))):
        raise ValueError('更新包路径无效')
    dest = base.joinpath(*path.parts)
    if dest.resolve() != dest or not dest.resolve().is_relative_to(base):
        raise ValueError('安装目录中存在重定向路径')
    return dest


def stage(root, job, offer):
    source, latest = offer
    archive = job / 'release.zip'
    with open_asset(source, latest['package']) as stream, archive.open('xb') as out:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            if out.tell() + len(chunk) > LIMIT:
                raise ValueError('更新包超过大小上限')
            out.write(chunk)
    if digest(archive) != latest['sha256']:
        raise ValueError('更新包校验失败')
    incoming = job / 'incoming'
    incoming.mkdir()
    with zipfile.ZipFile(archive) as z:
        total = 0
        prefix = None
        for entry in z.infolist():
            top, sep, name = entry.filename.partition('/')
            if prefix is None:
                prefix = top
            if not sep or prefix != top or entry.is_dir():
                raise ValueError('更新包结构无效')
            total += entry.file_size
            if total > 2 * LIMIT:
                raise ValueError('更新包解压大小超限')
            dest = safe_file(incoming, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(entry) as inp, dest.open('xb') as out:
                shutil.copyfileobj(inp, out)
    new = read_json(incoming / RECEIPT)
    if RECEIPT in new['files'] or new['build'] != latest['build'] or not {'PerfCollect.exe', 'collector/desktop.py'} <= new['files'].keys():
        raise ValueError('更新包版本或内容不匹配')
    for name, checksum in new['files'].items():
        if digest(safe_file(incoming, name)) != checksum:
            raise ValueError('更新文件校验失败')
    # Keep the distribution channel chosen for this installation.
    new['source'] = source
    (incoming / RECEIPT).write_text(json.dumps(new, ensure_ascii=False), encoding='utf8')


def replace_retry(src, dest):
    for attempt in range(51):
        try:
            src.replace(dest)
            return
        except PermissionError:
            if attempt == 50:
                raise
            time.sleep(.1)


def install(root, job):
    incoming = job / 'incoming'
    old = read_json(root / RECEIPT)
    new = read_json(incoming / RECEIPT)
    if new['build'] <= old['build']:
        raise ValueError('当前版本已更新')
    changes = []
    for name in sorted(old['files'].keys() | new['files'].keys()):
        target = safe_file(root, name)
        existing = digest(target) if target.is_file() else None
        if existing == new['files'].get(name):
            continue
        if existing is not None and existing != old['files'].get(name):
            if name in ('collector/config.json','collector/config.app.json'):
                continue
            raise ValueError('本地文件有改动：' + name)
        changes.append(name)
    saved, written = [], []
    try:
        for name in [*changes, RECEIPT]:
            target = safe_file(root, name)
            if target.exists():
                backup = safe_file(job / 'backup', name)
                backup.parent.mkdir(parents=True, exist_ok=True)
                replace_retry(target, backup)
                saved.append((backup, target))
            if (incoming / name).is_file() and (name in new['files'] or name == RECEIPT):
                target.parent.mkdir(parents=True, exist_ok=True)
                replace_retry(incoming / name, target)
                written.append(target)
    except Exception:
        for target in reversed(written):
            target.unlink()
        for backup, target in reversed(saved):
            replace_retry(backup, target)
        raise


def finish(root, job, state):
    from desktop_runtime import InstanceLock
    lock = None
    installed = False
    try:
        for _ in range(300):
            try:
                lock = InstanceLock(state / 'window.lock')
                break
            except RuntimeError:
                time.sleep(.2)
        if lock is None:
            raise RuntimeError('工作台尚未退出')
        install(root, job)
        installed = True
    except Exception as exc:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(exc), 'PerfCollect 更新失败', 0x10)
    finally:
        if lock:
            lock.close()
    subprocess.Popen([str(root / 'PerfCollect.exe')], cwd=root)
    # Keep backup evidence if rollback did not complete.
    if installed or not any(p.is_file() for p in (job / 'backup').rglob('*')):
        shutil.rmtree(job, ignore_errors=True)


if __name__ == '__main__':
    finish(*(Path(arg) for arg in sys.argv[1:]))
