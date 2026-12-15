"""Platform registration for discovery, transport preparation and capture routing."""
from dataclasses import dataclass
from typing import Callable


def device_selection_message(label, prompt):
    """Use the connection guide until at least one device is selectable."""
    def describe(devices):
        if any(d.get('state') == 'device' for d in devices):
            return f'请选择{label}设备。'
        return prompt
    return describe


@dataclass(frozen=True)
class PreparationCapabilities:
    connection_modes: tuple[str, ...] = ('existing',)
    target_modes: tuple[str, ...] = ('application',)
    application_scope: str = 'running'
    hot_switch: bool = False
    target_presets: tuple[tuple[str, str, str], ...] = ()
    application_scenes: tuple[tuple[str, str, str, str], ...] = ()

    def __post_init__(self):
        if not self.connection_modes or not set(self.connection_modes) <= {'existing', 'usb', 'wifi', 'wifi_setup', 'wifi_endpoint'}:
            raise ValueError('Invalid connection modes')
        if not self.target_modes or not set(self.target_modes) <= {'application', 'process'}:
            raise ValueError('Invalid target modes')
        if self.application_scope not in ('installed', 'running') or type(self.hot_switch) is not bool:
            raise ValueError('Invalid target capabilities')
        if any(not package or not label or kind not in ('process_candidates', 'host_scene', 'host_observation', 'auto_game')
               for package, label, pattern, kind in self.application_scenes):
            raise ValueError('Invalid application scenes')

    def to_dict(self):
        return {'connection_modes': list(self.connection_modes), 'target_modes': list(self.target_modes),
                'application_scope': self.application_scope, 'hot_switch': self.hot_switch,
                'target_presets': [{'label': label, 'package': package, 'process_pattern': pattern}
                                   for label, package, pattern in self.target_presets],
                'application_scenes': [{'package': package, 'label': label, 'process_pattern': pattern, 'kind': kind}
                                       for package, label, pattern, kind in self.application_scenes]}


@dataclass(frozen=True)
class WorkspacePlatform:
    devices: Callable
    prepare: Callable
    reset: Callable
    capture: Callable
    discovery_message: Callable = lambda devices: None
    wireless_error: str | None = None
    capabilities: PreparationCapabilities = PreparationCapabilities()
    label: str = ''
    connection_prompt: str = '请选择设备及可用连接。'
    preparing_message: str = '正在验证设备连接…'
    ready_message: str = '设备已连接，请选择采集目标。'
    wireless_preparing_message: str = '正在配置无线连接…'
    wireless_ready_message: str = '无线连接已准备，请选择采集目标。'

    def prepare_error(self, wireless):
        if wireless and not {'wifi_setup', 'wifi_endpoint'}.intersection(self.capabilities.connection_modes):
            return self.wireless_error or '此平台未提供无线连接配置能力。'
        return None

