"""Published model specifications; never substitutes a device RAM measurement."""

# 型号标称容量默认留空：仓库里不写具体机型，避免暴露素材来源设备。
# 需要本机用到时，在本地临时填充，不要提交。
_RAM_GB = {}


def nominal_ram(product_type):
    """Return exact-model nominal capacity; unknown models remain unknown."""
    capacity = _RAM_GB.get(product_type) if isinstance(product_type, str) else None
    return {"ram_nominal_gb": capacity} if capacity is not None else {}
