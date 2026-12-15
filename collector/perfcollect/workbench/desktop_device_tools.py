"""Prepare a pinned ADB or HDC distribution in the current user's runtime folder."""
import hashlib
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit
import urllib.request
import zipfile

from desktop_runtime import InstanceLock, ROOT


EXECUTABLES = {'android': 'adb.exe', 'harmonyos': 'hdc.exe'}


@lru_cache(maxsize=2)
def public_tool_offer(platform):
    if platform not in EXECUTABLES:
        return None
    try:
        data = json.loads((ROOT / 'platforms' / platform / 'deployment/windows-tool.json').read_text(encoding='utf-8'))
        if all(isinstance(data.get(k), str) and data[k].startswith('https://') for k in ('url', 'license_url')):
            return {k: data[k] for k in ('url', 'license_url', 'version')}
    except (OSError, ValueError, KeyError):
        pass
    return None


def _no_progress(stage, received=0, total=None):
    pass


def _download(url, target, progress):
    if not url.startswith('https://'):
        raise ValueError('工具下载地址无效。')
    progress('download')
    with urllib.request.urlopen(url, timeout=45) as response, target.open('xb') as output:
        if not response.geturl().startswith('https://'):
            raise ValueError('工具下载地址无效。')
        # HTTPResponse.length is remaining bytes, so read it once before consuming.
        total = getattr(response, 'length', None)
        if type(total) is not int or not 0 < total <= 2 * 1024**3:
            total = None
        progress('download', 0, total)
        for chunk in iter(lambda: response.read(256 * 1024), b''):
            if output.tell() + len(chunk) > 2 * 1024**3:
                raise ValueError('工具包超过下载上限。')
            output.write(chunk)
            received = output.tell()
            if total is not None and received > total:
                total = None
            progress('download', received, total)


def _extract(archive, member, stage, keep=None):
    directory = PurePosixPath(member).parent
    with zipfile.ZipFile(archive) as bundle:
        bundle.getinfo(member)
        files = [row for row in bundle.infolist() if not row.is_dir()
                 and PurePosixPath(row.filename).parent == directory]
        if keep:
            files = [row for row in files if PurePosixPath(row.filename).name in keep]
            if {PurePosixPath(row.filename).name for row in files} != keep:
                raise ValueError('工具包缺少运行文件。')
        if sum(row.file_size for row in files) > 512 * 1024**2:
            raise ValueError('工具目录超过解压上限。')
        for row in files:
            name = PurePosixPath(row.filename).name
            if not re.fullmatch(r'[\w .+()-]+', name) or name.endswith((' ', '.')) or Path(name).is_reserved():
                raise ValueError('工具文件名无效。')
            with bundle.open(row) as source, (stage / name).open('xb') as output:
                shutil.copyfileobj(source, output)


def _check(executable):
    subprocess.run([str(executable), 'version'], cwd=executable.parent, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


@contextmanager
def _verified_archive(manifest, digest, work, local_archive, progress):
    # Explicit imports must fail visibly. An optional staged copy may instead
    # fall back to the normal official download without executing its contents.
    with ExitStack() as files:
        def verified(path):
            progress('verify')
            stream = files.enter_context(Path(path).open('rb'))
            if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                return None
            stream.seek(0)
            return stream

        if local_archive:
            stream = verified(local_archive)
        else:
            name = PurePosixPath(urlsplit(manifest['url']).path).name
            staged = ROOT / 'runtime-offline' / name
            stream = None
            try:
                if name and staged.is_file() and staged.stat().st_size <= 2 * 1024**3:
                    stream = verified(staged)
            except OSError:
                pass
            if stream is None:
                _download(manifest['url'], work / 'download.zip', progress)
                stream = verified(work / 'download.zip')
        if stream is None:
            raise ValueError(f"工具包校验失败，请使用指定版本 {manifest['version']} 的官方 ZIP。")
        yield stream


def prepare_device_tool(platform, local_archive=None, *, progress=_no_progress):
    progress('check')
    exe = EXECUTABLES[platform]
    manifest = json.loads((ROOT / 'platforms' / platform / 'deployment/windows-tool.json').read_text(encoding='utf-8'))
    digest = manifest['sha256'].lower()
    if not re.fullmatch(r'[a-f0-9]{64}', digest) or PurePosixPath(manifest['member']).name.lower() != exe:
        raise ValueError('工具包规格无效。')
    parent = Path(os.environ['LOCALAPPDATA']) / 'PerfCollect/device-tools' / platform
    parent.mkdir(parents=True, exist_ok=True)
    try:
        lock = InstanceLock(parent / 'prepare.lock')
    except RuntimeError as exc:
        raise ValueError('另一个窗口正在准备此工具，请稍后重试。') from exc
    dest = parent / digest
    try:
        if (dest / exe).is_file():
            try:
                _check(dest / exe)
                return
            except (OSError, subprocess.SubprocessError):
                pass
        with tempfile.TemporaryDirectory(dir=parent) as work:
            work = Path(work)
            stage = work / 'tool'
            stage.mkdir()
            with _verified_archive(manifest, digest, work, local_archive, progress) as stream:
                # Huawei documents the standalone HDC pair. The optional legacy
                # extension bundled alongside it can pollute stdout on Windows.
                keep = {'hdc.exe', 'libusb_shared.dll', 'NOTICE.txt'} if platform == 'harmonyos' else None
                progress('install')
                _extract(stream, manifest['member'], stage, keep)
            progress('validate')
            _check(stage / exe)
            old = work / 'previous'
            if dest.exists():
                dest.rename(old)
            try:
                stage.rename(dest)
            except OSError:
                if old.exists():
                    old.rename(dest)
                raise
    finally:
        lock.close()
