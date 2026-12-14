"""Android preparation capability declaration, without device initialization."""
from perfcollect.adapters.workspace_platforms import PreparationCapabilities

ANDROID_CAPABILITIES = PreparationCapabilities(
    ('usb', 'wifi_setup'), ('application', 'process'), 'installed', True,
    (('微信小游戏 (com.tencent.mm)', 'com.tencent.mm', 'appbrand'),),
    application_scenes=(('com.tencent.mm', '微信', 'appbrand', 'process_candidates'),))
