"""Application composition root for installed platform adapters."""
import os
from pathlib import Path
from workspace_platforms import WorkspacePlatform, PreparationCapabilities


def legacy_chart_is_self_contained(header):
    """The Android v3 writer can embed its complete frame history in the primary file."""
    return (header.get('event') == 'meta' and header.get('schema_version') == 3
            and header.get('platform') == 'android' and not header.get('format')
            and header.get('frame_interval_mode') == 'surfaceflinger_observed')


def restore_legacy_report_rows(path, rows):
    """Route offline legacy reports without constructing a device backend."""
    header = rows[0] if rows and isinstance(rows[0], dict) else {}
    if (header.get('event') == 'meta' and header.get('schema_version') == 3
            and header.get('platform') in (None, 'android')
            and header.get('fps_window_mode') == 'preserved'
            and header.get('frame_interval_mode') is None):
        from android_report_outputs import restore_android_frame_intervals
        return restore_android_frame_intervals(Path(path), rows)
    return rows


class BuiltinBackends:
    def __init__(self, manager_factory=None, harmony_factory=None, ios_factory=None):
        self.manager_factory = manager_factory
        self.harmony_factory = harmony_factory or default_harmony_backend
        self.android_instance = None
        self.harmony = None
        self.ios_factory = ios_factory or default_ios_backend
        self.ios = None

    @property
    def android(self):
        if self.android_instance is None:
            from android_discovery import AndroidDiscovery
            self.android_instance = AndroidDiscovery(self.manager_factory)
        return self.android_instance


def default_harmony_backend():
    from harmony_backend import HarmonyBackend
    profile=os.environ.get('PERFCOLLECT_HARMONY_CAPTURE_PROFILE')
    if profile is None:
        profile='app_recording'
    return HarmonyBackend(capture_profile=profile)

def default_ios_backend():
    runtime_error = os.environ.get('PERFCOLLECT_DESKTOP_IOS_ERROR')
    if runtime_error:
        from ios_backend import IOSRuntimeRequired
        raise IOSRuntimeRequired(runtime_error)
    from ios_continuous_backend import IOSContinuousBackend
    return IOSContinuousBackend(production=True)


def builtin_platforms(backends):
    from android_workspace import ANDROID_CAPABILITIES
    from ios_wireless_workspace import IOSWirelessWorkspace
    wireless_ios = IOSWirelessWorkspace()
    selected_ios = None

    def ios():
        if backends.ios is None:
            backends.ios = backends.ios_factory()
        return backends.ios

    def capture_ios(web, serial, android_capture):
        from platform_workspace import run_platform_capture
        from ios_workspace import IOS_CAPTURE_POLICY
        return run_platform_capture(web, serial, selected_ios or ios(), platform='ios',
                                    policy=IOS_CAPTURE_POLICY)

    def ios_devices():
        backend = ios()
        if backends.ios_factory is not default_ios_backend:
            return backend.devices()
        probe = wireless_ios.start_probe()
        try:
            usb = backend.devices()
        except (RuntimeError, OSError):
            # Discovery of one transport can fail while a paired route is live.
            wifi = probe.result()
            if wifi:
                return wifi
            raise
        wireless_ios.observe_usb(usb)
        if usb:
            return usb + wireless_ios.recent_rows()
        return probe.result()

    def prepare_ios(serial, wireless, identity):
        nonlocal selected_ios
        selected_ios = None
        if serial.startswith(wireless_ios.prefix):
            serial, selected_ios = wireless_ios.prepare(serial, identity)
            return serial
        if wireless:
            serial, selected_ios = wireless_ios.setup(serial, identity)
            return serial
        return ios().prepare(serial)

    def harmony():
        if backends.harmony is None:
            backends.harmony = backends.harmony_factory()
        return backends.harmony

    def prepare_harmony(serial, wireless, identity):
        backend = harmony()
        if wireless:
            serial = (backend.connect_endpoint(serial) if ':' in serial
                      else backend.prepare_usb_wireless(serial, identity))
        if identity:
            return backend.prepare(serial, expected_identity=identity)
        return backend.prepare(serial)

    def capture_harmony(web, serial, android_capture):
        from platform_workspace import run_platform_capture
        from harmony_workspace import HARMONY_CAPTURE_POLICY
        return run_platform_capture(web, serial, harmony(), platform='harmonyos',
                                    policy=HARMONY_CAPTURE_POLICY)

    return {
        'android': WorkspacePlatform(
            label='Android',
            capabilities=ANDROID_CAPABILITIES,
            connection_prompt='请用USB连接手机，并在手机上允许USB调试。',
            wireless_preparing_message='正在准备并验证无线连接，请保留USB线…',
            wireless_ready_message='无线已连接，可以拔掉USB线。请选择采集目标。',
            devices=lambda: backends.android.devices(),
            prepare=lambda serial, wireless, identity: backends.android.prepare(serial, wireless, identity),
            reset=lambda: backends.android.reset_cache(),
            capture=lambda web, serial, capture: capture(web, serial)),
        'harmonyos': WorkspacePlatform(
            label='HarmonyOS',
            capabilities=PreparationCapabilities(connection_modes=('usb', 'wifi', 'wifi_setup', 'wifi_endpoint'), target_modes=('application', 'process'), application_scope='installed',
                application_scenes=(('com.tencent.wechat', '微信', 'platform_process', 'auto_game'),)),
            connection_prompt='请连接HarmonyOS设备并允许HDC调试。',
            devices=lambda: harmony().devices(),
            prepare=prepare_harmony,
            reset=lambda: getattr(backends.harmony, 'reset', lambda: None)(),
            capture=capture_harmony,
            discovery_message=lambda devices: '请选择HarmonyOS设备。' if devices else 'HDC未发现可用设备，请检查连接与调试授权。',
            wireless_preparing_message='正在验证无线调试连接…'),
        'ios': WorkspacePlatform(
            label='iOS',
            capabilities=PreparationCapabilities(connection_modes=('usb', 'wifi', 'wifi_setup'), target_modes=('application',)),
            connection_prompt='请通过USB连接iPhone并信任电脑；采集依赖设备服务及开发者模式。',
            devices=ios_devices,
            prepare=prepare_ios,
            reset=lambda: getattr(backends.ios, 'reset', lambda: None)(),
            capture=capture_ios,
            discovery_message=lambda devices: '请选择iOS设备。' if devices else '未发现可用iPhone，请检查USB连接、信任状态与iOS工具链。',
            wireless_error='请选择已配对的 iPhone 无线连接。'),

    }
