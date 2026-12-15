"""Android registration and compatibility for archived frame data."""
from pathlib import Path

from perfcollect.adapters.workspace_platforms import WorkspacePlatform, device_selection_message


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


def android_platform(backends):
    from android_workspace import ANDROID_CAPABILITIES

    prompt = '请在开发者选项中开启 USB 调试，连接电脑后在手机上点「允许」。'
    return WorkspacePlatform(
        label='Android',
        capabilities=ANDROID_CAPABILITIES,
        connection_prompt=prompt,
        discovery_message=device_selection_message('Android', prompt),
        wireless_preparing_message='正在准备并验证无线连接，请保留USB线…',
        wireless_ready_message='无线已连接，可以拔掉USB线。请选择采集目标。',
        devices=lambda: backends.android.devices(),
        prepare=lambda serial, wireless, identity: backends.android.prepare(serial, wireless, identity),
        reset=lambda: backends.android.reset_cache(),
        capture=lambda web, serial, capture: capture(web, serial))
