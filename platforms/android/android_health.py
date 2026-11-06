"""Android legacy metric schema and health-rule assembly."""
from data_health import check_rows_live
from metric_state import metric_is_paused
from runtime_health import RuntimeHealthTracker


def row_has_any_value(row):
    """判断采样行是否已有至少一个有效指标或错误信息。"""
    for key in ("fps", "cpu", "mem", "net", "therm"):
        value = row.get(key)
        if not isinstance(value, dict):
            continue
        if value.get("error") or metric_is_paused(key, value):
            return True
        for field in (
            "fps", "cpu_total_pct", "cpu_proc_pct", "pss_kb", "vmrss_kb",
            "rx_kbps", "tx_kbps", "temp_c", "power_w", "voltage_v",
        ):
            if value.get(field) is not None:
                return True
    return False


class AndroidRuntimeHealthTracker(RuntimeHealthTracker):
    def __init__(self, metric_keys, health_check=check_rows_live):
        super().__init__(metric_keys, health_check=health_check, is_paused=metric_is_paused)
