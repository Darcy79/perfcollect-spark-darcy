# -*- coding: utf-8 -*-
"""采样线程与落盘主循环之间的线程安全 mailbox。"""

from collections import deque
import math
import threading
import time


def sampler_error(key, error):
    """把采样器未捕获异常转换成所有诊断链路都能识别的统一结构。"""
    return {"error": f"{key}_exception", "detail": str(error)}


def sample_metric_once(target_context, mailbox, key, clock=time.time, record_projector=None):
    """执行一次指标采样，并以“完成时刻”发布到当前目标代次。

    传给 collector 的时间仍是开始时刻，保持 CPU/网络差值算法语义；mailbox 的
    sampled_at 使用完成时刻，表示结果真正可用的时间。
    """
    started_monotonic_ns = time.monotonic_ns()
    started_at = clock()
    sampler, generation = target_context.capture_sampler(key)
    try:
        value = sampler.sample(started_at)
    except Exception as error:
        value = sampler_error(key, error)
    completed_at = clock()
    completed_monotonic_ns = time.monotonic_ns()
    timing = {"host_started_at": started_at, "host_completed_at": completed_at,
                   "host_started_monotonic_ns": str(started_monotonic_ns),
                   "host_completed_monotonic_ns": str(completed_monotonic_ns),
                   "duration_ns": str(completed_monotonic_ns - started_monotonic_ns)}
    recording = {"timing": timing.copy()}
    try:
        value = dict(value)
        if record_projector is not None:
            record_projector(key, value, recording)
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as error:
        value = sampler_error(key, error)
        recording = {"timing": timing}
    published = target_context.publish_if_current(
        mailbox, key, value, completed_at, generation, recording=recording)
    return {
        "started_at": started_at,
        "completed_at": completed_at,
        "published": published,
        "value": value,
    }


class SamplerScheduler:
    """统一编排各指标的独立周期 worker。

    CaptureSession 仍只负责停止信号和线程归属；本类只负责
    “采一次→扣除本次耗时→可中断等待”的采样节奏。
    """

    def __init__(self, session, target_context, mailbox, intervals,
                 sample_once=sample_metric_once, clock=time.monotonic,
                 minimum_delay=0.05, worker_finalizers=None):
        self._session = session
        self._target_context = target_context
        self._mailbox = mailbox
        self._intervals = dict(intervals)
        self._sample_once = sample_once
        self._clock = clock
        self._worker_finalizers = dict(worker_finalizers or {})
        if any(not callable(close) for close in self._worker_finalizers.values()):
            raise ValueError("worker finalizers must be callable")
        self._minimum_delay = float(minimum_delay)
        if not math.isfinite(self._minimum_delay) or self._minimum_delay <= 0:
            raise ValueError("minimum_delay must be finite and positive")
        for value in self._intervals.values():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError("sampler interval must be finite and positive")
        self._stats_lock = threading.Lock()
        self._stats = {}
        self._failures = {}

    def snapshot(self):
        """Constant-size statistics, one entry per metric; no history retained."""
        with self._stats_lock:
            return {"metrics": {key: dict(value) for key, value in self._stats.items()},
                    "failures": dict(self._failures)}

    def raise_if_failed(self):
        failures = self.snapshot()["failures"]
        if failures:
            raise RuntimeError(f"采样线程异常，采集已停止: {failures}")

    def _run_metric(self, key, interval):
        try:
            self._run_metric_loop(key, interval)
        finally:
            # Backend-owned cleanup runs on its worker after the last sample.
            close = self._worker_finalizers.get(key)
            if close is not None:
                try:
                    close()
                except Exception as error:
                    with self._stats_lock:
                        self._failures[key + ":cleanup"] = f"{type(error).__name__}: {error}"
                    self._session.request_stop()

    def _run_metric_loop(self, key, interval):
        previous_start = None
        while not self._session.is_stopping:
            started = self._clock()
            try:
                result = self._sample_once(self._target_context, self._mailbox, key)
            except Exception as error:
                with self._stats_lock:
                    self._failures[key] = f"{type(error).__name__}: {error}"
                self._session.request_stop()
                return
            elapsed = max(0.0, self._clock() - started)
            with self._stats_lock:
                stats = self._stats.setdefault(key, {
                    "target_interval_s": interval, "samples": 0, "published": 0,
                    "overruns": 0, "work_total_s": 0.0, "work_max_s": 0.0,
                    "period_count": 0, "period_total_s": 0.0, "period_max_s": 0.0,
                })
                stats["samples"] += 1
                stats["published"] += int(bool(result.get("published", False)))
                stats["overruns"] += int(elapsed > interval)
                stats["work_total_s"] += elapsed
                stats["work_max_s"] = max(stats["work_max_s"], elapsed)
                if previous_start is not None:
                    period = max(0.0, started - previous_start)
                    stats["period_count"] += 1
                    stats["period_total_s"] += period
                    stats["period_max_s"] = max(stats["period_max_s"], period)
            previous_start = started
            # A device-paced FPS stream already waits for each sample. Sleeping another
            # full period would accumulate stale queued buffers; retain a stop/yield point.
            streamed_fps = key == "fps" and result.get("value", {}).get("query_transport") == "native_fps_probe"
            self._session.wait(self._minimum_delay if streamed_fps else max(self._minimum_delay, interval - elapsed))

    def start(self):
        """启动尚未停止的指标 worker，返回已启动线程列表。"""
        threads = []
        for key, interval in self._intervals.items():
            if self._session.is_stopping:
                break
            try:
                thread = self._session.start_worker(
                    self._run_metric,
                    args=(key, interval),
                    name=f"sampler-{key}",
                )
            except RuntimeError:
                # stop 可能在上面判断后、start_worker 加锁前到达。
                if not self._session.is_stopping:
                    raise
                break
            threads.append(thread)
        return threads


