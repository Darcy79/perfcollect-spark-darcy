"""Session traffic covered by observed network windows, shared by live and saved reports."""

import sys

_COUNTERS = ('network.process_tx_bytes', 'network.process_rx_bytes')
_COUNTER_SOURCES = ('pymobiledevice3.network_statistics.net.tx.bytes', 'pymobiledevice3.network_statistics.net.rx.bytes')
_RATES = ('net_up_delta', 'net_down_delta')
_RATE_SOURCES = ('SP_daemon.networkUp', 'SP_daemon.networkDown')
_SECONDS = {'ns': 1e-9, 'us': 1e-6, 'ms': .001, 's': 1}
# SmartPerf ordinarily reports about once per second. An isolated speed reading
# cannot account for bytes transferred across a break of several report rounds.
_MAX_RATE_INTERVAL_S = 3


class NetworkTraffic:
    def __init__(self):
        self.previous = {}
        self.totals = {'up': None, 'down': None}

    def add(self, sample):
        metrics = sample.get('metrics') if isinstance(sample, dict) else None
        if not isinstance(metrics, dict):
            return
        rates = any(key in metrics for key in _RATES)
        keys = _RATES if rates else _COUNTERS
        if not rates and not any(key in metrics for key in keys):
            if sample.get('observation_mode') != 'metric_update' and not sample.get('observation_source'):
                # Older SmartPerf rounds are full snapshots. iOS Sysmon, graphics
                # and temperature samples have independent network timing.
                for key in _RATES:
                    self.previous.pop(key, None)
            return
        stamp = sample.get('source_timestamp')
        stamp = stamp if isinstance(stamp, dict) else {}
        unit = stamp.get('unit')
        time = stamp.get('value')
        scale = _SECONDS.get(unit) if isinstance(unit, str) else None
        valid_time = scale and type(time) in (int, float) and 0 <= time < 2**64
        target = sample.get('target')
        target = target if isinstance(target, dict) else {}
        identity = (target.get('device_id'), target.get('target_generation'))
        if not rates:
            instance = target.get('process_instance')
            if isinstance(instance, dict):
                instance = instance.get('value')
            identity += (target.get('app_id'), target.get('process_id'), instance)
        windows = {}
        for index, (key, direction) in enumerate(zip(keys, ('up', 'down'))):
            if key not in metrics and sample.get('observation_mode') == 'metric_update':
                continue
            metric = metrics.get(key)
            if not valid_time or not isinstance(metric, dict):
                self.previous.pop(key, None)
                continue
            value = metric.get('value')
            if rates:
                supported = (metric.get('unit'), metric.get('statistic'), metric.get('scope'), metric.get('source')) == (
                    'bytes/s', 'native_rate', 'device', _RATE_SOURCES[index])
            else:
                supported = ((metric.get('unit'), metric.get('statistic'), metric.get('scope'), metric.get('source')) ==
                             ('bytes', 'cumulative_counter', 'process', _COUNTER_SOURCES[index])
                             and type(value) is int and type(target.get('process_id')) is int
                             and target['process_id'] > 0 and type(instance) in (int, str)
                             and instance not in ('', 'unknown'))
            if not supported or type(value) not in (int, float) or not 0 <= value < 2**64:
                self.previous.pop(key, None)
                continue
            signature = (identity, unit, stamp.get('clock_domain'), metric.get('source'), metric.get('source_version'))
            last = self.previous.get(key)
            if last and signature == last[0]:
                elapsed = (time - last[1]) * scale
                if elapsed <= 0:
                    continue
                delta = None
                if rates and elapsed <= _MAX_RATE_INTERVAL_S:
                    delta = value * elapsed
                elif not rates and value >= last[2] and metric.get('counter_continuity') not in ('initial', 'reset'):
                    delta = value - last[2]
                if delta is not None:
                    self.totals[direction] = (self.totals[direction] or 0) + delta
                    windows[direction] = [last[1], delta]
            self.previous[key] = (signature, time, value)
        return windows


def _finite(value):
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


class AndroidNetworkTotals:
    def __init__(self):
        self.previous = None
        self.bytes = {"up": None, "down": None}

    def add(self, row):
        if row.get("event"):
            if row["event"] == "target_switch":
                self.previous = None
            return
        net = row.get("net")
        metadata = row.get("metric_meta")
        meta = metadata.get("net") if isinstance(metadata, dict) else None
        if not isinstance(net, dict) or not isinstance(meta, dict):
            self.previous = None
            return
        seq, time_ms = meta.get("seq"), meta.get("sampled_at_ms")
        if type(seq) is not int or seq < 0 or not _finite(time_ms):
            self.previous = None
            return
        if meta.get("is_reused") or (self.previous and seq == self.previous[0]):
            return
        binding = (row.get("target"), net.get("scope"), net.get("pid"))
        previous = self.previous
        # 'counter_reset' can affect only one direction. An interface change is
        # a new valid baseline, even though neither direction has a rate yet.
        if net.get("error") not in (None, "counter_reset", "interface_changed"):
            self.previous = None
            return
        self.previous = (seq, time_ms, binding)
        if (not previous or seq != previous[0] + 1 or time_ms <= previous[1]
                or binding != previous[2]):
            return
        seconds = (time_ms - previous[1]) / 1000
        for direction, field in (("up", "tx_kbps"), ("down", "rx_kbps")):
            rate = net.get(field)
            if _finite(rate):
                # Android's existing KB/s field is rounded KiB/s. Its public
                # clock is sample completion time, so the integral is an estimate.
                total = (self.bytes[direction] or 0) + float(rate) * seconds * 1024
                if _finite(total):
                    self.bytes[direction] = total


def android_network_totals(rows):
    totals = AndroidNetworkTotals()
    for row in rows:
        if isinstance(row, dict):
            totals.add(row)
    return totals.bytes


def android_network_chart_rows(rows):
    """Attach the summary to the in-memory chart response without changing raw rows."""
    if (not isinstance(rows, list) or not rows or not isinstance(rows[0], dict) or rows[0].get("event") != "meta"
            or rows[0].get("platform") not in (None, "android")):
        return rows
    totals = android_network_totals(rows)
    if all(value is None for value in totals.values()):
        return rows
    chart_rows = rows.copy()
    chart_rows[0] = {**rows[0], "android_network_totals": totals}
    return chart_rows
