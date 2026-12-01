"""公共采集目录布局。平台标识只用于分区，不表示后端已可用。"""

import gzip
import hashlib
import os
import re
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path


PLATFORMS = frozenset(("android", "ios", "harmonyos"))


DETAILS_DIRECTORY = "_details"
DETAIL_SUFFIXES = (".annotations.json", ".events.jsonl", ".samples.jsonl", ".samples.jsonl.gz", ".crash.log", ".evidence.json")


def report_detail_path(report, suffix, *, create_directory=False):
    """Prefer the compact layout, but keep existing legacy sidecars in place."""
    if suffix not in DETAIL_SUFFIXES:
        raise ValueError("未知的报告附属文件")
    folder = os.path.realpath(os.path.dirname(os.path.abspath(report)))
    filename = os.path.splitext(os.path.basename(report))[0] + suffix
    legacy = os.path.join(folder, filename)
    directory = os.path.join(folder, DETAILS_DIRECTORY)
    nested = os.path.join(directory, filename)
    path = legacy if os.path.lexists(legacy) and not os.path.lexists(nested) else nested
    if os.path.realpath(path) != path or os.path.islink(path):
        raise ValueError("报告附属文件路径无效")
    if create_directory and path == nested:
        os.makedirs(directory, exist_ok=True)
    return path


def existing_sample_detail(report):
    plain = report_detail_path(report, ".samples.jsonl")
    if os.path.exists(plain):
        return plain
    packed = report_detail_path(report, ".samples.jsonl.gz")
    return packed if os.path.exists(packed) else plain


def open_detail_text(path):
    opener = gzip.open if str(path).endswith(".gz") else open
    return opener(path, "rt", encoding="utf-8")


def compress_closed_file(path, *, expected_bytes=None, expected_sha256=None):
    """Compress an exclusively owned, closed file. Publication precedes retirement."""
    path = Path(path)
    packed = path.with_name(path.name + ".gz")
    temporary = None
    try:
        if path.is_symlink() or not path.is_file() or packed.exists():
            return False
        before = path.stat()
        if expected_bytes is not None and before.st_size != expected_bytes:
            return False
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as output:
            temporary = Path(output.name)
            digest = hashlib.sha256()
            with path.open("rb") as source, gzip.GzipFile(filename="", mode="wb", fileobj=output,
                                                          compresslevel=1, mtime=0) as writer:
                for block in iter(lambda: source.read(1024*1024), b""):
                    writer.write(block)
                    digest.update(block)
            output.flush()
            os.fsync(output.fileno())
        if temporary.stat().st_size >= before.st_size:
            return False
        if expected_sha256 is not None and digest.hexdigest() != expected_sha256:
            return False
        with gzip.open(temporary, "rb") as check:
            restored = hashlib.sha256()
            for block in iter(lambda: check.read(1024*1024), b""):
                restored.update(block)
            if restored.digest() != digest.digest():
                return False
        after = path.stat()
        if not os.path.samestat(before, after) or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            return False
        if os.name == "nt":
            # Windows rename publishes the new file without replacing an existing one.
            os.rename(temporary, packed)
            temporary = None
        else:
            os.link(temporary, packed)
        path.unlink()
        return True
    except (OSError, EOFError, zlib.error):
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def report_partition(name):
    """识别输出目录分区，非指标平台推断；旧路径返回 None。"""
    parts = name.replace("\\", "/").split("/")
    return parts[0] if len(parts) >= 3 and parts[0] in PLATFORMS else None


@dataclass(frozen=True)
class CapturePaths:
    platform: str
    run_dir: str
    jsonl: str
    report_name: str


def capture_paths(output_dir, platform, run_id):
    """只计算路径，不创建目录；旧数据由历史服务原位递归读取。"""
    if platform not in PLATFORMS:
        raise ValueError("未知平台标识")
    if not re.fullmatch(r"\d{8}_\d{6}", run_id or ""):
        raise ValueError("run_id 无效")
    root = os.path.realpath(output_dir)
    run_dir = os.path.join(root, platform, run_id)
    # 不允许平台目录符号链接把新数据导向配置的输出根之外。
    if os.path.commonpath((root, os.path.realpath(run_dir))) != root:
        raise ValueError("采集目录超出输出根目录")
    filename = f"perfcollect_{run_id}.jsonl"
    return CapturePaths(platform, run_dir, os.path.join(run_dir, filename),
                        f"{platform}/{run_id}/{filename}")
