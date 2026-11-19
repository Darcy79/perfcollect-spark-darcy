"""公共采集目录布局。平台标识只用于分区，不表示后端已可用。"""

import os
import re
from dataclasses import dataclass


PLATFORMS = frozenset(("android", "ios", "harmonyos"))


DETAILS_DIRECTORY = "_details"
DETAIL_SUFFIXES = (".annotations.json", ".events.jsonl", ".samples.jsonl", ".crash.log", ".evidence.json")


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
