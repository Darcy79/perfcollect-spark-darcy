"""Synchronous, whole-batch capture algorithm, independent of storage and UI.

The caller owns the client, evidence persistence and durable acknowledgement.
There are no background workers or persistent device handles here. A supplied
cleanup hook is run exactly once in finally, even when emit raises. This cannot
interrupt a synchronous HDC call or establish remote process cleanup.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import math
import threading
import time
from typing import Callable

from . import __version__
from .hdc import CommandResult, HdcError
from .metrics import map_round
from .failures import classify_failure
from .parser import parse_rounds
from .sampling import SamplingError, build_command, read_device_info
from .target_response import inspect_first_target
from .provenance import (session_provenance, process_identity, CONTRACT_VERSION,
                         TIMING_CONTRACT, METRIC_CONTRACT)


@dataclass(frozen=True)
class CaptureRequest:
    session_id: str
    connect_key: str
    package: str
    duration_s: float = 30
    chunk_rounds: int = 10
    max_batches: int | None = None

    def validate(self):
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError('caller-assigned session_id required')
        if not isinstance(self.connect_key, str) or not self.connect_key:
            raise ValueError('explicit connect_key required')
        if type(self.chunk_rounds) is not int:
            raise ValueError('chunk_rounds must be an integer')
        build_command(self.package, self.chunk_rounds)
        if not math.isfinite(self.duration_s) or self.duration_s < 0:
            raise ValueError('duration_s 必须是有限的非负数；0 表示手动停止')
        if self.max_batches is not None and (type(self.max_batches) is not int or self.max_batches < 1):
            raise ValueError('max_batches must be a positive integer or None')


@dataclass(frozen=True)
class CaptureEvent:
    kind: str
    seq: int
    payload: dict


@dataclass(frozen=True)
class CaptureResult:
    status: str
    reason: str
    sample_count: int
    batch_count: int


def read_chunk(client, key, package, rounds):
    command = build_command(package, rounds)
    return command, client.shell(key, command, timeout_s=max(60, rounds * 2 + 30))


def parse_complete_chunk(result: CommandResult, rounds: int):
    if result.output_limited or not result.output_complete:
        raise SamplingError('HDC 输出超预算或传输原文不完整；当前批次不接纳')
    if result.timed_out:
        raise SamplingError('SP_daemon 批次超时；当前批次不当作完整样本。')
    if not result.ok or 'command exec finished!' not in result.stdout:
        raise SamplingError('SP_daemon 批次失败或未报告完成：' +
                            (result.combined_output[:200] or f'退出码 {result.returncode}'))
    fields = parse_rounds(result.stdout)
    if len(fields) != rounds:
        raise SamplingError(f'SP_daemon 批次轮数不符：请求 {rounds}，收到 {len(fields)}')
    return fields


@dataclass(frozen=True)
class CaptureHooks:
    read_device: Callable = read_device_info
    provenance: Callable = session_provenance
    identity: Callable = process_identity
    read_chunk: Callable = read_chunk
    parse: Callable = parse_complete_chunk
    cleanup: Callable | None = None


def collect_core(client, request: CaptureRequest, emit, stop_event=None,
                 *, clock=time.monotonic, hooks: CaptureHooks | None = None) -> CaptureResult:
    """Emit native diagnostics before parsing and whole valid batches only.

    Emit is synchronous. Raise or return False to reject delivery; durability is
    owned by the caller. Cleanup does not close a caller-owned reusable client.
    Internal requests permit up to 10000 rounds for the legacy one-shot CLI;
    the adapter and run_session keep their advertised 1..10-round limit.
    """
    hooks = hooks or CaptureHooks()
    stop = stop_event if stop_event is not None else threading.Event()
    seq = 0
    count = batches = 0
    def send(kind, **payload):
        nonlocal seq
        event = CaptureEvent(kind, seq, deepcopy(payload))
        if emit(event) is False:
            raise RuntimeError('emit rejected event; capture terminated')
        seq += 1
    def end(status, reason):
        result = CaptureResult(status, reason, count, batches)
        send('session_end', result=result, ended_at=datetime.now().astimezone().isoformat(timespec='seconds'),
             remote_cleanup='unverified', local_cleanup='finally_hook_pending; no persistent core handles')
        return result
    try:
        request.validate()
        if stop.is_set():
            return end('cancelled', '开始前已收到停止请求；未创建采集文件')
        try:
            # Two-argument custom hooks remain compatible. Default metadata
            # queries can observe cancellation between optional commands.
            device = (read_device_info(client, request.connect_key, stop_event=stop)
                      if hooks.read_device is read_device_info else
                      hooks.read_device(client, request.connect_key))
        except (OSError, HdcError) as exc:
            send('diagnostic', stage='preparation_failed', reason=str(exc),
                 failure=classify_failure(exception=exc))
            return end('failed', str(exc))
        if stop.is_set():
            return end('cancelled', '准备设备信息时收到停止请求；未启动采集或创建文件')
        try:
            provenance = hooks.provenance(client, request.connect_key, stop)
        except (OSError, HdcError) as exc:
            send('diagnostic', stage='preparation_failed', reason=str(exc),
                 failure=classify_failure(exception=exc))
            return end('failed', str(exc))
        if stop.is_set():
            return end('cancelled', '准备设备信息时收到停止请求；未启动采集或创建文件')
        source = provenance['sp_daemon']
        started = clock()
        pid = last_ts = origin = None
        baseline = None
        first = True
        while True:
            if not first:
                if stop.is_set():
                    return end('complete', 'user_stop')
                if request.max_batches is not None and batches >= request.max_batches:
                    return end('complete', 'rounds')
                remaining = request.duration_s - (clock() - started) if request.duration_s else None
                if remaining is not None and remaining <= 0:
                    return end('complete', 'duration')
            else:
                remaining = request.duration_s if request.duration_s else None
            rounds = min(request.chunk_rounds, max(1, int(remaining))) if remaining is not None else request.chunk_rounds
            command = build_command(request.package, rounds)
            result = None
            launch_error = None
            try:
                command, result = hooks.read_chunk(client, request.connect_key, request.package, rounds)
            except OSError as exc:
                launch_error = exc
            if first:
                send('diagnostic', stage='first_response', command=command, result=result, provenance=provenance,
                     **({'failure': classify_failure(exception=launch_error)} if launch_error is not None else {}))
            elif launch_error is not None:
                send('diagnostic', stage='batch_rejected', chunk=batches, command=command, result=None,
                     failure=classify_failure(exception=launch_error),
                     reason=f'HDC 批次启动失败：{launch_error}')
                return end('failed', f'HDC 批次启动失败：{launch_error}')
            identity = baseline
            if not first and result.ok and 'command exec finished!' in result.stdout:
                identity = hooks.identity(client, request.connect_key, pid)
            if not first:
                send('diagnostic', stage='batch_response', chunk=batches, command=command, result=result,
                     rounds=rounds, identity=identity)
            target_resolution = None
            try:
                if launch_error is not None:
                    raise SamplingError(f'HDC 首批启动失败：{launch_error}')
                fields = hooks.parse(result, rounds)
                if first:
                    target_resolution = inspect_first_target(fields, request.package)
                    if target_resolution['status'] == 'unresolved':
                        raise SamplingError('采集响应目标身份缺失或无效：未解析到进程 PID；不能证明目标进程消失；整批拒绝')
                    if target_resolution['status'] == 'mismatch':
                        raise SamplingError('采集响应目标不匹配：请求 ' + request.package + '，返回 ' +
                            str(target_resolution['reported_name']) + ' / PID ' + str(target_resolution['reported_pid']) +
                            '；不能证明目标进程消失；整批拒绝')
                    pid = target_resolution['reported_pid']
                elif baseline['token'] is not None and identity['token'] != baseline['token']:
                    raise SamplingError('目标进程实例变化或实例标识读取失败；当前批次不接纳')
                samples = [map_round(row, round_index=count+i, package=request.package,
                                     source_version=source['value'], source_version_reason=source['reason'])
                           for i, row in enumerate(fields)]
                previous = last_ts
                for sample in samples:
                    ts = sample['ts']
                    if ts is None or (previous is not None and ts <= previous):
                        raise SamplingError('采样时间戳缺失或未递增')
                    if sample['proc']['pid'] != pid or sample['proc']['name'] != request.package:
                        raise SamplingError('目标进程 PID 或包名发生变化；停止采集以免混入其他进程')
                    previous = ts
                if first:
                    identity = hooks.identity(client, request.connect_key, pid)
                    baseline = identity
                elif baseline['token'] is None and identity['token'] is not None:
                    baseline = identity
            except SamplingError as exc:
                send('diagnostic', stage='attempt_outcome' if first else 'batch_rejected',
                     status='failed', reason=str(exc), chunk=batches, command=command, result=result,
                     **({'target_resolution': target_resolution} if target_resolution is not None else {}))
                return end('failed', str(exc))
            if first:
                origin = samples[0]['ts']
                send('diagnostic', stage='attempt_outcome', status='accepted',
                     reason='first batch validated; this is not capture completion')
                meta = {'event':'meta', 'schema_version':1, 'platform':'harmonyos', 'capture_mode':'session', 'tool_version':__version__,
                    'captured_at':datetime.now().astimezone().isoformat(timespec='seconds'),
                    'connect_key':request.connect_key,'package':request.package,'pid':pid,'rounds':None,
                    'duration_s':request.duration_s,'chunk_rounds':request.chunk_rounds,'device':device,
                    'contract_version':CONTRACT_VERSION,'provenance':provenance,'metric_contract':METRIC_CONTRACT,
                    'timing_contract':TIMING_CONTRACT,'target_identity':baseline,
                    'identity_limits':'PID+name per round, instance observed after each batch; first-batch reuse and intra-batch reuse cannot be proved absent',
                    'notes':['每批完成后逐轮落盘；停止请求在当前批次结束后生效','网络字段单位未证实',
                             'SP_daemon 自身会覆写设备 /data/local/tmp/data.csv']}
                send('session_info', meta=meta)
                send('diagnostic', stage='batch_response', chunk=batches, command=command, result=result,
                     rounds=rounds, identity=identity)
            for sample in samples:
                sample['proc']['instance'] = {k:identity.get(k) for k in ('token','status','reason','source','coverage')}
                sample['timing'] = {'received_host_monotonic_ns':result.received_host_monotonic_ns,
                    'received_host_utc':result.received_host_utc,'published_host_monotonic_ns':None,
                    'publication_observation':'not observed by core; legacy wrapper may observe progress after fsync',
                    'sample_clock':'SP_daemon_timestamp_epoch_unverified'}
            send('sample_batch', chunk=batches, samples=samples, command=command, result=result,
                 identity=identity, source_origin=origin, validation='passed')
            count += len(samples)
            batches += 1
            last_ts = previous
            first = False
    finally:
        if hooks.cleanup is not None:
            hooks.cleanup()