class MetricMailbox:
    """保存各指标最新值，并为指定指标保留尚未落盘的完整窗口。

    latest 用于兼容现有一行一个聚合点的 JSONL；pending 用于避免高频指标在
    两次主循环快照之间被覆盖。队列达到上限时丢最旧值并累计 dropped，调用方
    可以把丢弃数写入数据，不能静默丢样本。
    """

    def __init__(self, pending_limits=None):
        self._lock = threading.Lock()
        self._latest = {}
        self._seq = {}
        self._pending = {}
        self._dropped = {}
        for key, limit in (pending_limits or {}).items():
            limit = int(limit)
            if limit <= 0:
                raise ValueError("pending limit 必须大于 0")
            self._pending[key] = deque(maxlen=limit)
            self._dropped[key] = 0

    def publish(self, key, value, sampled_at):
        """发布一次采样并返回该指标在当前会话中的递增序号。"""
        with self._lock:
            seq = self._seq.get(key, 0) + 1
            self._seq[key] = seq
            item = {"seq": seq, "sampled_at": float(sampled_at), "value": value}
            self._latest[key] = item
            pending = self._pending.get(key)
            if pending is not None:
                if len(pending) == pending.maxlen:
                    self._dropped[key] += 1
                pending.append(item)
            return seq

    def snapshot(self, keys, drain_keys=()):
        """原子读取最新值，并取走 drain_keys 尚未落盘的窗口。"""
        with self._lock:
            latest = {key: self._latest[key] for key in keys if key in self._latest}
            drained = {}
            dropped = {}
            for key in drain_keys:
                pending = self._pending.get(key)
                if pending is None:
                    continue
                drained[key] = list(pending)
                pending.clear()
                dropped[key] = self._dropped.get(key, 0)
                self._dropped[key] = 0
            return latest, drained, dropped

    def clear(self):
        """清除最新值和待落盘窗口；序号保持递增，便于识别会话内切换边界。"""
        with self._lock:
            self._latest.clear()
            for key, pending in self._pending.items():
                pending.clear()
                self._dropped[key] = 0


def serialize_windows(items, capture_start):
    """把 mailbox 内部窗口转换成可落 JSONL 的稳定结构。"""
    out = []
    for item in items or []:
        sampled_t_ms = max(0.0, (item["sampled_at"] - capture_start) * 1000.0)
        out.append({
            "seq": item["seq"],
            "sampled_t_ms": round(sampled_t_ms, 1),
            "data": item["value"],
        })
    return out


def describe_metric_item(item, captured_at, capture_start, previous_seq=None):
    """生成 latest 指标的新鲜度元数据，不修改 mailbox 内部对象。"""
    sampled_at = float(item["sampled_at"])
    seq = item["seq"]
    return {
        "seq": seq,
        "sampled_at_ms": round(max(0.0, sampled_at - capture_start) * 1000.0, 1),
        "age_ms": round(max(0.0, captured_at - sampled_at) * 1000.0, 1),
        "is_reused": previous_seq == seq,
    }
