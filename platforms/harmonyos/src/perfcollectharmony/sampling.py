"""Run one bounded SmartPerf capture through the HDC device boundary."""

from __future__ import annotations

import re

from dataclasses import asdict
from .hdc import HdcClient, HdcError
from .failures import classify_failure


PACKAGE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")


class SamplingError(RuntimeError):
    """A capture did not finish with usable stdout."""


def build_command(package: str, rounds: int) -> str:
    if not PACKAGE_RE.fullmatch(package):
        raise SamplingError("包名格式无效；请提供点分隔的应用包名。")
    if not 1 <= rounds <= 10000:
        raise SamplingError("采集轮数必须在 1 到 10000 之间。")
    return f"SP_daemon -N {rounds} -PKG {package} -f -c -r -t -net"


def capture_stdout(client: HdcClient, connect_key: str, package: str, rounds: int) -> tuple[str, str]:
    """Return the exact command and its complete stdout; parsing happens elsewhere.

    SP_daemon itself overwrites /data/local/tmp/data.csv on the device. We do not
    read, delete or modify that file directly.
    """
    command = build_command(package, rounds)
    result = client.shell(connect_key, command, timeout_s=max(60, rounds * 2 + 30))
    if result.timed_out:
        raise SamplingError("SP_daemon 采集超时；本次不写入不完整的采样文件。")
    if not result.ok:
        detail = result.combined_output[:200] or f"退出码 {result.returncode}"
        raise SamplingError(f"SP_daemon 采集失败：{detail}")
    if "command exec finished!" not in result.stdout:
        raise SamplingError("SP_daemon 未报告采集完成；本次不写入不完整的采样文件。")
    return command, result.stdout


def read_device_info(client: HdcClient, connect_key: str, stop_event=None) -> dict:
    """Optional display metadata; keep the legacy model/OS string fields."""
    info = {'model': 'unknown', 'os': 'unknown', 'metadata_evidence': {}}
    for name, command in (
        ("model", "param get const.product.model"),
        ("os", "param get const.ohos.fullname"),
    ):
        if stop_event is not None and stop_event.is_set():
            info[name + '_reason'] = 'preparation_cancelled'
            continue
        try:
            result = client.shell(connect_key, command, timeout_s=10.0)
        except (OSError, HdcError) as exc:
            info[name + '_reason'] = classify_failure(exception=exc)['code']
            info['metadata_evidence'][name] = {
                'result': None, 'failure': classify_failure(exception=exc),
                'evidence_unavailable_reason': 'command_did_not_return_a_result'}
            continue
        info['metadata_evidence'][name] = {'result': asdict(result)}
        info[name] = result.stdout.strip() if result.ok and result.stdout.strip() else "unknown"
        info[name + '_reason'] = (None if info[name] != 'unknown' else
            'empty_response' if result.ok else classify_failure(result=result)['code'])
    return info
