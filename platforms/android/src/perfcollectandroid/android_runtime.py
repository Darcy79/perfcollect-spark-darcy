# -*- coding: utf-8 -*-
"""Android生产者生命周期；公共调用方拥有session/context、writer和报告循环。"""

import time

from platforms.android.runtime.cpu_probe import CpuProbeWorker
from platforms.android.evidence.logcat import LogcatMonitor
from perfcollect.capture.process_lifecycle import ProcessLifecycleTracker
from perfcollect.capture.sampling import SamplerScheduler
from perfcollect.capture.sampling_config import MIN_ANDROID_INTERVAL_S, resolve_probe_interval
from android_sampling import sample_android_metric_once
from perfcollect.capture.target_monitor import TargetMismatchTracker


MISMATCH_CHECK_INTERVAL = 10.0


class AndroidRuntime:
    def __init__(self, adb, serial, session, target_context, mailbox, intervals,
                 backend_events, emit_events, *, cpu_path=None, probe_interval=MIN_ANDROID_INTERVAL_S,
                 chosen_pid=None, set_status=None, log=print, clock=time.time,
                 scheduler_factory=SamplerScheduler, cpu_factory=CpuProbeWorker,
                 monitor_factory=LogcatMonitor):
        self.adb = adb
        self.serial = serial
        self.session = session
        self.context = target_context
        self.mailbox = mailbox
        self.intervals = {key: max(MIN_ANDROID_INTERVAL_S, interval) for key, interval in intervals.items()}
        self.backend_events = backend_events
        self.emit_events = emit_events
        self.cpu_path = cpu_path
        self.probe_interval = resolve_probe_interval(probe_interval)
        self.chosen_pid = chosen_pid
        self.set_status = set_status
        self.log = log
        self.clock = clock
        self.scheduler_factory = scheduler_factory
        self.cpu_factory = cpu_factory
        self.monitor_factory = monitor_factory
        self.scheduler = None
        self.cpu_backend = None
        self.monitor = None
        self.process_lifecycle = None
        self._events_started = False
        self._events_closed = False
        self._workers_started = False
        self._closed = False
        self._unfinished = None

    def start_events(self):
        if self._closed or self._events_closed:
            raise RuntimeError("Android运行资源已关闭，不能重新启动")
        if self._events_started or self.session.is_stopping:
            return
        self._events_started = True
        monitor = None
        try:
            target = self.context.state()
            monitor = self.monitor_factory(
                self.adb, self.serial, target_package=target.package,
                target_pid=target.pid, target_process=target.proc_name)
            monitor.start()
            self.monitor = monitor
            self.log("[+] 崩溃日志监听已启动（目标关联：Java/Native/ANR/系统回收；微信额外保留 console 事件）")
        except BaseException as error:
            if monitor is not None:
                try:
                    monitor.stop()
                except Exception:
                    pass
            self.monitor = None
            if not isinstance(error, Exception):
                raise
            self.log(f"[!] 崩溃日志监听启动失败（不影响性能采集）: {error}")

    def start_workers(self):
        if self._closed:
            raise RuntimeError("Android运行资源已关闭，不能重新启动")
        if self._workers_started:
            return
        self._workers_started = True
        try:
            scheduled = {key: value for key, value in self.intervals.items()
                         if not (self.cpu_path and key == "cpu")}
            finalizers = {}
            if "fps" in scheduled:
                finalizers["fps"] = self.adb.close_fps_shell
            if "gpu" in scheduled:
                try:
                    gpu, _ = self.context.capture_sampler("gpu")
                except KeyError:
                    gpu = None
                close_gpu = getattr(gpu, "close", None)
                if callable(getattr(gpu, "sample", None)) and callable(close_gpu):
                    set_stop_check = getattr(gpu, "set_stop_check", None)
                    if callable(set_stop_check):
                        set_stop_check(lambda session=self.session: session.is_stopping)
                    finalizers["gpu"] = close_gpu
                else:
                    scheduled.pop("gpu")
            self.scheduler = self.scheduler_factory(
                self.session, self.context, self.mailbox, scheduled,
                sample_once=sample_android_metric_once,
                worker_finalizers=finalizers)
            self.scheduler.start()
            if self.cpu_path and not self.session.is_stopping:
                self.cpu_backend = self.cpu_factory(
                    self.session, self.context, self.mailbox, self.adb,
                    self.cpu_path, self.probe_interval, self.intervals["cpu"],
                    self.backend_events)
                self.cpu_backend.start()
            if self.chosen_pid and not self.session.is_stopping:
                self.session.start_worker(self._mismatch_watch, name="mismatch-watch")
        except BaseException:
            # 部分启动失败时先停所有生产者；原异常不能被次级清理失败掩盖。
            try:
                self.stop_workers()
            except Exception as error:
                self.log(f"[!] Android worker 停止失败: {error}")
            try:
                self.close_events()
            except Exception as error:
                self.log(f"[!] logcat 停止/尾部事件落盘失败: {error}")
            raise

    def stop_workers(self, timeout=1.0):
        """有限等待；阻塞中的worker保留自身finally清理，不强杀或关闭共享ADB服务。"""
        self._closed = True
        if self._unfinished is None:
            self.session.request_stop()
            self._unfinished = self.session.join_workers(timeout=timeout)
            return list(self._unfinished)
        return self.session.join_workers(timeout=0)

    def close_events(self):
        """停日志源再投递尾部事件；不关闭公共事件sink。重复关闭不重复投递。"""
        if self._events_closed:
            return
        self._events_closed = True
        if self.monitor is not None:
            self.monitor.stop()
            self.emit_events(self.monitor.get_events())

    def sampling_status(self):
        return self.scheduler.snapshot() if self.scheduler is not None else {}

    def cpu_status(self, query_status):
        return self.cpu_backend.snapshot() if self.cpu_backend is not None else query_status

    def raise_if_failed(self):
        if self.scheduler is not None:
            self.scheduler.raise_if_failed()
        if self.cpu_backend is not None:
            self.cpu_backend.raise_if_failed()

    def begin_reporting(self):
        target = self.context.state()
        self.process_lifecycle = ProcessLifecycleTracker(target.package, target.pid)

    def observe_target(self, target, t_ms):
        if self.monitor is not None:
            self.monitor.update_target(target.package, target.pid, target.proc_name)
        event = self.process_lifecycle.update(target.package, target.pid, t_ms)
        if event:
            fps_sampler, _ = self.context.capture_sampler("fps")
            notify = getattr(fps_sampler, "notify_process_changed", None)
            if notify:
                notify()
            self.emit_events([event])
            self.log(f"[!] {event['text']}")

    def poll_events(self):
        if self.monitor is None or self._events_closed:
            return
        try:
            events = self.monitor.get_events()
            self.emit_events(events)
            labels = {"confirmed_crash": "CRASH", "anr": "ANR", "system_kill": "SYSTEM-KILL"}
            for event in events:
                label = labels.get(event.get("kind"))
                if label:
                    self.log(f"[{label}] {event.get('target')}: {event.get('text')}")
        except Exception as error:
            # 沿用旧日志旁路的非致命处理；正式性能writer错误仍由主流程终止。
            self.log(f"[!] 事件落盘失败: {error}")

    def _mismatch_watch(self):
        tracker = TargetMismatchTracker()
        while not self.session.is_stopping:
            if self.session.wait(MISMATCH_CHECK_INTERVAL):
                break
            try:
                target = self.context.state()
                lname, lidx, pidx = None, None, None
                if target.package.lower() == TargetMismatchTracker.WECHAT_PACKAGE:
                    from platforms.android.target.probe import pick_game_layer, wechat_appbrand_index
                    pidx = wechat_appbrand_index(target.proc_name, target.package)
                    if pidx is not None:
                        lname, lidx = pick_game_layer(
                            self.adb.shell(["dumpsys", "SurfaceFlinger", "--list"]),
                            wechat_package=target.package)
                        current = self.context.state()
                        if (current.generation, current.pid, current.proc_name) != (
                                target.generation, target.pid, target.proc_name):
                            continue
                action = tracker.update(target.package, target.pid, lname, lidx, pidx)
                if not action:
                    continue
                if action["kind"] == "mismatch":
                    self.log(f"[!] 目标错配: {action['message']}")
                    try:
                        self.backend_events.write({"ts": round(self.clock(), 3), **action["event"]}, flush=True)
                    except Exception:
                        pass
                    if self.set_status:
                        self.set_status(mismatch=action["status"])
                elif self.set_status:
                    self.set_status(mismatch=None)
            except Exception:
                pass
