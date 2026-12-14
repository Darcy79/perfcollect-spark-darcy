# -*- coding: utf-8 -*-
"""可独立调用的Android准备接口；不创建输出、不启动worker、不修改设备模式。"""

from dataclasses import dataclass, field

from platforms.android.connection.adb import Adb, AdbError
from platforms.android.connection.adb_connection import describe_connection
from android_backend import create_process_collectors, create_resolver
from platforms.android.discovery.device_info import probe_device_info
from platforms.android.metrics.cpu import CpuCollector
from platforms.android.metrics.network import DeviceNetworkCollector
from platforms.android.metrics.thermal import ThermalCollector
from .android_gpu import GpuCollector
from .android_network_state import snapshot_network_state


class AndroidPreparationCancelled(RuntimeError):
    def __init__(self, stage):
        self.stage = stage
        super().__init__(f"Android准备已取消：{stage}")


@dataclass
class AndroidConnection:
    adb: object
    info: dict
    closed: bool = False
    cleanup_errors: list = field(default_factory=list)
    network_state: dict = field(default_factory=lambda: {"state": "unknown"})

    def close(self):
        """仅关闭本实例FPS通道；运行期CPU资源仍由AndroidRuntime/worker管理。"""
        if self.closed:
            return
        self.closed = True
        try:
            self.adb.close_fps_shell()
        except Exception as error:
            self.cleanup_errors.append(str(error))
            raise


@dataclass(frozen=True)
class PreparedAndroidTarget:
    package: str
    process_pattern: str
    resolver: object
    pid: object
    collectors: dict


@dataclass(frozen=True)
class AndroidDeviceMetadata:
    cores: int
    device_info: dict


class AndroidPreparation:
    def __init__(self, *, adb_factory=Adb, connection_reader=describe_connection,
                 resolver_factory=create_resolver, collectors_factory=create_process_collectors,
                 thermal_factory=ThermalCollector, cores_reader=CpuCollector.probe_cores,
                 device_reader=probe_device_info, gpu_factory=GpuCollector):
        self.adb_factory = adb_factory
        self.connection_reader = connection_reader
        self.resolver_factory = resolver_factory
        self.collectors_factory = collectors_factory
        self.thermal_factory = thermal_factory
        self.gpu_factory = gpu_factory
        self.cores_reader = cores_reader
        self.device_reader = device_reader

    @staticmethod
    def _checkpoint(cancelled, stage, connection=None):
        if connection is not None and connection.closed:
            raise RuntimeError("Android连接准备已关闭，请重新准备连接")
        if cancelled is not None and cancelled():
            raise AndroidPreparationCancelled(stage)

    @staticmethod
    def _cleanup_failure(connection, primary):
        if connection is None:
            return
        try:
            connection.close()
        except Exception:
            # 保留原异常类型/原因；次级清理错误仍可由调用方读取，不冒充清理成功。
            primary.android_cleanup_errors = tuple(connection.cleanup_errors)

    def connect(self, serial="", *, fps_query_mode="probe", cancelled=None):
        """Adb构造执行既有在线/授权自检；不额外切USB/TCP、不部署探针。"""
        self._checkpoint(cancelled, "before_connect")
        if fps_query_mode not in ("probe", "persistent", "oneshot"):
            raise ValueError("FPS查询方式必须是probe、persistent或oneshot")
        connection = None
        try:
            adb = self.adb_factory(serial)
            connection = AndroidConnection(adb, {})
            adb.fps_query_mode = fps_query_mode
            self._checkpoint(cancelled, "after_connect", connection)
            if serial and adb.serial != serial:
                raise AdbError("ADB返回的连接与指定设备不一致")
            connection.info = dict(self.connection_reader(adb))
            self._checkpoint(cancelled, "after_connection_info", connection)
            connection.network_state = snapshot_network_state(adb, connection.info.get("transport"))
            self._checkpoint(cancelled, "after_network_state", connection)
            return connection
        except BaseException as error:
            self._cleanup_failure(connection, error)
            raise

    def prepare_target(self, connection, package, process_pattern="", *,
                       fixed_pid=None, fixed_name=None, cancelled=None, on_resolved=None):
        """确认后解析一次PID，再装配目标采集器；缺PID沿用原resolver，不自行改选。"""
        try:
            self._checkpoint(cancelled, "before_resolve", connection)
            if fixed_pid is not None and (type(fixed_pid) is not int or fixed_pid <= 0):
                raise ValueError("固定PID必须是正整数；自动模式使用None")
            resolver = self.resolver_factory(connection.adb, package, process_pattern,
                                             fixed_pid=fixed_pid, fixed_name=fixed_name)
            self._checkpoint(cancelled, "before_pid_query", connection)
            pid = resolver.resolve()
            self._checkpoint(cancelled, "after_resolve", connection)
            if on_resolved is not None:
                on_resolved(resolver, pid)
            self._checkpoint(cancelled, "before_collectors", connection)
            collectors = dict(self.collectors_factory(
                connection.adb, package, process_pattern, resolver))
            self._checkpoint(cancelled, "after_collectors", connection)
            collectors["net"] = DeviceNetworkCollector(connection.adb)
            collectors["therm"] = self.thermal_factory(connection.adb)
            collectors["gpu"] = self.gpu_factory(connection.adb)
            self._checkpoint(cancelled, "after_thermal", connection)
            return PreparedAndroidTarget(package, process_pattern, resolver, pid, collectors)
        except BaseException as error:
            self._cleanup_failure(connection, error)
            raise

    def probe_device(self, connection, *, cancelled=None, on_cores=None):
        """单独保留元信息步骤，让公共方先创建TargetContext，再读取核数/设备信息。"""
        try:
            self._checkpoint(cancelled, "before_metadata", connection)
            cores = self.cores_reader(connection.adb)
            self._checkpoint(cancelled, "after_cores", connection)
            if on_cores is not None:
                on_cores(cores)
            self._checkpoint(cancelled, "before_device_info", connection)
            device_info = dict(self.device_reader(connection.adb))
            self._checkpoint(cancelled, "after_device_info", connection)
            device_info["connection"] = dict(connection.info)
            device_info["network_state"] = dict(connection.network_state)
            return AndroidDeviceMetadata(cores, device_info)
        except BaseException as error:
            self._cleanup_failure(connection, error)
            raise
