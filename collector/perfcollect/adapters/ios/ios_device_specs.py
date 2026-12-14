"""Published model specifications; never substitutes a device RAM measurement."""

# 不在代码中硬写设备型号；公共规格按型号查询并保存在本地缓存。
# 保留空表兼容既有调用方；实际查表入口由中台 device_specs 提供。
_RAM_GB = {}


def nominal_ram(product_type):
    """Return exact-model nominal capacity; unknown models remain unknown."""
    from perfcollect.devices.device_specs import nominal_ram as lookup
    return lookup('ios', product_type)
